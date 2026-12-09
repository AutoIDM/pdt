"""The web profile on Azure: a Container App behind the platform's built-in authentication.

Entered through deploy_azure.py, which owns the uv script header, login, and Key
Vault, and hands every command of a web app to `command` here. The resource
group, ACR, Key Vault, user-assigned identity, environment, and locks are the
job's (deploy_azure_container_apps.py); this module reuses that code.

Per app there is one Container App, named by `job_name` (pdt-<app>-<hash>,
unique across the shared environment), with external HTTPS ingress on
`web.port` at https://<name>.<environment domain>/ and a startup probe on
`web.health_path`. `web.resources` sets the size and the scale: each vCPU gets
2 GiB, `min_instances` and `max_instances` are the replica limits, and
`concurrency` is the HTTP scale rule. With `min_instances: 0` the app stops
300 seconds after its last request and starts on the next one. The app gets
its public address only after its sign-in is in place, also when a deploy
that failed before that step runs again.

Built-in authentication in front of the app sends every request with no
sign-in to the Microsoft sign-in page. Deploy registers an application
pdt-<app>-<hash> in the signed-in Microsoft Entra tenant for it, limited to
accounts of that tenant. Deploy creates a client secret pdt-signin on that
application, valid one year, and writes its value to the Key Vault secret
pdt-<app>-signin and to no other place; the Container App reads it from there
with its user-assigned identity, as the secret
microsoft-provider-authentication-secret. With it the gate exchanges a code
for the visitor's tokens and reads the visitor's groups from Microsoft Graph.
The tag pdt-signin-secret-renews on the Container App names the day from which
a deploy replaces the client secret: 60 days before its end, or a third of its
lifetime before its end when a policy of the tenant makes it short. From that
day the deploy does not skip an unchanged app, and `pdt runs` and `pdt health`
warn. `pdt deploy --force` always makes a new one. The container gets the end
date in PDT_SIGNIN_ENDS, so lifecycle.run_job reports a client secret that
ends soon, and `runs` shows the app as failed after the date in the tag
pdt-signin-secret-ends. The client secret before the new one stays until it
ends, because a replica that started before may still use it. Deploy also
grants the sign-in's permissions for every account of the tenant, so no
visitor gets a permissions question. A tenant whose policy allows no new
client secret keeps the one the app holds until it ends, and then has none:
there the sign-in returns an ID token straight to the gate, which then shows
an error page (HTTP 500) to a person in no permitted group and to a person in
more than six groups. The gate admits a member of one of a list of security
groups and answers 403 to every other account. `web.auth.allowed_groups` adds
each group it names to that list. `web.auth.allowed_domains` must name domains
of the tenant, and adds one dynamic security group per domain,
pdt-domain-<domain>: member accounts whose userPrincipalName ends in
@<domain>, no guests, which needs a Microsoft Entra ID P1 or P2 license. A
tenant with no such license gets no group check for `allowed_domains`: every
account of the tenant enters, across all domains and including guests, and each
deploy warns. A deploy that cannot read the licenses stops. Each domain group
serves every pdt app of the tenant; a deploy and a destroy use it only when it
is the one pdt makes (its rule, its description, and the only group of that
name), and destroy deletes all such groups when no application that pdt
registered is left. The gate gives the app the visitor's claims in
X-MS-CLIENT-PRINCIPAL.

With `web.auth.provider: google` the gate sends every request with no sign-in
to the Google sign-in page instead, and admits every account that Google signs
in. No API creates a Google sign-in client, so a person creates one in the
Google Cloud console with the audience Internal, which limits the sign-in to
accounts of the Google organization: that is how `allowed_domains` works here,
and pdt can check neither the audience nor the domains. The deploy asks for the
client's ID and secret once and keeps them in the project's Key Vault as secret
pdt-google-signin, which every web app of the project reads. Each new app needs
its own redirect URI in the client, which the person adds; the deploy prints it
and waits. Destroy says what to remove in the Google Cloud console.

`pause` stops the app (the resource manager's stop action), and `unpause`
starts it. A deploy keeps a paused app stopped. `runs` shows the deployed app
as one row, so `pdt health` reads it; `logs` reads what the app wrote since
its last deploy, its output and the platform's system log, from the
environment's Log Analytics workspace.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from pdt import config, console, lifecycle, regions, runs_cli, web_app
from pdt.deploy import DECLINED, confirm, show_plan
from pdt.deploy_azure import (
    COMMON_PROVIDERS, JOBS_API_VERSION, MANAGEMENT_API, READ_ROLES, SECRET_MISSING_OR_NOT_GRANTED,
    SECRET_ROLE, STORAGE_RESOURCE, STORE_ROLE, VAULT_API_VERSION, VAULT_RESOURCE, access_token,
    arm_get, arm_list, arm_url, assign_role, az, az_json, azure_settings, check_condition_size,
    check_shared_names, clean_name, cli_credential_store, cost_estimate, deleted_vault,
    destroy_group, disable_secret_version, ensure_group_and_vault, ensure_secret, ensure_store,
    exchange_rate, group_can_be_deleted, held_token_store, list_remaining, managed_by_pdt,
    managed_secret, note_if_unreadable, other_pdt_apps, owned_by, portal_url, preflight,
    purge_secret, purge_vault, report_shared_kept, refuse_profile_change, require_managed,
    resource_id, retail_price, revoke_role, run_quiet, secret_actions, secret_name, secret_owned,
    secret_reads, secret_scope, secret_state, secret_versions, set_key_vault_secret,
    store_condition, store_description, store_exists, store_plan, store_reads, store_settings,
    store_url,
)
from pdt.deploy_azure_container_apps import (
    PROVIDERS, READ_THREADS, NoRedirect, acr_arm_auth_enabled, build_image, check_environment,
    enable_acr_arm_auth, ensure_environment, environment_actions, environment_release,
    environment_resource, has_image, job_name, job_tags, kept_line, lock_owner, log_query,
    place_values, pushed_image, read_held_roles, read_state, registry_reader, registry_resource,
    release_actions, release_environment, shared_locks, without_target,
)
from pdt.deploy_common import (
    BUILD_TAG, DEPLOY_TAG, FORCE_ENV, CostEstimate, build_in_cloud, convert_from_usd, ensure_image, fail, gather_secrets,
    image_action, report_cloud_name, run_secrets, skip_unchanged, store_cost_label, target_labels,
    warn_if_locked)
from pdt.utils.email_auth import can_prompt

APP_CONTAINER = "app"
ENV_SECRET = "pdt-env"
PROBE_PERIOD, PROBE_FAILURES = 5, 18
UPDATE_POLLS, UPDATE_POLL_SECONDS = 150, 2
READY_POLLS, READY_POLL_SECONDS = 60, 3
REDIRECTS = (301, 302, 303, 307, 308)
GATE_OPENER = urllib.request.build_opener(NoRedirect)
GRAPH = "https://graph.microsoft.com/v1.0"
REGISTRATION_TAG = "managed-by-pdt"
GUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
REGISTER_HINT = ("Your Azure account must be allowed to register applications in Microsoft "
                 "Entra: the role Application Developer allows it.")
# Dynamic security groups are the only way the gate can check domains and keep guests out: it
# checks group IDs and user IDs and no other claim
# (https://learn.microsoft.com/en-us/azure/container-apps/authentication).
DOMAIN_GROUP_PREFIX = "pdt-domain-"
DOMAIN_GROUP_DESCRIPTION = "Member accounts of {domain}, no guests. Managed by PDT."
DOMAIN_GROUP_HINT = ("The sign-in can restrict allowed_domains to member accounts of those "
                     "domains only with dynamic groups, which need a Microsoft Entra ID P1 "
                     "or P2 license. To keep guests out with no such license, remove "
                     "allowed_domains and list who may enter in allowed_groups.")
FREE_REQUESTS = 2_000_000
# The name the Azure portal gives the Container App secret that holds the client secret.
SIGNIN_SECRET = "microsoft-provider-authentication-secret"
SIGNIN_CREDENTIAL = "pdt-signin"
SIGNIN_END_TAG = "pdt-signin-secret-ends"
SIGNIN_RENEW_TAG = "pdt-signin-secret-renews"
NO_SIGNIN_SECRET = "none"
SIGNIN_DAYS, RENEW_DAYS = 365, 60
SIGNIN_SCOPES = "openid profile email"
MICROSOFT_GRAPH_APP = "00000003-0000-0000-c000-000000000000"
# Microsoft Entra may need some seconds before a new application's service principal answers.
CONSENT_WAITS = (5, 10, 20)
POLICY_LIFETIME = re.compile(r"P(\d+)([DMY])|(\d+) days")
LIFETIME_DAYS = {"D": 1, "M": 30, "Y": 365}
GOOGLE_SECRET = "pdt-google-signin"
GOOGLE_CLIENT_TAG = "google-client-id"
GOOGLE_APP_SECRET = "google-provider-authentication-secret"
GOOGLE_CLIENT_ID = re.compile(r"[0-9]+-[0-9a-z]+\.apps\.googleusercontent\.com")
# https://support.google.com/cloud/answer/15549257, https://support.google.com/cloud/answer/15549945
GOOGLE_CLIENTS = "https://console.cloud.google.com/auth/clients"
GOOGLE_AUDIENCE = "https://console.cloud.google.com/auth/audience"


def app_url(settings: dict, name: str, action: str = "") -> str:
    path = resource_id(settings, "Microsoft.App", "containerApps", name)
    return f"{MANAGEMENT_API}{path}{action}?api-version={JOBS_API_VERSION}"


def app_resource(settings: dict, name: str) -> dict | None:
    return arm_get(settings["token"], app_url(settings, name),
                   ("containerapp", "show", "--name", name))


def default_domain(environment: dict | None) -> str:
    """The environment's DNS suffix, or "" until the environment exists."""
    return str(((environment or {}).get("properties") or {}).get("defaultDomain") or "")


def site_url(name: str, domain: str) -> str:
    return f"https://{name}.{domain}/" if domain else ""


def redirect_uri(url: str, provider: str = "aad") -> str:
    return url + f".auth/login/{provider}/callback"


def memory_gib(app: dict) -> int:
    return web_app.resources(app, "azure")["cpu"] * web_app.AZURE_MIB_A_CPU // 1024


def signin_secret_name(app_name: str) -> str:
    """The Key Vault secret that holds the value of the sign-in's client secret."""
    return clean_name(f"pdt-{app_name}-signin", 127)


def vault_secret_url(settings: dict, sid: str) -> str:
    """The URL of the Key Vault secret with no version, so the app reads its newest one."""
    return f"https://{settings['vault']}.vault.azure.net/secrets/{sid}"


def app_body(settings: dict, app: dict, image: str, identity_id: str, secret_uri: str | None,
             storage_url: str | None, fingerprint: str, url: str,
             signin_uri: str | None = None, signin_ends: str = "",
             google_uri: str | None = None,
             read_urls: dict[str, str] | None = None) -> dict:
    """The Container App as the resource manager API takes it. `signin_uri` is the Key Vault
    secret that holds the value of the Microsoft sign-in's client secret (the body holds no
    secret value), `signin_ends` the date it ends, and `google_uri` the Key Vault secret for
    Google sign-in."""
    size = web_app.resources(app, "azure")
    port = web_app.port(app)
    env = [{"name": web_app.ENV_PORT, "value": str(port)},
           {"name": web_app.ENV_URL, "value": url}]
    secrets = []
    if secret_uri:
        env.append({"name": "PDT_ENV_JSON", "secretRef": ENV_SECRET})
        env.append({"name": "PDT_ENV_SECRET_RESOURCE", "value": secret_uri})
        secrets.append({"name": ENV_SECRET, "keyVaultUrl": secret_uri, "identity": identity_id})
    if signin_uri:
        secrets.append({"name": SIGNIN_SECRET, "keyVaultUrl": signin_uri, "identity": identity_id})
    if google_uri:
        secrets.append({"name": GOOGLE_APP_SECRET, "keyVaultUrl": google_uri,
                        "identity": identity_id})
    if storage_url:
        env.append({"name": "PDT_STORAGE_URL", "value": storage_url})
    if read_urls:
        env.append({"name": "PDT_STORAGE_READ_URLS", "value": json.dumps(read_urls, sort_keys=True)})
    if signin_ends:
        env.append({"name": lifecycle.SIGNIN_ENDS_ENV, "value": signin_ends})
    return {
        "location": settings["region"],
        "identity": {"type": "SystemAssigned,UserAssigned",
                     "userAssignedIdentities": {identity_id: {}}},
        "tags": job_tags(app["name"], fingerprint),
        "properties": {
            "environmentId": settings["environment"].resource_id(settings["subscription"]),
            "configuration": {
                "activeRevisionsMode": "Single",
                "ingress": {"external": True, "targetPort": port, "transport": "auto",
                            "allowInsecure": False},
                "registries": [{"server": f"{settings['registry']}.azurecr.io",
                                "identity": identity_id}],
                "secrets": secrets,
            },
            "template": {
                "containers": [{
                    "name": APP_CONTAINER, "image": image, "env": env,
                    "resources": {"cpu": float(size["cpu"]), "memory": f"{memory_gib(app)}Gi"},
                    "probes": [{"type": "Startup", "periodSeconds": PROBE_PERIOD,
                                "timeoutSeconds": PROBE_PERIOD, "failureThreshold": PROBE_FAILURES,
                                "httpGet": {"path": web_app.health_path(app), "port": port}}],
                }],
                "scale": {"minReplicas": size["min_instances"],
                          "maxReplicas": size["max_instances"],
                          "rules": [{"name": "http", "http": {"metadata": {
                              "concurrentRequests": str(size["concurrency"])}}}]},
            },
        },
    }


def put_app(settings: dict, name: str, app_name: str, body: dict, exists: bool,
            method: str = "put") -> dict:
    """Create or update the Container App with one PUT, or change part of it with a PATCH.
    Return it as Azure now holds it."""
    verb = "update" if exists else "create"
    with console.waiting(f"{console.escape(verb[:-1])}ing: Container App {console.value(name)}"):
        run_quiet("rest", "--method", method, "--url", app_url(settings, name),
                  "--body", json.dumps(body), retry_access=True, retry_internal=True)
        for _ in range(UPDATE_POLLS):
            resource = json.loads(run_quiet("rest", "--method", "get",
                                            "--url", app_url(settings, name)) or "{}")
            state = (resource.get("properties") or {}).get("provisioningState")
            if state in ("Failed", "Canceled"):
                fail(f"Azure could not {console.escape(verb)} Container App {console.value(name)} "
                     f"(provisioning state {console.value(state)}); "
                     f"{console.value(f'pdt logs {app_name}')} shows what the app wrote")
            if state == "Succeeded":
                return resource
            time.sleep(UPDATE_POLL_SECONDS)
        fail(f"Container App {console.value(name)} did not finish the {console.escape(verb)} after "
             f"{console.value(UPDATE_POLLS * UPDATE_POLL_SECONDS)} seconds (provisioning state "
             f"{console.value(state)})")


def write_tags(settings: dict, name: str, tags: dict[str, str]) -> bool:
    """Replace the app's tags with `tags`; a PATCH of the tags alone makes no new revision.
    False when the write failed."""
    return az_json("rest", "--method", "patch", "--url", app_url(settings, name),
                   "--body", json.dumps({"tags": tags})) is not None


def set_stopped(settings: dict, name: str, stopped: bool, resource: dict) -> None:
    """`resource` is the app as the resource manager API just returned it."""
    if ((resource.get("properties") or {}).get("runningStatus") == "Stopped") == stopped:
        return
    run_quiet("rest", "--method", "post",
              "--url", app_url(settings, name, "/stop" if stopped else "/start"),
              slow=f"{'stopping' if stopped else 'starting'}: Container App {console.value(name)}")


def restart(settings: dict, name: str, resource: dict | None) -> None:
    """Restart the app's running revision, so it reads its secrets again. A stopped app reads
    them when it starts."""
    properties = (resource or {}).get("properties") or {}
    revision = properties.get("latestRevisionName")
    if revision and properties.get("runningStatus") != "Stopped":
        run_quiet("containerapp", "revision", "restart", "--name", name,
                  "--resource-group", settings["resource_group"], "--revision", revision,
                  slow=f"restarting: Container App {console.value(name)}")


def is_public(resource: dict | None) -> bool:
    """Whether the app has its public address."""
    configuration = ((resource or {}).get("properties") or {}).get("configuration") or {}
    return bool((configuration.get("ingress") or {}).get("external"))


def gate_status(url: str) -> tuple[int, str]:
    """The HTTP status of a request with no sign-in, or 0 when no answer came, and the
    address a redirect names. A redirect is not followed."""
    try:
        with GATE_OPENER.open(urllib.request.Request(url, headers={"Accept": "application/json"}),
                              timeout=READY_POLL_SECONDS) as answer:
            return answer.status, ""
    except urllib.error.HTTPError as error:
        return error.code, str(error.headers.get("Location") or "")
    except OSError:
        return 0, ""


def wait_for_gate(url: str, name: str) -> None:
    """Wait until the deployed app answers at `url`. A request with no sign-in must get the
    gate's 401 or its redirect to the sign-in: a 5xx answer means no replica passed its
    startup check yet."""
    with console.waiting(f"waiting: {console.value(url)} to answer"):
        for _ in range(READY_POLLS):
            status, location = gate_status(url)
            if status == 401 or status in REDIRECTS and (
                    urllib.parse.urlsplit(location).netloc == "login.microsoftonline.com"
                    or "/.auth/login/" in location):
                return
            if 200 <= status < 400:
                fail(f"{console.value(url)} answers a request that has no sign-in (HTTP "
                     f"{console.value(status)}), so {console.value(name)} is open to everyone; "
                     f"run {console.value(f'pdt destroy {name}')} and deploy again")
            time.sleep(READY_POLL_SECONDS)
    fail(f"{console.value(url)} did not answer in "
         f"{console.value(READY_POLLS * READY_POLL_SECONDS)} seconds (last HTTP status "
         f"{console.value(status)}); {console.value(f'pdt logs {name}')} shows what the app wrote")


def tenant_domains() -> set[str] | None:
    """The domains of the signed-in Microsoft Entra tenant, or None when this sign-in may not
    read them."""
    answer = az_json("rest", "--method", "get",
                     "--url", f"{GRAPH}/organization?$select=verifiedDomains")
    if answer is None:
        return None
    return {str(domain.get("name")).lower() for tenant in answer.get("value") or []
            for domain in tenant.get("verifiedDomains") or []}


def audience_problems(app: dict, domains: set[str] | None,
                      whole_tenant: bool = False) -> tuple[list[str], list[str]]:
    """Who cannot sign in, as (problems that stop the deploy, cautions): the application pdt
    registers admits only accounts of the signed-in tenant."""
    wanted = app["auth"].get("allowed_domains") or []
    if domains is None:
        return [], (["pdt may not read the domains of your Microsoft Entra tenant, so it cannot "
                     "check that the accounts in allowed_domains can sign in"] if wanted else [])
    stops = [f"{other} is not a domain of your Microsoft Entra tenant, so its accounts cannot "
             "sign in" for other in wanted if other.lower() not in domains]
    cautions = []
    others = sorted(domains - {name.lower() for name in wanted})
    if whole_tenant and wanted and others:
        cautions.append("allowed_domains: without an Entra ID P1 or P2 license, the Azure "
                        "sign-in cannot check a domain, so the accounts of the other domains "
                        f"of your tenant can enter too: {', '.join(others)}")
    if wanted and app["auth"].get("allowed_groups"):
        cautions.append("allowed_domains and allowed_groups add to each other: a person who "
                        "matches one of them can enter. A group does not limit the domains")
    return stops, cautions


def guest_count() -> int | None:
    """The number of guest accounts in the tenant, or None when this sign-in may not count."""
    answer = az("rest", "--method", "get", "--headers", "ConsistencyLevel=eventual",
                "--url", f"{GRAPH}/users/$count?$filter=userType eq 'Guest'", "--output", "tsv")
    count = answer.stdout.strip()
    return int(count) if answer.returncode == 0 and count.isdigit() else None


def group_id(group: str) -> str:
    """The object ID of the Microsoft Entra security group with this email address, name, or
    object ID. The sign-in sees only security groups in a person's token."""
    if GUID.fullmatch(group):
        read = az_json("rest", "--method", "get",
                       "--url", f"{GRAPH}/groups/{group}?$select=id,securityEnabled")
        found = [read] if read else [{"id": group}]
    else:
        quoted = group.replace("'", "''")
        query = urllib.parse.quote(f"mail eq '{quoted}' or displayName eq '{quoted}'")
        answer = az_json("rest", "--method", "get",
                         "--url", f"{GRAPH}/groups?$filter={query}&$select=id,securityEnabled")
        if answer is None:
            fail(f"web.auth.allowed_groups: pdt could not read group {console.value(group)} from "
                 "your Microsoft Entra tenant; write the group's object ID in its place")
        found = answer.get("value") or []
    if len(found) != 1:
        fail(f"web.auth.allowed_groups: {console.value(group)} names "
             f"{'no group' if not found else f'{console.value(len(found))} groups'} in your Microsoft Entra "
             "tenant; write the email address, the name, or the object ID of one group")
    if found[0].get("securityEnabled") is False:
        fail(f"web.auth.allowed_groups: {console.value(group)} is not a security group, so the "
             "Azure sign-in never sees that a person is in it and keeps every member out; list "
             "a security group of your Microsoft Entra tenant instead")
    return str(found[0]["id"]).lower()


def domain_group_name(domain: str) -> str:
    """The Entra dynamic security group that holds member accounts of `domain`."""
    return f"{DOMAIN_GROUP_PREFIX}{domain.lower()}"


def domain_rule(domain: str) -> str:
    """The Entra dynamic membership rule for member accounts whose UPN ends in `@<domain>`."""
    return f'(user.userType -eq "Member") -and (user.userPrincipalName -endsWith "@{domain.lower()}")'


def domain_description(domain: str) -> str:
    return DOMAIN_GROUP_DESCRIPTION.format(domain=domain.lower())


def domain_groups(domain: str | None = None) -> list[dict] | None:
    """Each group of the tenant named `pdt-domain-<domain>` (or every `pdt-domain-*` group when
    `domain` is None), oldest first, or None when this sign-in may not read them."""
    if domain is None:
        clause = f"startswith(displayName,'{DOMAIN_GROUP_PREFIX}')"
    else:
        quoted = domain_group_name(domain).replace("'", "''")
        clause = f"displayName eq '{quoted}'"
    query = urllib.parse.quote(clause)
    answer = az_json("rest", "--method", "get", "--url",
                     f"{GRAPH}/groups?$filter={query}&$select=id,createdDateTime,description,"
                     "displayName,groupTypes,membershipRule,membershipRuleProcessingState,"
                     "securityEnabled")
    if answer is None:
        return None
    return sorted(answer.get("value") or [], key=lambda group: str(group.get("createdDateTime")))


def made_by_pdt_domain(group: dict, domain: str) -> bool:
    """Whether `group` is the domain group as pdt makes it: each account of a tenant can make
    a group with that name and choose its members."""
    return (bool(domain)
            and "DynamicMembership" in (group.get("groupTypes") or [])
            and group.get("securityEnabled") is True
            and group.get("membershipRule") == domain_rule(domain)
            and group.get("membershipRuleProcessingState") == "On"
            and group.get("description") == domain_description(domain))


def domain_group(domain: str) -> dict | None:
    """The group pdt made for `domain`, or None when no group has its name. Stops when the
    groups cannot be read, or when a group with its name is not the one pdt makes or is not
    the only one."""
    name = domain_group_name(domain)
    found = domain_groups(domain)
    if found is None:
        fail(f"web.auth.allowed_domains: pdt could not read group {console.value(name)} "
             "from your Microsoft Entra tenant; fix the access of your Azure account, or remove "
             "allowed_domains and list who may enter in allowed_groups")
    if len(found) > 1 or found and not made_by_pdt_domain(found[0], domain):
        fail(f"web.auth.allowed_domains: your Microsoft Entra tenant holds "
             f"{console.value(len(found))} group(s) named {console.value(name)}, and pdt "
             f"needs exactly one, with the membership rule {console.value(domain_rule(domain))} "
             f"and the description {console.value(domain_description(domain))}. Each account of "
             "the tenant can make a group with this name and choose its members, so pdt does not "
             "admit one it did not make. Rename or delete the other groups and deploy again, or "
             "remove allowed_domains and list who may enter in allowed_groups")
    return found[0] if found else None


def deletable_domain_groups() -> list[dict]:
    """Each `pdt-domain-*` group that pdt made and is the only group with its name."""
    found = domain_groups()
    if found is None:
        console.note(f"pdt could not read {console.value(DOMAIN_GROUP_PREFIX + '*')} groups "
                     "from Microsoft Entra, so it keeps them")
        return []
    by_name: dict[str, list[dict]] = {}
    for group in found:
        by_name.setdefault(str(group.get("displayName") or ""), []).append(group)
    deletable = []
    for group_name, matches in sorted(by_name.items()):
        domain = group_name.removeprefix(DOMAIN_GROUP_PREFIX)
        if len(matches) == 1 and made_by_pdt_domain(matches[0], domain):
            deletable.append(matches[0])
        else:
            console.note(f"group {console.value(group_name)} in Microsoft Entra is not the one "
                         "pdt makes; keeping it")
    return deletable


def has_premium() -> bool | None:
    """Whether the tenant has an active Microsoft Entra ID P1 or P2 license, which a group with
    a membership rule needs. None when this sign-in may not read the licenses."""
    answer = az_json("rest", "--method", "get", "--url",
                     f"{GRAPH}/subscribedSkus?$select=capabilityStatus,prepaidUnits,servicePlans")
    if answer is None:
        return None
    for sku in answer.get("value") or []:
        units = sku.get("prepaidUnits")
        if sku.get("capabilityStatus") != "Enabled" or units is not None and not (
                units.get("enabled") or 0) > 0:
            continue
        if any(str(plan.get("servicePlanName")).startswith("AAD_PREMIUM")
               and plan.get("provisioningStatus") == "Success"
               for plan in sku.get("servicePlans") or []):
            return True
    return False


def ensure_domain_group(domain: str, existing: dict | None) -> str:
    """Create the dynamic security group for `domain` when it is missing. Returns its object
    ID. Another deploy can create it at the same time, so the oldest group pdt made is the
    one every deploy uses, and a deploy deletes the one it made when that is not the oldest."""
    if existing:
        return existing["id"]
    name = domain_group_name(domain)
    console.step(f"creating group {console.value(name)} in Microsoft Entra")
    created = az_json("rest", "--method", "post", "--url", f"{GRAPH}/groups", "--body", json.dumps({
        "displayName": name, "mailNickname": clean_name(name, 64), "mailEnabled": False,
        "securityEnabled": True, "groupTypes": ["DynamicMembership"],
        "membershipRule": domain_rule(domain), "membershipRuleProcessingState": "On",
        "description": domain_description(domain)}))
    found = domain_groups(domain) or []
    if created and not any(group.get("id") == created["id"] for group in found):
        found.append(created)
    made = [group for group in found if made_by_pdt_domain(group, domain)]
    if len(made) != len(found) or not made:
        fail(f"could not create group {console.value(name)} in Microsoft Entra. "
             + DOMAIN_GROUP_HINT)
    if created and created["id"] != made[0]["id"]:
        az("rest", "--method", "delete", "--url", f"{GRAPH}/groups/{created['id']}")
    return made[0]["id"]


def registration(name: str) -> dict | None:
    """The Microsoft Entra application named `name`, or None. Stops when the applications
    cannot be read, so a read error never registers a second application."""
    found = az_json("ad", "app", "list", "--display-name", name)
    if found is None:
        fail(f"pdt could not read application {console.value(name)} from Microsoft Entra. "
             + REGISTER_HINT)
    return found[0] if found else None


def pdt_applications() -> list[str] | None:
    """The object IDs of every application pdt registered in the tenant, or None when this
    sign-in may not read them."""
    return az_json("ad", "app", "list", "--all", "--filter",
                   f"tags/any(tag: tag eq '{REGISTRATION_TAG}')", "--query", "[].id")


def ensure_registration(name: str, url: str, existing: dict | None) -> dict:
    """Register the application built-in authentication signs visitors in with, or update it.
    Returns the application. A new one carries pdt's tag from its first moment, so a deploy
    that stops after it leaves no application that the next deploy refuses."""
    wanted = {"signInAudience": "AzureADMyOrg", "tags": [REGISTRATION_TAG],
              # The token names the visitor's groups only when the application asks for them.
              "groupMembershipClaims": "SecurityGroup",
              "web": {"redirectUris": [redirect_uri(url)],
                      "implicitGrantSettings": {"enableIdTokenIssuance": True}}}
    if existing is None:
        console.step(f"registering application {console.value(name)} in Microsoft Entra")
        existing = az_json("rest", "--method", "post", "--url", f"{GRAPH}/applications",
                           "--headers", "Content-Type=application/json",
                           "--body", json.dumps({"displayName": name, **wanted}))
        if not existing:
            fail(f"could not register application {console.value(name)} in Microsoft Entra. "
                 + REGISTER_HINT)
    else:
        run_quiet("rest", "--method", "patch", "--url", f"{GRAPH}/applications/{existing['id']}",
                  "--headers", "Content-Type=application/json", "--body", json.dumps(wanted),
                  hints={"Authorization_RequestDenied": REGISTER_HINT})
    if az_json("ad", "sp", "show", "--id", existing["appId"]) is None:
        run_quiet("ad", "sp", "create", "--id", existing["appId"])
    return existing


def signin_credentials(registered: dict | None) -> list[dict]:
    """The client secrets pdt created on the application, the one that ends last first.
    Microsoft Entra gives their end dates and IDs, never their values."""
    found = [credential for credential in (registered or {}).get("passwordCredentials") or []
             if credential.get("displayName") == SIGNIN_CREDENTIAL]
    return sorted(found, key=lambda credential: credential["endDateTime"], reverse=True)


def day_reached(day: str) -> bool:
    """Whether today (UTC) is the date `day` (YYYY-MM-DD...) or later. True when `day` is no
    date."""
    try:
        return datetime.date.fromisoformat(day[:10]) <= datetime.datetime.now(datetime.UTC).date()
    except ValueError:
        return True


def renew_day(credential: dict) -> str:
    """The date from which a deploy replaces this client secret: RENEW_DAYS before its end,
    or a third of its lifetime before its end when a policy of the tenant made it short."""
    last_day = datetime.date.fromisoformat(credential["endDateTime"][:10])
    try:
        start = datetime.date.fromisoformat(str(credential.get("startDateTime"))[:10])
    except ValueError:
        start = last_day - datetime.timedelta(days=SIGNIN_DAYS)
    early = min(RENEW_DAYS, max(0, (last_day - start).days // 3))
    return (last_day - datetime.timedelta(days=early)).isoformat()


def held_signin_secret(registered: dict | None, secret_ends: str) -> dict | None:
    """The newest client secret pdt created, when the Container App holds it: its tag names
    the end date `secret_ends`."""
    credentials = signin_credentials(registered)
    if not credentials or secret_ends != credentials[0]["endDateTime"][:10]:
        return None
    return credentials[0]


def add_signin_secret(object_id: str, days: int):
    end = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=days)
    return az("rest", "--method", "post", "--url", f"{GRAPH}/applications/{object_id}/addPassword",
              "--headers", "Content-Type=application/json", "--body", json.dumps({
                  "passwordCredential": {"displayName": SIGNIN_CREDENTIAL,
                                         "endDateTime": f"{end:%Y-%m-%dT%H:%M:%SZ}"}}))


def permitted_days(refusal: str) -> int:
    """The lifetime in days that a refusal of Microsoft Entra permits, one day less so that the
    clocks of this computer and Microsoft Entra may differ, or 0 when it names none."""
    found = POLICY_LIFETIME.search(refusal)
    if not found:
        return 0
    days = int(found[3]) if found[3] else int(found[1]) * LIFETIME_DAYS[found[2]]
    return days - 1 if days >= 2 else days


def ensure_signin_secret(settings: dict, name: str, sid: str, app_name: str, object_id: str,
                         held: dict | None, keep: bool) -> dict | None:
    """The client secret of the sign-in. `held` is the one the Container App holds, with its
    value in Key Vault secret `sid`. With `keep`, return it. Otherwise create one and write its
    value to `sid` alone. When a policy of the tenant allows no new client secret, return
    `held` until its end, and None when there is none."""
    if keep:
        return held
    console.step(f"creating a client secret for the sign-in on application {console.value(name)}")
    answer = add_signin_secret(object_id, SIGNIN_DAYS)
    if answer.returncode != 0 and permitted_days(answer.stderr):
        answer = add_signin_secret(object_id, permitted_days(answer.stderr))
    if answer.returncode != 0:
        if "policy" not in answer.stderr.lower():
            console.say(console.escape(answer.stderr.strip()))
            fail(f"could not create a client secret on application {console.value(name)} in "
                 "Microsoft Entra; fix the problem above and re-run")
        if held and not day_reached(held["endDateTime"]):
            console.warn("A policy of your Microsoft Entra tenant allows no new client secret on "
                         f"application {console.value(name)}, so the sign-in keeps the one it "
                         f"has, which ends on {console.value(held['endDateTime'][:10])}. After "
                         "that day a person in no permitted group gets an error page (HTTP 500), "
                         "and a person in more than six groups cannot enter.")
            return held
        console.warn("A policy of your Microsoft Entra tenant allows no client secret on "
                     f"application {console.value(name)}, so the sign-in works without one. A "
                     "person in no permitted group gets an error page (HTTP 500), and a person "
                     "in more than six groups cannot enter.")
        return None
    created = json.loads(answer.stdout)
    console.step(f"writing Key Vault secret {console.value(sid)}")
    set_key_vault_secret(settings["vault"], sid, created.pop("secretText"), app_name)
    return created


def remove_old_signin_secrets(registered: dict, signin: dict, previous: dict | None) -> None:
    """Remove each client secret pdt created on the application, except `signin` and
    `previous`, the one the app held before this deploy: a replica that started before it
    may still use that one until it ends."""
    keep = {signin["keyId"]}
    if previous and not day_reached(previous["endDateTime"]):
        keep.add(previous["keyId"])
    for credential in signin_credentials(registered):
        if credential["keyId"] not in keep:
            az_json("rest", "--method", "post",
                    "--url", f"{GRAPH}/applications/{registered['id']}/removePassword",
                    "--headers", "Content-Type=application/json",
                    "--body", json.dumps({"keyId": credential["keyId"]}))


def ensure_consent(client_id: str) -> bool:
    """Grant the sign-in's Microsoft Graph permissions for every account of the tenant, so
    no visitor gets a permissions question. False when Microsoft Entra refused."""
    ids = []
    for app_id in (client_id, MICROSOFT_GRAPH_APP):
        principal = None
        for seconds in (0, *CONSENT_WAITS):
            time.sleep(seconds)
            principal = az_json("rest", "--method", "get", "--url",
                                f"{GRAPH}/servicePrincipals(appId='{app_id}')?$select=id")
            if principal:
                break
        if not principal:
            return False
        ids.append(principal["id"])
    client, resource = ids
    grants = az_json("rest", "--method", "get", "--url",
                     f"{GRAPH}/oauth2PermissionGrants?$filter=clientId eq '{client}'")
    if grants is None:
        return False
    for grant in grants.get("value") or []:
        if grant.get("resourceId") == resource and grant.get("consentType") == "AllPrincipals":
            granted = (grant.get("scope") or "").split()
            missing = [scope for scope in SIGNIN_SCOPES.split() if scope not in granted]
            if not missing:
                return True
            return az("rest", "--method", "patch",
                      "--url", f"{GRAPH}/oauth2PermissionGrants/{grant['id']}",
                      "--headers", "Content-Type=application/json",
                      "--body", json.dumps({"scope": " ".join(granted + missing)})).returncode == 0
    return az("rest", "--method", "post", "--url", f"{GRAPH}/oauth2PermissionGrants",
              "--headers", "Content-Type=application/json", "--body", json.dumps({
                  "clientId": client, "consentType": "AllPrincipals", "resourceId": resource,
                  "scope": SIGNIN_SCOPES})).returncode == 0


def auth_body(settings: dict, client_id: str, groups: list[str] | None,
              signin_secret: bool = False) -> dict:
    """Built-in authentication for the app: Microsoft sign-in for every request, and entry
    for a member of one of `groups` alone (their object IDs). With None, every account of
    the tenant enters. `signin_secret` says that the app holds the client secret."""
    provider = {"enabled": True, "registration": {
        "clientId": client_id,
        "openIdIssuer": f"https://login.microsoftonline.com/{settings['tenant']}/v2.0"}}
    if signin_secret:
        provider["registration"]["clientSecretSettingName"] = SIGNIN_SECRET
    if groups is not None:
        provider["validation"] = {
            "defaultAuthorizationPolicy": {"allowedPrincipals": {"groups": groups}}}
    return {"properties": {
        "platform": {"enabled": True},
        "globalValidation": {"unauthenticatedClientAction": "RedirectToLoginPage",
                             "redirectToProvider": "azureactivedirectory"},
        "identityProviders": {"azureActiveDirectory": provider}}}


def google_auth_body(client_id: str) -> dict:
    """Built-in authentication for the app: Google sign-in for every request. The gate can
    check no domain and no group of a Google account
    (https://learn.microsoft.com/en-us/azure/templates/microsoft.app/containerapps/authconfigs),
    so the client's audience Internal decides who signs in."""
    return {"properties": {
        "platform": {"enabled": True},
        "globalValidation": {"unauthenticatedClientAction": "RedirectToLoginPage"},
        "identityProviders": {"google": {
            "enabled": True,
            "registration": {"clientId": client_id, "clientSecretSettingName": GOOGLE_APP_SECRET},
            "login": {"scopes": ["openid", "profile", "email"]}}}}}


def google_secret(settings: dict) -> dict | None:
    vault = arm_get(settings["token"], arm_url(resource_id(
        settings, "Microsoft.KeyVault", "vaults", settings["vault"])),
        ("keyvault", "show", "--name", settings["vault"]))
    if vault is None:
        return None
    url = f"https://{settings['vault']}.vault.azure.net/secrets/{GOOGLE_SECRET}"
    return arm_get(access_token(VAULT_RESOURCE), f"{url}?api-version={VAULT_API_VERSION}",
                   ("keyvault", "secret", "show", "--vault-name", settings["vault"]),
                   missing=SECRET_MISSING_OR_NOT_GRANTED)


def google_client(held: dict | None) -> str:
    return str(((held or {}).get("tags") or {}).get(GOOGLE_CLIENT_TAG) or "")


def ask_google_client(callback: str) -> tuple[str, str]:
    console.heading("Google sign-in client")
    console.say("Google has no way for pdt to create the client that signs your visitors in, "
                "so you create it once in the Google Cloud console. It takes about 3 minutes.")
    console.bullet(f"1. Open {console.value(GOOGLE_AUDIENCE)} and choose a project of your "
                   "Google organization. If Google asks you to get started, give the app a "
                   "name such as pdt sign-in and your email address.")
    console.bullet(f"2. Set the audience to {console.value('Internal')}, so that only accounts "
                   "of your Google organization can sign in.")
    console.bullet(f"3. Open {console.value(GOOGLE_CLIENTS)}, click "
                   f"{console.value('Create client')}, and choose the application type "
                   f"{console.value('Web application')}.")
    console.bullet(f"4. Under {console.value('Authorized redirect URIs')}, add "
                   f"{console.value(callback)}, then click {console.value('Create')}.")
    console.bullet("5. Copy the client ID and the client secret. Google shows the whole secret "
                   "only now.")
    if not console.confirm("Is the audience of the project Internal?"):
        fail("with another audience, Google signs in accounts outside your organization; set "
             f"the audience to Internal at {console.value(GOOGLE_AUDIENCE)} and deploy again")
    client_id = console.ask("Client ID")
    while not GOOGLE_CLIENT_ID.fullmatch(client_id):
        console.warn("A client ID looks like 1234-abcd.apps.googleusercontent.com.")
        client_id = console.ask("Client ID")
    client_secret = console.secret("Client secret: ")
    if not client_secret:
        fail("the Google sign-in needs the client secret; deploy again and paste it")
    return client_id, client_secret


def add_redirect(client_id: str, callback: str, can_ask: bool) -> None:
    console.say(f"Add {console.value(callback)} to the {console.value('Authorized redirect URIs')} "
                f"of Google client {console.value(client_id)}: open "
                f"{console.value(GOOGLE_CLIENTS)}, click the client, add the URI, and click "
                f"{console.value('Save')}. Google can take from 5 minutes to a few hours to "
                "accept it, and the sign-in fails until then.")
    if can_ask:
        console.read("Press Enter when you saved it: ")


def google_users(settings: dict, resources: list, own: str) -> list[str]:
    """The other Container Apps of the group that read the Google client secret."""
    users = []
    for resource in resources:
        name = str(resource.get("name"))
        if str(resource.get("type")).lower() != "microsoft.app/containerapps" or name == own:
            continue
        held = app_resource(settings, name) or {}
        secrets = ((held.get("properties") or {}).get("configuration") or {}).get("secrets") or []
        if any(secret.get("name") == GOOGLE_APP_SECRET for secret in secrets):
            users.append(name)
    return users


def web_prices(region: str, currency: str) -> dict[str, float]:
    """The prices `price_list` does not read, in the currency it shows."""
    meters = {"idle vCPU": "Standard vCPU Idle Usage", "idle memory": "Standard Memory Idle Usage",
              "requests": "Standard Requests"}

    def read(in_currency: str) -> dict[str, float]:
        return {name: retail_price(region, "Azure Container Apps", meter, "Standard", "",
                                   currency=in_currency)[0] for name, meter in meters.items()}

    try:
        return read(currency)
    except Exception:
        if currency == "USD":
            raise
    prices, _shown, _converted = convert_from_usd(
        list(read("USD").items()), currency, ("Azure's rate", lambda: exchange_rate(currency)))
    return dict(prices)


def web_cost(app: dict, settings: dict, price_read: Future, usage: tuple[int, int] | None,
             num_secrets: int) -> CostEstimate:
    """Monthly cost at the use a new web app gets on every provider (web_app.VISITS_A_WEEKDAY).
    An instance that `min_instances` keeps running bills the active rate while it serves and
    the idle rate the rest of the month; any other instance bills only while it runs."""
    size = web_app.resources(app, "azure")
    cpu, gib = size["cpu"], memory_gib(app)
    visits = (web_app.VISITS_A_WEEKDAY * web_app.WEEKDAYS_A_MONTH
              + web_app.VISITS_A_WEEKEND_DAY * web_app.WEEKEND_DAYS_A_MONTH)
    kept = size["min_instances"]
    requests = visits * web_app.REQUESTS_A_VISIT
    try:
        unit, shown, converted = price_read.result()
        if kept:
            seconds = visits * web_app.SECONDS_A_VISIT
            label = (f"Container App: {seconds / 3600:,.0f} h a month of requests (new app; at "
                     "the active rate)")
        else:
            seconds = visits * (web_app.SECONDS_A_VISIT + web_app.AZURE_COOL_DOWN)
            label = (f"Container App: {seconds / 3600:,.0f} h a month (new app; an instance runs "
                     f"{web_app.AZURE_COOL_DOWN} s more after its last request)")
        items = [(label, seconds * (cpu * unit["vCPU"] + gib * unit["memory"]))]
        if kept or requests > FREE_REQUESTS:
            extra = web_prices(settings["region"], shown)
            if kept:
                items.append((f"{kept} idle instance(s) kept running",
                              max(0.0, kept * web_app.MONTH_SECONDS - seconds)
                              * (cpu * extra["idle vCPU"] + gib * extra["idle memory"])))
            if requests > FREE_REQUESTS:
                items.append((f"Requests: {requests:,.0f} a month (2 million free)",
                              (requests - FREE_REQUESTS) / 1_000_000 * extra["requests"]))
    except Exception as exc:
        fail(f"could not calculate the required monthly cost estimate: "
             f"{console.escape(str(exc))}")
    items += [(web_app.gate(app, "azure"), 0.0),
              ("Container Registry (Basic, shared)", unit["registry"] * 30.44)]
    items.append((f"Key Vault: {num_secrets + 1} secret(s), read at each start", 0.0))
    if usage is not None:
        count, size_bytes = usage
        items.append((store_cost_label(count, size_bytes),
                      size_bytes / 1024 ** 3 * unit["storage"]))
    estimate = cost_estimate(settings["region"], items,
                             "excludes ACR storage, Log Analytics ingestion, and network egress",
                             shown, converted)
    estimate.prices += f", {cpu:g} vCPU / {gib:g} GiB billed per second while a replica runs"
    return estimate


def signin_stored(settings: dict, vault_token: str, sid: str, app_name: str) -> bool:
    """Whether Key Vault secret `sid` exists and belongs to `app_name`. Reads the tags of its
    versions, not its value. Stops when another owner has it."""
    versions = secret_versions(settings, vault_token, sid)
    if versions and not managed_secret(versions, app_name):
        fail(f"Key Vault secret {console.value(sid)} already exists but is not owned by PDT app "
             f"{console.value(app_name)}; choose another Key Vault")
    return bool(versions)


def deploy(app: dict, assume_yes: bool, plan_only: bool = False) -> int:
    console.status("Checking your Azure sign-in...")
    settings = preflight(app, azure_settings(app))
    name = app["name"]
    resource_name = job_name(settings, name)
    report_cloud_name(f"Azure web app {console.value(name)} -> {console.value(resource_name)}")
    values = gather_secrets(app)
    target = target_labels(app, "linux/amd64", values, place_values(settings))
    with console.waiting(f"reading: Container App {console.value(resource_name)}"):
        current = app_resource(settings, resource_name)
    held_tags = (current or {}).get("tags") or {}
    secret_ends = held_tags.get(SIGNIN_END_TAG) or ""
    renew = (current is not None and secret_ends != NO_SIGNIN_SECRET
             and day_reached(held_tags.get(SIGNIN_RENEW_TAG) or ""))
    if not renew and skip_unchanged(app, held_tags, target, plan_only):
        return 0
    cloud = build_in_cloud(app, "ACR Tasks", "linux/amd64")
    payload = json.dumps(values, sort_keys=True)
    sid = secret_name(name)
    signin_sid = signin_secret_name(name)
    rg = settings["resource_group"]
    gate = web_app.gate(app, "azure")
    google = web_app.auth_provider(app) == "google"
    can_ask = not assume_yes and can_prompt(None)

    console.status("Checking current state in Azure subscription "
                   f"{console.value(settings['subscription'])} "
                   f"({console.value(settings['region'])})...")
    locks = shared_locks(settings, lock_owner(name))
    read_apps = config.storage_read(app)
    has_own_store = bool(app["storage"])
    store = store_settings(settings) if (has_own_store or read_apps) else None
    vault_token = access_token(VAULT_RESOURCE)
    state = read_state(settings, name, bool(values), vault_token, locks, store,
                       held_token_store(settings, name, access_token(STORAGE_RESOURCE))
                       if has_own_store else None, regions.local_currency())
    groups, wanted_domains, existing_domains = [], [], {}
    registered, cautions, whole_tenant = None, [], False
    if not google:
        with console.waiting("reading: Microsoft Entra"):
            verified = tenant_domains()
            stops, _ = audience_problems(app, verified)
            if stops:
                fail("web.auth: " + "; ".join(console.escape(problem) for problem in stops))
            groups = [group_id(group) for group in app["auth"].get("allowed_groups") or []]
            wanted_domains = list(dict.fromkeys(
                domain.lower() for domain in app["auth"].get("allowed_domains") or []))
            if wanted_domains:
                existing_domains = {domain: domain_group(domain) for domain in wanted_domains}
                premium = True if any(existing_domains.values()) else has_premium()
                if premium is None:
                    fail("web.auth.allowed_domains: pdt may not read the licenses of your Microsoft "
                         "Entra tenant, so it cannot tell whether it can create dynamic domain "
                         "groups. Sign in with an account that may read them (the role Directory "
                         "Readers allows it), or remove allowed_domains and list who may enter in "
                         "allowed_groups")
                whole_tenant = not premium
            _stops, cautions = audience_problems(app, verified, whole_tenant=whole_tenant)
            if whole_tenant:
                guests = guest_count()
                counted = ("an unknown number of guest accounts" if guests is None
                           else f"{guests} guest account(s)")
                cautions.append(f"allowed_domains: every account of your tenant can enter, guest "
                                f"accounts too: the tenant has {counted} today, and each guest "
                                "account added later can enter as well. " + DOMAIN_GROUP_HINT)
            registered = registration(resource_name)
    for caution in cautions:
        console.warn(f"web.auth: {console.escape(caution)}")
    if registered is not None and REGISTRATION_TAG not in (registered.get("tags") or []):
        fail(f"Microsoft Entra application {console.value(resource_name)} exists but is not "
             "managed by PDT")
    check_shared_names(settings, state["resources"])
    refuse_profile_change(state["resources"], name, "web")
    group = state["group"]
    require_managed(group, f"resource group {console.value(rg)}")
    registry = state["registry"]
    require_managed(registry, f"ACR {console.value(settings['registry'])}")
    environment = state["environment"]
    check_environment(settings, environment)
    environment_exists = environment is not None
    identity = state["identity"]
    require_managed(identity, f"managed identity {console.value(settings['identity'])}")
    logs_exist = shared_group_exists = False
    shared_group = None
    if settings["environment"].managed:
        shared_group = state["shared_group"]
        require_managed(shared_group,
                        f"resource group {console.value(settings['environment'].resource_group)}")
        shared_group_exists = shared_group is not None
        workspace = state["workspace"]
        require_managed(workspace,
                        f"Log Analytics workspace {console.value(settings['workspace'])}")
        logs_exist = workspace is not None
    arm_auth_enabled = acr_arm_auth_enabled(registry)
    if current and not owned_by(current, name):
        fail(f"Container App {console.value(resource_name)} already exists but is not owned by "
             f"PDT app {console.value(name)}; choose another resource group")
    missing_locks = state["missing_locks"]
    vault_exists, current_secret = secret_state(settings, sid, name, state["secret"])
    client_id = ""
    if google:
        with console.waiting(f"reading: Key Vault secret {console.value(GOOGLE_SECRET)}"):
            held_client = google_secret(settings)
        require_managed(held_client, f"Key Vault secret {console.value(GOOGLE_SECRET)}")
        client_id = google_client(held_client)
        if not client_id and not plan_only and not can_ask:
            fail(f"web.auth.provider: google: Key Vault {console.value(settings['vault'])} "
                 "holds no Google sign-in client yet, and only a person can create one; run "
                 f"{console.value(f'pdt deploy {name}')} at a terminal, without --yes, and it "
                 "asks for the client")
    store_present = False
    usage = None
    if store:
        store_found, store_used = state["store"]
        store_present = store_exists(store, store_found)
        if has_own_store:
            usage = store_used if store_present else (0, 0)
            note_if_unreadable(usage)
    previous = None if google else held_signin_secret(registered, secret_ends)
    held = previous if not google and vault_exists and signin_stored(
        settings, vault_token, signin_sid, name) else None
    keep = (held is not None and not day_reached(renew_day(held))
            and not os.environ.get(FORCE_ENV))
    principal = ((current or {}).get("identity") or {}).get("principalId")
    old_store = store_settings(settings)
    stale = []
    if principal and not values and vault_exists:
        stale.append((secret_scope(settings, sid), principal, SECRET_ROLE))
    if principal and not store:
        stale.append((old_store["container_id"], principal, STORE_ROLE))
    read_held_roles(settings, sid, values, store, store_present, vault_exists, identity, current,
                    stale)
    stale = [key for key in stale if READ_ROLES.get(key)]
    url = site_url(resource_name, default_domain(environment))
    shown_url = url or f"https://{resource_name}.<environment domain>/"

    image = f"{settings['registry']}.azurecr.io/{name}:latest"
    actions = ["register required Azure resource providers"]
    actions += environment_actions(settings, environment_exists, logs_exist, shared_group_exists)
    actions.append(console.Markup(("use existing" if group else "create")
                                  + f" resource group {console.value(rg)}"))
    actions.append(console.Markup(("use existing" if registry else "create")
                                  + f" ACR {console.value(settings['registry'])} (Basic)"))
    actions.append(console.Markup(
        ("keep" if arm_auth_enabled else "enable")
        + f" ACR authentication-as-arm on {console.value(settings['registry'])} "
        "(required for managed-identity image pulls)"))
    for lock in locks:
        actions.append(console.Markup(
            f"hold lock {console.value(lock.name)} on {lock.label} during the deploy"))
    actions.append(console.Markup(("use existing" if identity else "create")
                                  + f" managed identity {console.value(settings['identity'])}"))
    actions.append(console.Markup(("use existing" if vault_exists else "create")
                                  + f" Key Vault {console.value(settings['vault'])} (RBAC)"))
    actions.append("ensure scoped Key Vault secret permissions for the deployer "
                   "and managed identity")
    if store:
        check_condition_size(name, read_apps, write=has_own_store)
        actions += store_plan(store, store_present, name, resource_name, read_apps,
                              write=has_own_store)
    actions.append(image_action(
        app, console.Markup(f"build and push image {console.value(image)}"),
        "ACR Tasks" if cloud else ""))
    actions += secret_actions(sid, values, current_secret, payload)
    if values:
        actions.append(console.Markup(f"allow {console.value(resource_name)} to update its own "
                                      f"Key Vault secret {console.value(sid)}"))
    if (secret_scope(settings, sid), principal, SECRET_ROLE) in stale:
        actions.append(console.Markup(f"revoke {console.value(resource_name)}'s access to Key "
                                      f"Vault secret {console.value(sid)} (the app has no env "
                                      "values now)"))
    if (old_store["container_id"], principal, STORE_ROLE) in stale:
        actions.append(console.Markup(f"revoke {console.value(resource_name)}'s write access to "
                                      f"{store_description(old_store)} (storage is off now)"))
    size = web_app.resources(app, "azure")
    actions.append(console.Markup(
        ("update" if current else "create")
        + f" Container App {console.value(resource_name)}: {console.value(str(size['cpu']))} vCPU, "
        f"{console.value(size['memory'])}, {console.value(str(size['min_instances']))} to "
        f"{console.value(str(size['max_instances']))} instances, "
        f"{console.value(str(size['concurrency']))} requests each, "
        f"{console.value(str(size['timeout']))} s timeout, port "
        f"{console.value(str(web_app.port(app)))}, health check on "
        f"{console.value(web_app.health_path(app))}"
        + (" (paused)" if app["pause"] else "")))
    if google:
        callback = redirect_uri(shown_url, "google")
        if client_id:
            actions.append(console.Markup(f"use Google sign-in client {console.value(client_id)} "
                                          f"from Key Vault secret {console.value(GOOGLE_SECRET)}"))
            if current is None:
                actions.append(console.Markup(
                    f"ask you to add {console.value(callback)} to the redirect URIs of the "
                    "client in the Google Cloud console"))
        else:
            actions.append(console.Markup(
                "ask you to create a Google sign-in client in the Google Cloud console (audience "
                f"Internal, redirect URI {console.value(callback)}) and to paste its ID and "
                f"secret; keep them in Key Vault secret {console.value(GOOGLE_SECRET)}. Only a "
                f"person can answer, so run {console.value(f'pdt deploy {name}')} at a "
                "terminal, without --yes"))
    else:
        actions.append(console.Markup(
            ("use existing" if registered else "register")
            + f" application {console.value(resource_name)} in your Microsoft Entra tenant, for the "
            "sign-in of accounts of that tenant"))
        if not keep:
            actions.append(console.Markup(
                ("replace" if previous else "create")
                + f" the client secret of the sign-in on application {console.value(resource_name)}, "
                f"valid {console.value(str(SIGNIN_DAYS))} days or as long as a policy of your tenant "
                f"allows, and keep its value in Key Vault secret {console.value(signin_sid)} alone"
                + (" (the old one stays until it ends)" if previous else "")))
        actions.append("grant the sign-in's permissions for every account of your Microsoft Entra "
                       "tenant, so no person gets a permissions question")
    actions.append(console.Markup(f"put {console.value(gate)} in front of "
                                  f"{console.value(shown_url)}"
                                  + ("" if is_public(current) else ", then make it public")))
    if google:
        for domain in app["auth"].get("allowed_domains") or []:
            actions.append(console.Markup(
                f"let every account of the Google organization of {console.value(domain)} "
                "enter (the audience Internal of the client does that)"))
    elif whole_tenant:
        actions.append("let every account of your Microsoft Entra tenant enter, guest accounts "
                       "too")
    elif wanted_domains:
        for domain in wanted_domains:
            actions.append(console.Markup(
                ("use existing" if existing_domains[domain] else "create")
                + f" Microsoft Entra group {console.value(domain_group_name(domain))} (member "
                f"accounts of {console.value(domain)}, no guests) and let its members enter"))
    if not whole_tenant:
        for group_name in app["auth"].get("allowed_groups") or []:
            actions.append(console.Markup(f"let the members of {console.value(group_name)} enter"))
    cost = web_cost(app, settings, state["price_read"], usage, 1 if values else 0)
    if plan_only:
        return show_plan(actions, cost)
    if not confirm(actions, assume_yes, cost):
        console.warn("Aborted; nothing was changed.")
        return DECLINED

    if without_target(held_tags) != held_tags and not write_tags(settings, resource_name,
                                                                 without_target(held_tags)):
        fail(f"removing tag {console.value(DEPLOY_TAG)} from Container App "
             f"{console.value(resource_name)} failed; nothing was changed. Run the deploy again.")
    found = {"Microsoft.App": environment_exists or current is not None,
             "Microsoft.ContainerRegistry": registry is not None,
             "Microsoft.OperationalInsights": logs_exist,
             "Microsoft.KeyVault": vault_exists,
             "Microsoft.ManagedIdentity": identity is not None}
    ensure_environment(settings, environment_exists, logs_exist, shared_group)
    vault_id = ensure_group_and_vault(
        settings, tuple(name for name in (*COMMON_PROVIDERS, *PROVIDERS) if not found[name]),
        vault_exists, group)
    if registry is None:
        console.step(f"creating ACR {console.value(settings['registry'])}")
        run_quiet("acr", "create", "--name", settings["registry"],
                  "--resource-group", rg, "--location", settings["region"],
                  "--sku", "Basic", "--admin-enabled", "false",
                  "--tags", "managed-by=pdt",
                  slow=f"creating: ACR {console.value(settings['registry'])}")
    for lock in missing_locks:
        lock.create()
    if not identity:
        console.step(f"creating managed identity {console.value(settings['identity'])}")
        created = az_json("identity", "create", "--name", settings["identity"],
                          "--resource-group", rg, "--location", settings["region"],
                          "--tags", "managed-by=pdt")
        identity = created and {"id": created["id"],
                                "properties": {"principalId": created["principalId"]}}
    if not identity:
        fail(f"could not read managed identity {console.value(settings['identity'])}")
    identity_id = identity["id"]
    principal_id = identity["properties"]["principalId"]
    acr_id = resource_id(settings, "Microsoft.ContainerRegistry",
                         "registries", settings["registry"])
    assign_role(acr_id, principal_id, "AcrPull")
    assign_role(vault_id, principal_id, "Key Vault Secrets User")
    if store:
        ensure_store(settings, store, store_present)
    if not arm_auth_enabled:
        console.step(f"enabling ACR authentication-as-arm on {console.value(settings['registry'])}")
        enable_acr_arm_auth(settings["registry"])
    if not url:
        url = site_url(resource_name, default_domain(environment_resource(settings)))
        if not url:
            fail(f"could not read the default domain of Container Apps environment "
                 f"{console.value(settings['environment'])}")
    if google:
        callback = redirect_uri(url, "google")
        if not client_id:
            client_id, client_secret = ask_google_client(callback)
            console.step(f"writing Key Vault secret {console.value(GOOGLE_SECRET)}")
            set_key_vault_secret(settings["vault"], GOOGLE_SECRET, client_secret, name,
                                 f"{GOOGLE_CLIENT_TAG}={client_id}")
        elif current is None:
            add_redirect(client_id, callback, can_ask)

    containers = (((current or {}).get("properties") or {}).get("template") or {}).get(
        "containers") or [{}]
    pinned = containers[0].get("image") or ""

    def image_current() -> bool:
        repository, _, digest = pinned.rpartition("/")[2].partition("@")
        return registry_reader(settings, repository)(
            f"/v2/{repository}/manifests/{digest}") is not None

    def build(stage: Path) -> None:
        nonlocal pinned
        build_image(stage, settings, name, cloud)
        pinned = pushed_image(settings, name)

    def grant_roles(app_principal: str) -> None:
        # Before the app's new revision starts, so it can reach its secret and its storage.
        if secret_uri:
            assign_role(secret_scope(settings, sid), app_principal, SECRET_ROLE)
        if store:
            assign_role(store["container_id"], app_principal, STORE_ROLE,
                        condition=store_condition(name, read_apps, write=has_own_store))

    fingerprint = ensure_image(app, image, "linux/amd64", "ACR Tasks" if cloud else "",
                               held_tags.get(BUILD_TAG), image_current, build)
    secret_uri = ensure_secret(settings, sid, values, payload, current_secret, name)
    google_uri = signin = None
    if google:
        google_uri = vault_secret_url(settings, GOOGLE_SECRET)
        gate_body = json.dumps(google_auth_body(client_id))
    else:
        if whole_tenant:
            groups = None
        elif wanted_domains:
            groups = [ensure_domain_group(domain, existing_domains[domain])
                      for domain in wanted_domains] + groups
        registered = ensure_registration(resource_name, url, registered)
        client_id = str(registered["appId"])
        signin = ensure_signin_secret(settings, resource_name, signin_sid, name, registered["id"],
                                      held, keep)
        gate_body = json.dumps(auth_body(settings, client_id, groups, bool(signin)))
    console.step(f"deploying Container App {console.value(resource_name)}")
    read_urls = {other: store_url(store, other) for other in read_apps} if read_apps else None
    body = app_body(settings, app, pinned, identity_id, secret_uri,
                    store_url(store, name) if has_own_store else None, fingerprint, url,
                    vault_secret_url(settings, signin_sid) if signin else None,
                    signin["endDateTime"][:10] if signin else "", google_uri, read_urls)
    ingress = body["properties"]["configuration"]["ingress"]
    public = is_public(current)
    if principal:
        grant_roles(principal)
    # An app gets its public address only after the sign-in is in front of it, also when an
    # earlier deploy stopped between the two.
    ingress["external"] = public
    resource = put_app(settings, resource_name, name, body, current is not None)
    if not principal:
        principal = (resource.get("identity") or {}).get("principalId")
        if not principal:
            fail(f"could not read the identity of Container App {console.value(resource_name)}")
        grant_roles(principal)
    set_stopped(settings, resource_name, app["pause"], resource)
    console.step(f"putting {console.value(gate)} in front of {console.value(url)}")
    run_quiet("rest", "--method", "put",
              "--url", app_url(settings, resource_name, "/authConfigs/current"),
              "--body", gate_body)
    if not public:
        ingress["external"] = True
        resource = put_app(settings, resource_name, name, body, True)
        set_stopped(settings, resource_name, app["pause"], resource)
    if not google and not ensure_consent(client_id):
        console.warn("Microsoft Entra did not let pdt grant the sign-in's permissions for every "
                     "account of your tenant. Each person sees a permissions question at the "
                     "first sign-in, and a tenant that restricts user consent blocks the person. "
                     "An account with the role Cloud Application Administrator, Application "
                     "Administrator, or Global Administrator can grant them: sign in with it and "
                     f"run {console.value(f'pdt deploy {name} --force')}.")
    if current and signin is not None and signin["keyId"] != (held or {}).get("keyId"):
        restart(settings, resource_name, resource)
    if not app["pause"]:
        wait_for_gate(url, name)
    if signin:
        remove_old_signin_secrets(registered, signin, previous)
    if secret_uri and current_secret != payload:
        previous_secret = state["secret"][1] if state["secret"] else None
        disable_secret_version((previous_secret or {}).get("id"))
    for scope, stale_principal, role in stale:
        revoke_role(scope, stale_principal, role)
    for lock in locks:
        lock.remove()
    signin_tags = {SIGNIN_END_TAG: NO_SIGNIN_SECRET}
    if signin:
        signin_tags = {SIGNIN_END_TAG: signin["endDateTime"][:10],
                       SIGNIN_RENEW_TAG: renew_day(signin)}
    if not write_tags(settings, resource_name, job_tags(name, fingerprint) | target | signin_tags):
        console.warn(f"Writing tag {console.value(DEPLOY_TAG)} on Container App "
                     f"{console.value(resource_name)} failed, so the next deploy deploys every "
                     "resource again.")
    console.done(f"Deployed {console.value(name)}: {console.value(url)}")
    if app["pause"]:
        console.note(f"{console.value(name)} is paused; {console.value(f'pdt unpause {name}')} "
                     "starts it")
    return 0


def deployed_runs(settings: dict, name: str, app_name: str = "") -> list[runs_cli.Run]:
    """The deployed app as one run: started at its last deploy, running while it serves. []
    when nothing is deployed. A client secret of the sign-in that ended makes the run failed;
    with `app_name`, one that ends soon or ended is a warning too."""
    current = app_resource(settings, name)
    if current is None:
        return []
    props = current.get("properties") or {}
    revision_name = props.get("latestRevisionName")
    revision = arm_get(settings["token"], app_url(settings, name, f"/revisions/{revision_name}"),
                       ("containerapp", "revision", "show", "--name", name)
                       ) if revision_name else None
    latest = (revision or {}).get("properties") or {}
    when = latest.get("createdTime") or (current.get("systemData") or {}).get("createdAt")
    started = (datetime.datetime.fromisoformat(when) if when
               else datetime.datetime.now(datetime.UTC))
    status = "running"
    if (props.get("provisioningState") == "Failed" or latest.get("healthState") == "Unhealthy"
            or latest.get("runningState") in ("Failed", "Degraded")):
        status = "failed"
    tags = current.get("tags") or {}
    ends = tags.get(SIGNIN_END_TAG) or NO_SIGNIN_SECRET
    if ends != NO_SIGNIN_SECRET and day_reached(ends):
        status = "failed"
        if app_name:
            console.warn(f"The client secret of the sign-in of {console.value(app_name)} ended on "
                         f"{console.value(ends)}, so no person can sign in; run "
                         f"{console.value(f'pdt deploy {app_name}')} to replace it.")
    elif ends != NO_SIGNIN_SECRET and app_name and day_reached(tags.get(SIGNIN_RENEW_TAG) or ends):
        console.warn(f"The client secret of the sign-in of {console.value(app_name)} ends on "
                     f"{console.value(ends)}; run {console.value(f'pdt deploy {app_name}')} "
                     "before that day to replace it.")
    if props.get("runningStatus") == "Stopped":
        status = "stopped"
    return [runs_cli.Run(name, started, None, status)]


def read_lines(settings: dict, name: str,
               since: datetime.datetime | None = None) -> list[runs_cli.Line]:
    """The app's output and the platform's system log about it, oldest first."""
    after = "" if since is None else (
        f"| where written >= datetime({since.astimezone(datetime.UTC):%Y-%m-%dT%H:%M:%S.%fZ}) ")
    rows = log_query(settings, (
        "union isfuzzy=true "
        f"(ContainerAppConsoleLogs_CL | where ContainerAppName_s == '{name}' and ContainerName_s == '{APP_CONTAINER}' | extend written = "
        "coalesce(column_ifexists('time_t', datetime(null)), TimeGenerated), line = Log_s), "
        f"(ContainerAppSystemLogs_CL | where ContainerAppName_s == '{name}' | extend written = "
        "TimeGenerated, line = strcat('[system] ', Log_s)) "
        f"{after}| project written, line | order by written asc"))
    return [runs_cli.parse_line(line, datetime.datetime.fromisoformat(written))
            for written, line in rows]


def app_page(settings: dict, name: str, tab: str = "") -> str:
    return portal_url(settings, "resource" + resource_id(settings, "Microsoft.App",
                                                           "containerApps", name) + tab)


def runs(app: dict, settings: dict, rest: list[str]) -> int:
    name = job_name(settings, app["name"])
    return runs_cli.runs(lambda: deployed_runs(settings, name, app["name"]), app["name"], rest,
                         page=app_page(settings, name),
                         note="The deployed app; it started at its last deploy.")


def logs(app: dict, settings: dict, rest: list[str]) -> int:
    name = job_name(settings, app["name"])
    return runs_cli.logs(lambda: deployed_runs(settings, name),
                         lambda run, since: read_lines(settings, name, since or run.started),
                         app["name"], rest, store="Azure Log Analytics", delay=runs_cli.LOG_DELAY,
                         hold=datetime.timedelta(seconds=150),
                         place=runs_cli.LogPlace(
                             "Log Analytics workspace",
                             f"{settings['workspace']}, by app name", "App",
                             lambda runs: [run.id for run in runs],
                             lambda: app_page(settings, name, "/logs"),
                             lambda revision: app_page(settings, name, "/logs")))


def deployed(app: dict, settings: dict) -> int:
    console.data(json.dumps(app_resource(settings, job_name(settings, app["name"])) is not None))
    return 0


def pause(app: dict, settings: dict, paused: bool) -> int:
    name = job_name(settings, app["name"])
    current = app_resource(settings, name)
    if current is None:
        fail(f"Container App {console.value(name)} does not exist; run "
             f"{console.value(f'pdt deploy {app['name']}')} first")
    set_stopped(settings, name, paused, current)
    console.done(f"{'Paused' if paused else 'Unpaused'} {console.value(app['name'])}: Container "
                 f"App {console.value(name)} is {'stopped' if paused else 'started'}.")
    return 0


def start(app: dict, settings: dict) -> int:
    """`pdt run APP --deployed` opens the deployed app in the browser."""
    name = job_name(settings, app["name"])
    current = app_resource(settings, name)
    if current is None:
        fail(f"Container App {console.value(name)} does not exist; run "
             f"{console.value(f'pdt deploy {app['name']}')} first")
    props = current.get("properties") or {}
    if props.get("runningStatus") == "Stopped":
        fail(f"{console.value(app['name'])} is paused; run "
             f"{console.value(f'pdt unpause {app['name']}')} first")
    fqdn = ((props.get("configuration") or {}).get("ingress") or {}).get("fqdn")
    if not is_public(current) or not fqdn:
        fail(f"Container App {console.value(name)} has no public address yet; run "
             f"{console.value(f'pdt deploy {app['name']}')} again")
    url = f"https://{fqdn}/"
    console.done(f"Opening {console.value(url)}")
    webbrowser.open(url)
    return 0


def secrets(app: dict, settings: dict, action: str, assume_yes: bool,
            name: str | None = None) -> int:
    app_name = app["name"]
    sid = secret_name(app_name)
    resource_name = job_name(settings, app_name)
    vault_token = access_token(VAULT_RESOURCE)
    with console.waiting("reading: resources"):
        current_app = app_resource(settings, resource_name)
        secret_result = secret_reads(settings, vault_token, app_name, True)
    previous_secret_id = (secret_result[1] or {}).get("id") if secret_result else None
    _vault_exists, current = secret_state(settings, sid, app_name, secret_result)

    def write(values: dict[str, str]) -> None:
        payload = json.dumps(values, sort_keys=True)
        secret_uri = ensure_secret(settings, sid, values, payload, current, app_name)
        if current_app is not None:
            props = current_app.get("properties") or {}
            listed = (props.get("configuration") or {}).get("secrets") or []
            mounted = any(secret.get("name") == ENV_SECRET for secret in listed)
            principal = (current_app.get("identity") or {}).get("principalId")
            if bool(values) != mounted:
                containers = json.loads(json.dumps((props.get("template") or {}).get(
                    "containers") or []))
                for container in containers:
                    env = [var for var in container.get("env") or [] if var.get("name") not in (
                        "PDT_ENV_JSON", "PDT_ENV_SECRET_RESOURCE")]
                    if values and container.get("name") == APP_CONTAINER:
                        env += [{"name": "PDT_ENV_JSON", "secretRef": ENV_SECRET},
                                {"name": "PDT_ENV_SECRET_RESOURCE", "value": secret_uri}]
                    container["env"] = env
                listed = [secret for secret in listed if secret.get("name") != ENV_SECRET]
                if values:
                    identity_id = next(iter((current_app.get("identity") or {}).get(
                        "userAssignedIdentities") or {}))
                    listed.append({"name": ENV_SECRET, "keyVaultUrl": secret_uri,
                                   "identity": identity_id})
                    if principal:
                        assign_role(secret_scope(settings, sid), principal, SECRET_ROLE)
                put_app(settings, resource_name, app_name, {"properties": {
                    "configuration": {"secrets": listed},
                    "template": {"containers": containers}}}, True, method="patch")
                if not values and principal:
                    revoke_role(secret_scope(settings, sid), principal, SECRET_ROLE)
            elif values:
                # A running server holds the values it started with.
                restart(settings, resource_name, current_app)
        if current != payload:
            disable_secret_version(previous_secret_id)

    return run_secrets(action, app, current, write, assume_yes, name)


def destroy(app: dict, assume_yes: bool) -> int:
    console.status("Checking your Azure sign-in...")
    settings = preflight(app, azure_settings(app))
    name = app["name"]
    resource_name = job_name(settings, name)
    sid = secret_name(name)
    signin_sid = signin_secret_name(name)
    rg = settings["resource_group"]
    token = settings["token"]
    group_id_path = f"/subscriptions/{settings['subscription']}/resourceGroups/{rg}"
    locks = shared_locks(settings, lock_owner(name))
    has_own_store = bool(app["storage"])
    store = store_settings(settings) if (has_own_store or config.storage_read(app)) else None
    console.status("Checking current state in Azure subscription "
                   f"{console.value(settings['subscription'])} "
                   f"({console.value(settings['region'])})...")
    release_read = vault_read = None
    image_exists = False
    # The Azure CLI runs in this process, so each `az` call stays on this thread.
    vault_token = access_token(VAULT_RESOURCE)
    with console.waiting("reading: resources"), ThreadPoolExecutor(READ_THREADS) as pool:
        app_read = pool.submit(app_resource, settings, resource_name)
        group_read = pool.submit(arm_get, token, arm_url(group_id_path),
                                 ("group", "show", "--name", rg))
        resources_read = pool.submit(arm_list, token, arm_url(f"{group_id_path}/resources"),
                                     ("resource", "list", "--resource-group", rg))
        registry_read = pool.submit(registry_resource, settings)
        held_read = pool.submit(lambda: [lock for lock in locks if lock.exists(token)])
        store_read = pool.submit(store_reads, token, store) if store else None
        secret_owned_read = pool.submit(secret_owned, settings, vault_token, sid, name)
        signin_owned_read = pool.submit(secret_owned, settings, vault_token, signin_sid, name)
        group_exists = group_read.result() is not None
        refuse_profile_change(resources_read.result(), name, "web")
        others = other_pdt_apps(resources_read.result() or [], name)
        deletable = not group_exists or group_can_be_deleted(
            group_read.result(), resources_read.result(), others)
        if deletable:
            release_read = pool.submit(environment_release, settings)
            if not group_exists:
                vault_read = pool.submit(deleted_vault, settings)
        else:
            image_exists = has_image(settings, name, registry_read.result())
        google = web_app.auth_provider(app) == "google"
        registered = None if google else registration(resource_name)
        registrations = None if google else pdt_applications()
        held_client = google_secret(settings) if google else None
        drop_client = (held_client is not None and managed_by_pdt(held_client) and not deletable
                       and not google_users(settings, resources_read.result() or [],
                                            resource_name))
        current = app_read.result()
        managed = owned_by(current, name)
        owned_secret = secret_owned_read.result()
        owned_signin = signin_owned_read.result()
        if current and not managed:
            console.note(f"Container App {console.value(resource_name)} is not owned by this "
                         "app; keeping it")
        store_present = store_exists(store, store_read.result()) if store else False
        deployer = cli_credential_store(settings, name) if (store_present and has_own_store) else None
        principal_id = ((current or {}).get("identity") or {}).get("principalId")
        grant = ""
        if store_present and managed and principal_id:
            if has_own_store:
                grant = console.Markup(f"revoke {console.value(resource_name)}'s write access to "
                                       f"{console.value(f'{name}/')} in {store_description(store)}")
                warn_if_locked(deployer, name)
            else:
                grant = console.Markup(f"revoke {console.value(resource_name)}'s read access to "
                                       f"{store_description(store)}")
    if registered is not None and REGISTRATION_TAG not in (registered.get("tags") or []):
        console.note(f"Microsoft Entra application {console.value(resource_name)} is not "
                     "managed by PDT; keeping it")
        registered = None
    own_id = (registered or {}).get("id")
    domain_deletes: list[dict] = []
    if not google:
        if registrations is None:
            console.note(f"pdt could not read the applications of your Microsoft Entra tenant, so "
                         f"it keeps {console.value(DOMAIN_GROUP_PREFIX + '*')} groups")
        elif not [other for other in registrations if other != own_id]:
            domain_deletes = deletable_domain_groups()
    held = held_read.result()
    actions = [console.Markup(f"remove lock {console.value(lock.name)} from {lock.label}")
               for lock in held]
    if grant:
        actions.append(grant)
    if registered:
        actions.append(console.Markup(f"delete Microsoft Entra application "
                                      f"{console.value(resource_name)}"))
    for group in domain_deletes:
        actions.append(console.Markup(f"delete Microsoft Entra group "
                                      f"{console.value(group['displayName'])}"
                                      " (no other pdt app uses it)"))
    orphan_vault = vault_read is not None and managed_by_pdt(
        (vault_read.result() or {}).get("properties"))
    release = None
    if deletable:
        release = release_read.result()
        if group_exists:
            actions += [
                console.Markup(f"delete resource group {console.value(rg)} and everything in "
                               "it: the web app and the shared ACR (with images), managed "
                               "identity, and Key Vault"),
                console.Markup(f"purge the soft-deleted Key Vault "
                               f"{console.value(settings['vault'])}"),
            ]
        if orphan_vault:
            actions.append(console.Markup(f"purge the soft-deleted Key Vault "
                                          f"{console.value(settings['vault'])}"))
        actions += release_actions(settings, release)
        if release.note:
            console.note(release.note)
    else:
        if managed:
            actions.append(console.Markup(f"delete Container App "
                                          f"{console.value(resource_name)}"))
        if image_exists:
            actions.append(console.Markup(f"delete image repository {console.value(name)} from "
                                          f"ACR {console.value(settings['registry'])}"))
        for owned, secret in ((owned_secret, sid), (owned_signin, signin_sid)):
            if owned:
                actions.append(console.Markup(f"delete and purge Key Vault secret "
                                              f"{console.value(secret)}"))
        if drop_client:
            actions.append(console.Markup(f"delete and purge Key Vault secret "
                                          f"{console.value(GOOGLE_SECRET)} (no other app of the "
                                          "project signs in with Google)"))
    if not actions:
        console.done(f"Nothing owned by {console.value(name)} to remove.")
        return 0
    if not confirm(actions, assume_yes):
        console.warn("Aborted; nothing was changed.")
        return DECLINED
    for lock in held:
        lock.remove()
    if grant:
        revoke_role(store["container_id"], principal_id, STORE_ROLE)
    if registered:
        run_quiet("ad", "app", "delete", "--id", registered["id"])
    if domain_deletes:
        # Another app may have registered while the user read the question.
        registrations = pdt_applications()
        if registrations is None or [other for other in registrations if other != own_id]:
            for group in domain_deletes:
                console.note(f"kept: Microsoft Entra group {console.value(group['displayName'])} "
                             "(another pdt app uses it now)")
        else:
            for group in domain_deletes:
                run_quiet("rest", "--method", "delete", "--url", f"{GRAPH}/groups/{group['id']}")
    if orphan_vault:
        purge_vault(settings)
    if deletable and (not group_exists or destroy_group(settings, name)):
        release_environment(settings, release)
    else:
        if deletable:
            # Another app joined the group meanwhile, so this one leaves the way it would have
            # with a sibling. The token preflight read can expire while the user reads the
            # question.
            settings["token"] = access_token()
            image_exists = has_image(settings, name, registry_resource(settings))
        if owned_secret and managed and principal_id:
            revoke_role(secret_scope(settings, sid), principal_id, SECRET_ROLE)
        if managed:
            run_quiet("containerapp", "delete", "--name", resource_name, "--resource-group", rg,
                      "--yes", slow=f"deleting: Container App {console.value(resource_name)}")
        if image_exists:
            run_quiet("acr", "repository", "delete", "--name", settings["registry"],
                      "--repository", name, "--yes",
                      slow=f"deleting: ACR repository {console.value(name)}")
        if owned_secret:
            purge_secret(settings, sid)
        if owned_signin:
            purge_secret(settings, signin_sid)
        if drop_client:
            purge_secret(settings, GOOGLE_SECRET)
        if deletable:
            list_remaining(rg)
        else:
            report_shared_kept(rg, others)
    if deployer:
        console.say(kept_line(store, deployer, name))
    if google:
        host = ((((current or {}).get("properties") or {}).get("configuration") or {}).get(
            "ingress") or {}).get("fqdn")
        callback = redirect_uri(f"https://{host}/", "google") if host else "this app's URI"
        client = google_client(held_client)
        console.note(f"Google has no API to change a sign-in client, so do this by hand: open "
                     f"{console.value(GOOGLE_CLIENTS)}, click "
                     + (f"client {console.value(client)}" if client else "the client")
                     + f", and remove {console.value(callback)} from its Authorized redirect "
                     "URIs. Delete the client there when no other app signs in with it.")
    return 0


def command(app: dict, name: str, rest: list[str], assume_yes: bool, plan_only: bool) -> int:
    """One provider command for a web app; `deploy_azure.run_command` calls it."""
    if name == "deploy":
        return deploy(app, assume_yes, plan_only)
    if name == "destroy":
        return destroy(app, assume_yes)
    settings = preflight(app, azure_settings(app))
    if name == "secrets":
        return secrets(app, settings, rest[0], assume_yes, *rest[1:])
    if name == "runs":
        return runs(app, settings, rest)
    if name == "logs":
        return logs(app, settings, rest)
    if name in ("pause", "unpause"):
        return pause(app, settings, name == "pause")
    if name == "deployed":
        return deployed(app, settings)
    return start(app, settings)
