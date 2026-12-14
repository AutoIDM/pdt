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
300 seconds after its last request and starts on the next one.

Built-in authentication in front of the app sends every request with no
sign-in to the Microsoft sign-in page. Deploy registers an application
pdt-<app>-<hash> in the signed-in Microsoft Entra tenant for it, limited to
accounts of that tenant. Deploy creates a client secret pdt-signin on that
application, valid one year, and gives its value to the Container App as the
secret microsoft-provider-authentication-secret and to no other place. With it
the gate exchanges a code for the visitor's tokens and reads the visitor's
groups from Microsoft Graph. A full deploy makes a new client secret from the
date in the tag pdt-signin-secret-renews on the Container App (60 days before
the end, or a third of a shorter lifetime), and that tag keeps the deploy from
the skip of an unchanged app. `pdt deploy --force` always makes a new one. The
container gets the end date in PDT_SIGNIN_ENDS, so lifecycle.run_job reports
a client secret that ends soon, and `runs` shows the app as failed after the
date in the tag pdt-signin-secret-ends. Deploy also
grants the sign-in's permissions for every account of the tenant, so no
visitor gets a permissions question. A tenant whose policy allows no new client
secret keeps the one the app holds until it ends, and then has
none: there the sign-in returns an ID token straight to the gate,
which then shows an error page (HTTP 500) to a person in no permitted group
and to a person in more than six groups. The gate admits a member of one of a
list of groups and answers 403 to every other account. `web.auth.allowed_groups` adds
each group it names to that list. `web.auth.allowed_domains` must name domains
of the tenant, and adds the group pdt-members: every member account of the
tenant and no guest, by a membership rule, which needs a Microsoft Entra ID P1
license. Deploy uses only a group with that rule, and stops when another group has
the name, because each account of a tenant can make such a group. A tenant with no
such license gets no group check for `allowed_domains`:
every account of the tenant enters, guests too, and the deploy warns with their
number. A deploy that may not read the licenses stops. One such group serves every pdt app of the tenant, and destroy deletes
it with the last application pdt registered. The gate gives the app the
visitor's claims in X-MS-CLIENT-PRINCIPAL.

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

from pdt import console, lifecycle, regions, runs_cli, web_app
from pdt.deploy import DECLINED, confirm, show_plan
from pdt.deploy_azure import (
    COMMON_PROVIDERS, JOBS_API_VERSION, MANAGEMENT_API, SECRET_ROLE, STORAGE_RESOURCE, STORE_ROLE,
    VAULT_RESOURCE, access_token, arm_get, arm_list, arm_url, assign_role, az, az_json, az_tsv,
    azure_settings, check_shared_names, cli_credential_store, cost_estimate, deleted_vault,
    destroy_group, disable_secret_version, ensure_group_and_vault, ensure_secret, ensure_store,
    exchange_rate, group_can_be_deleted, held_token_store, list_remaining, managed_by_pdt, note_if_unreadable,
    other_pdt_apps, owned_by, portal_url, preflight, purge_secret, purge_vault, report_shared_kept,
    refuse_profile_change, require_managed, resource_id, retail_price, revoke_role, run_quiet, secret_actions,
    secret_name, secret_owned, secret_reads, secret_scope, secret_state, store_condition,
    store_description, store_exists, store_plan, store_reads, store_settings, store_url,
)
from pdt.deploy_azure_container_apps import (
    PROVIDERS, READ_THREADS, acr_arm_auth_enabled, build_image, check_environment,
    enable_acr_arm_auth, ensure_environment, environment_actions, environment_release,
    environment_resource, has_image, job_name, job_tags, kept_line, lock_owner, log_query,
    place_values, pushed_image, read_state, registry_reader, registry_resource, release_actions,
    release_environment, shared_locks, without_target,
)
from pdt.deploy_common import (
    BUILD_TAG, DEPLOY_TAG, FORCE_ENV, CostEstimate, build_in_cloud, convert_from_usd, ensure_image, fail, gather_secrets,
    image_action, report_cloud_name, run_secrets, skip_unchanged, store_cost_label, target_labels,
    warn_if_locked)

APP_CONTAINER = "app"
ENV_SECRET = "pdt-env"
# The app has this long to answer web.health_path after a start: 18 tries, 5 s apart.
PROBE_PERIOD, PROBE_FAILURES = 5, 18
UPDATE_POLLS, UPDATE_POLL_SECONDS = 150, 2
READY_POLLS, READY_POLL_SECONDS = 60, 3
GRAPH = "https://graph.microsoft.com/v1.0"
# Marks the Microsoft Entra application that pdt registered, so destroy deletes no other one.
REGISTRATION_TAG = "managed-by-pdt"
GUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
REGISTER_HINT = ("Your Azure account must be allowed to register applications in Microsoft "
                 "Entra: the role Application Developer allows it.")
# A group with a membership rule is the only way the gate can tell a member from a guest: it
# checks group IDs and user IDs and no other claim
# (https://learn.microsoft.com/en-us/azure/container-apps/authentication).
MEMBERS_GROUP = "pdt-members"
MEMBERS_RULE = '(user.userType -eq "Member")'
MEMBERS_HINT = ("The sign-in can keep guest accounts out of allowed_domains only with a group "
                "that holds every member account, and that group needs a Microsoft Entra ID P1 "
                "license. To keep guests out with no such license, remove allowed_domains and "
                "list who may enter in allowed_groups.")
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


def redirect_uri(url: str) -> str:
    return url + ".auth/login/aad/callback"


def memory_gib(app: dict) -> int:
    return web_app.resources(app)["cpu"] * web_app.AZURE_MIB_A_CPU // 1024


def app_body(settings: dict, app: dict, image: str, identity_id: str, secret_uri: str | None,
             storage_url: str | None, fingerprint: str, url: str,
             signin_secret: str | None = None, signin_ends: str = "") -> dict:
    """The Container App as the resource manager API takes it. `signin_secret` is the value
    of the sign-in's client secret, and `signin_ends` the date it ends."""
    size = web_app.resources(app)
    port = web_app.port(app)
    env = [{"name": web_app.ENV_PORT, "value": str(port)},
           {"name": web_app.ENV_URL, "value": url}]
    if secret_uri:
        env.append({"name": "PDT_ENV_JSON", "secretRef": ENV_SECRET})
        env.append({"name": "PDT_ENV_SECRET_RESOURCE", "value": secret_uri})
    if storage_url:
        env.append({"name": "PDT_STORAGE_URL", "value": storage_url})
    if signin_ends:
        env.append({"name": lifecycle.SIGNIN_ENDS_ENV, "value": signin_ends})
    secrets = []
    if secret_uri:
        secrets.append({"name": ENV_SECRET, "keyVaultUrl": secret_uri, "identity": identity_id})
    if signin_secret:
        secrets.append({"name": SIGNIN_SECRET, "value": signin_secret})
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


def put_app(settings: dict, name: str, body: dict, exists: bool) -> dict:
    """Create or update the Container App with one PUT. Return it as Azure now holds it."""
    verb = "update" if exists else "create"
    with console.waiting(f"{console.escape(verb[:-1])}ing: Container App {console.value(name)}"):
        run_quiet("rest", "--method", "put", "--url", app_url(settings, name),
                  "--body", json.dumps(body), retry_access=True, retry_internal=True)
        for _ in range(UPDATE_POLLS):
            resource = json.loads(run_quiet("rest", "--method", "get",
                                            "--url", app_url(settings, name)) or "{}")
            state = (resource.get("properties") or {}).get("provisioningState")
            if state in ("Failed", "Canceled"):
                fail(f"Azure could not {console.escape(verb)} Container App {console.value(name)} "
                     f"(provisioning state {console.value(state)}); "
                     f"{console.value(f'pdt logs {body['tags']['pdt-app']}')} shows what the app "
                     "wrote")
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


def gate_status(url: str) -> int:
    """The HTTP status of a request with no sign-in, or 0 when no answer came."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}),
                                    timeout=READY_POLL_SECONDS) as answer:
            return answer.status
    except urllib.error.HTTPError as error:
        return error.code
    except OSError:
        return 0


def wait_for_gate(url: str, name: str) -> None:
    """Wait until the deployed app answers at `url`. A request with no sign-in must get the
    gate's 401: a 5xx answer means no replica passed its startup check yet."""
    with console.waiting(f"waiting: {console.value(url)} to answer"):
        for _ in range(READY_POLLS):
            status = gate_status(url)
            if status == 401:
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


def audience_problems(app: dict, domains: set[str] | None) -> tuple[list[str], list[str]]:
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
    if wanted and others:
        cautions.append("allowed_domains: the Azure sign-in cannot check a domain, so the accounts "
                        f"of the other domains of your tenant can enter too: {', '.join(others)}")
    if wanted and app["auth"].get("allowed_groups"):
        cautions.append("allowed_domains and allowed_groups add to each other: a person who "
                        "matches one of them can enter. A group does not limit the domains")
    return stops, cautions


def guest_count() -> int | None:
    """The number of guest accounts in the tenant, or None when this sign-in may not count."""
    answer = az_tsv("rest", "--method", "get", "--headers", "ConsistencyLevel=eventual",
                    "--url", f"{GRAPH}/users/$count?$filter=userType eq 'Guest'")
    return int(answer) if answer and answer.isdigit() else None


def group_id(group: str) -> str:
    """The object ID of the Microsoft Entra group with this email address, name, or object ID."""
    if GUID.fullmatch(group):
        return group.lower()
    quoted = group.replace("'", "''")
    query = urllib.parse.quote(f"mail eq '{quoted}' or displayName eq '{quoted}'")
    answer = az_json("rest", "--method", "get",
                     "--url", f"{GRAPH}/groups?$filter={query}&$select=id")
    if answer is None:
        fail(f"web.auth.allowed_groups: pdt could not read group {console.value(group)} from "
             "your Microsoft Entra tenant; write the group's object ID in its place")
    found = answer.get("value") or []
    if len(found) != 1:
        fail(f"web.auth.allowed_groups: {console.value(group)} names "
             f"{'no group' if not found else f'{console.value(len(found))} groups'} in your Microsoft Entra "
             "tenant; write the email address, the name, or the object ID of one group")
    return str(found[0]["id"])


def members_group(refuse_other: bool = False) -> dict | None:
    """The group that holds every member account of the tenant and no guest, or None. Only a
    group with pdt's membership rule counts, because each account of a tenant can make a
    group with this name and choose its members. With `refuse_other`, such a group stops
    the command."""
    answer = az_json("rest", "--method", "get", "--url",
                     f"{GRAPH}/groups?$filter=displayName eq '{MEMBERS_GROUP}'"
                     "&$select=id,groupTypes,membershipRule,membershipRuleProcessingState") or {}
    found = answer.get("value") or []
    for group in found:
        if ("DynamicMembership" in (group.get("groupTypes") or [])
                and group.get("membershipRule") == MEMBERS_RULE
                and group.get("membershipRuleProcessingState") == "On"):
            return group
    if found and refuse_other:
        fail(f"web.auth.allowed_domains: a group named {console.value(MEMBERS_GROUP)} exists in "
             "your Microsoft Entra tenant, and pdt did not make it: it does not hold every "
             f"member account by the rule {console.value(MEMBERS_RULE)}. Rename or delete that "
             "group and deploy again, or remove allowed_domains and list who may enter in "
             "allowed_groups")
    return None


def has_premium() -> bool | None:
    """Whether the tenant has a Microsoft Entra ID P1 or P2 license, which a group with a
    membership rule needs. None when this sign-in may not read the licenses."""
    answer = az_json("rest", "--method", "get",
                     "--url", f"{GRAPH}/subscribedSkus?$select=servicePlans")
    if answer is None:
        return None
    return any(str(plan.get("servicePlanName")).startswith("AAD_PREMIUM")
               for sku in answer.get("value") or [] for plan in sku.get("servicePlans") or [])


def ensure_members_group(existing: dict | None) -> str:
    """Create the members group when it is missing. Returns its object ID."""
    if existing:
        return existing["id"]
    console.step(f"creating group {console.value(MEMBERS_GROUP)} in Microsoft Entra")
    created = az_json("rest", "--method", "post", "--url", f"{GRAPH}/groups", "--body", json.dumps({
        "displayName": MEMBERS_GROUP, "mailNickname": MEMBERS_GROUP, "mailEnabled": False,
        "securityEnabled": True, "groupTypes": ["DynamicMembership"],
        "membershipRule": MEMBERS_RULE,
        "membershipRuleProcessingState": "On",
        "description": "Every member account of the tenant, no guest. Managed by PDT."}))
    if not created:
        fail(f"could not create group {console.value(MEMBERS_GROUP)} in Microsoft Entra. "
             + MEMBERS_HINT)
    return created["id"]


def registration(name: str) -> dict | None:
    """The Microsoft Entra application named `name`, or None."""
    found = az_json("ad", "app", "list", "--display-name", name) or []
    return found[0] if found else None


def ensure_registration(name: str, url: str, existing: dict | None) -> dict:
    """Register the application built-in authentication signs visitors in with, or update it.
    Returns the application."""
    if existing is None:
        console.step(f"registering application {console.value(name)} in Microsoft Entra")
        existing = az_json("ad", "app", "create", "--display-name", name,
                           "--sign-in-audience", "AzureADMyOrg")
        if not existing:
            fail(f"could not register application {console.value(name)} in Microsoft Entra. "
                 + REGISTER_HINT)
    # The token names the visitor's groups only when the application asks for them.
    run_quiet("rest", "--method", "patch", "--url", f"{GRAPH}/applications/{existing['id']}",
              "--headers", "Content-Type=application/json", "--body", json.dumps({
                  "tags": [REGISTRATION_TAG],
                  "groupMembershipClaims": "SecurityGroup",
                  "web": {"redirectUris": [redirect_uri(url)],
                          "implicitGrantSettings": {"enableIdTokenIssuance": True}}}),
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
    """Whether today is the date `day` (YYYY-MM-DD) or later. True when `day` is no date."""
    try:
        return datetime.date.fromisoformat(day[:10]) <= datetime.datetime.now(datetime.UTC).date()
    except ValueError:
        return True


def renew_day(credential: dict) -> str:
    """The date from which a deploy replaces this client secret: RENEW_DAYS before its end,
    or a third of its lifetime before its end when a policy of the tenant made it short."""
    start = datetime.date.fromisoformat(str(credential.get("startDateTime") or "")[:10]
                                        or credential["endDateTime"][:10])
    last_day = datetime.date.fromisoformat(credential["endDateTime"][:10])
    early = min(RENEW_DAYS, (last_day - start).days // 3)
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


def ensure_signin_secret(settings: dict, name: str, object_id: str, held: dict | None,
                         keep: bool) -> dict | None:
    """The client secret of the sign-in, with its value in `secretText`. `held` is the one the
    Container App holds. With `keep`, return it; without, or when Azure does not give its
    value, create one. When a policy of the tenant allows no new client secret, return
    `held` until its end, and None after that."""
    value = None
    if held:
        listed = az_json("rest", "--method", "post",
                         "--url", app_url(settings, name, "/listSecrets")) or {}
        for secret in listed.get("value") or []:
            if secret.get("name") == SIGNIN_SECRET:
                value = secret.get("value")
    if keep and value:
        return held | {"secretText": value}
    console.step(f"creating a client secret for the sign-in on application {console.value(name)}")
    answer = add_signin_secret(object_id, SIGNIN_DAYS)
    if answer.returncode != 0:
        permitted = re.search(r"P(\d+)D|(\d+) days", answer.stderr)
        if permitted:
            answer = add_signin_secret(object_id, int(permitted[1] or permitted[2]))
    if answer.returncode != 0:
        if "policy" not in answer.stderr.lower():
            console.say(console.escape(answer.stderr.strip()))
            fail(f"could not create a client secret on application {console.value(name)} in "
                 "Microsoft Entra; fix the problem above and re-run")
        last_day = held["endDateTime"][:10] if held else ""
        if value and not day_reached(last_day):
            console.warn("A policy of your Microsoft Entra tenant allows no new client secret on "
                         f"application {console.value(name)}, so the sign-in keeps the one it "
                         f"has, which ends on {console.value(last_day)}. After that day a person "
                         "in no permitted group gets an error page (HTTP 500), and a person in "
                         "more than six groups cannot enter.")
            return held | {"secretText": value}
        console.warn("A policy of your Microsoft Entra tenant allows no client secret on "
                     f"application {console.value(name)}, so the sign-in works without one. A "
                     "person in no permitted group gets an error page (HTTP 500), and a person "
                     "in more than six groups cannot enter.")
        return None
    return json.loads(answer.stdout)


def remove_other_signin_secrets(registered: dict, signin: dict) -> None:
    """Remove each client secret pdt created on the application before `signin`."""
    for credential in signin_credentials(registered):
        if credential["keyId"] != signin["keyId"]:
            az_json("rest", "--method", "post",
                    "--url", f"{GRAPH}/applications/{registered['id']}/removePassword",
                    "--headers", "Content-Type=application/json",
                    "--body", json.dumps({"keyId": credential["keyId"]}))


def ensure_consent(client_id: str) -> bool:
    """Grant the sign-in's Microsoft Graph permissions for every account of the tenant, so
    no visitor gets a permissions question. False when Microsoft Entra refused."""
    ids = []
    for app_id in (client_id, MICROSOFT_GRAPH_APP):
        principal = az_json("rest", "--method", "get", "--url",
                            f"{GRAPH}/servicePrincipals(appId='{app_id}')?$select=id")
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
    """Monthly cost at the use a new web app gets on every provider (web_app.VISITS_A_WEEKDAY)."""
    size = web_app.resources(app)
    cpu, gib = size["cpu"], memory_gib(app)
    visits = (web_app.VISITS_A_WEEKDAY * web_app.WEEKDAYS_A_MONTH
              + web_app.VISITS_A_WEEKEND_DAY * web_app.WEEKEND_DAYS_A_MONTH)
    seconds = visits * (web_app.SECONDS_A_VISIT + web_app.AZURE_COOL_DOWN)
    requests = visits * web_app.REQUESTS_A_VISIT
    try:
        unit, shown, converted = price_read.result()
        items = [(f"Container App: {seconds / 3600:,.0f} h a month (new app; an instance runs "
                  f"{web_app.AZURE_COOL_DOWN} s more after its last request)",
                  seconds * (cpu * unit["vCPU"] + gib * unit["memory"]))]
        if size["min_instances"] or requests > FREE_REQUESTS:
            extra = web_prices(settings["region"], regions.local_currency())
            if size["min_instances"]:
                items.append((f"{size['min_instances']} idle instance(s) kept running",
                              size["min_instances"] * web_app.MONTH_SECONDS
                              * (cpu * extra["idle vCPU"] + gib * extra["idle memory"])))
            items.append((f"Requests: {requests:,.0f} a month (2 million free)",
                          max(0.0, requests - FREE_REQUESTS) / 1_000_000 * extra["requests"]))
    except Exception as exc:
        fail(f"could not calculate the required monthly cost estimate: "
             f"{console.escape(str(exc))}")
    items += [(web_app.GATES["azure", "microsoft"], 0.0),
              ("Container Registry (Basic, shared)", unit["registry"] * 30.44)]
    if num_secrets:
        items.append(("Key Vault: 1 secret, read at each start", 0.0))
    if usage is not None:
        count, size_bytes = usage
        items.append((store_cost_label(count, size_bytes),
                      size_bytes / 1024 ** 3 * unit["storage"]))
    estimate = cost_estimate(settings["region"], items,
                             "excludes ACR storage, Log Analytics ingestion, and network egress",
                             shown, converted)
    estimate.prices += f", {cpu:g} vCPU / {gib:g} GiB billed per second while a replica runs"
    return estimate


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
    rg = settings["resource_group"]
    gate = web_app.gate(app, "azure")

    console.status("Checking current state in Azure subscription "
                   f"{console.value(settings['subscription'])} "
                   f"({console.value(settings['region'])})...")
    locks = shared_locks(settings, lock_owner(name))
    store = store_settings(settings) if app["storage"] else None
    state = read_state(settings, resource_name, resource_name, None, name, bool(values), locks,
                       store, held_token_store(settings, name, access_token(STORAGE_RESOURCE))
                       if store else None, regions.local_currency())
    with console.waiting("reading: Microsoft Entra"):
        stops, cautions = audience_problems(app, tenant_domains())
        if stops:
            fail("web.auth: " + "; ".join(console.escape(problem) for problem in stops))
        groups = [group_id(group) for group in app["auth"].get("allowed_groups") or []]
        members = None
        whole_tenant = False
        if app["auth"].get("allowed_domains"):
            members = members_group(refuse_other=True)
            premium = members is not None or has_premium()
            if premium is None:
                fail("web.auth.allowed_domains: pdt may not read the licenses of your Microsoft "
                     "Entra tenant, so it cannot tell if the sign-in can keep guest accounts "
                     "out. Sign in with an account that may read them (the role Directory "
                     "Readers allows it), or remove allowed_domains and list who may enter in "
                     "allowed_groups")
            whole_tenant = not premium
        if whole_tenant:
            guests = guest_count()
            if guests != 0:
                cautions.append(
                    f"allowed_domains: {'guest accounts' if guests is None else f'{guests} guest account(s)'}"
                    " of your tenant can enter too. " + MEMBERS_HINT)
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
    store_present = False
    usage = None
    if store:
        store_found, store_used = state["store"]
        store_present = store_exists(store, store_found)
        usage = store_used if store_present else (0, 0)
        note_if_unreadable(usage)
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
        actions += store_plan(store, store_present, name, resource_name)
    actions.append(image_action(
        app, console.Markup(f"build and push image {console.value(image)}"),
        "ACR Tasks" if cloud else ""))
    actions += secret_actions(sid, values, current_secret, payload)
    if values:
        actions.append(console.Markup(f"allow {console.value(resource_name)} to update its own "
                                      f"Key Vault secret {console.value(sid)}"))
    size = web_app.resources(app)
    actions.append(console.Markup(
        ("update" if current else "create")
        + f" Container App {console.value(resource_name)}: {console.value(str(size['cpu']))} vCPU, "
        f"{console.value(f'{memory_gib(app)}GiB')}, {console.value(str(size['min_instances']))} to "
        f"{console.value(str(size['max_instances']))} instances, "
        f"{console.value(str(size['concurrency']))} requests each, "
        f"{console.value(str(web_app.AZURE_TIMEOUT))} s timeout, port "
        f"{console.value(str(web_app.port(app)))}, health check on "
        f"{console.value(web_app.health_path(app))}"
        + (" (paused)" if app["pause"] else "")))
    actions.append(console.Markup(
        ("use existing" if registered else "register")
        + f" application {console.value(resource_name)} in your Microsoft Entra tenant, for the "
        "sign-in of accounts of that tenant"))
    held = held_signin_secret(registered, secret_ends)
    keep = (held is not None and not day_reached(renew_day(held))
            and not os.environ.get(FORCE_ENV))
    if not keep:
        actions.append(console.Markup(
            ("replace" if signin_credentials(registered) else "create")
            + f" the client secret of the sign-in on application {console.value(resource_name)}, "
            f"valid {console.value(str(SIGNIN_DAYS))} days, and keep its value in the Container "
            "App alone"))
    actions.append("grant the sign-in's permissions for every account of your Microsoft Entra "
                   "tenant, so no person gets a permissions question")
    actions.append(console.Markup(f"put {console.value(gate)} in front of "
                                  f"{console.value(shown_url)}"))
    if whole_tenant:
        actions.append("let every account of your Microsoft Entra tenant enter")
    elif app["auth"].get("allowed_domains"):
        actions.append(console.Markup(
            ("use existing" if members else "create")
            + f" Microsoft Entra group {console.value(MEMBERS_GROUP)} (every member account of "
            "the tenant, no guest) and let its members enter"))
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

    fingerprint = ensure_image(app, image, "linux/amd64", "ACR Tasks" if cloud else "",
                               held_tags.get(BUILD_TAG), image_current, build)
    secret_uri = ensure_secret(settings, sid, values, payload, current_secret, name)
    if whole_tenant:
        groups = None
    elif app["auth"].get("allowed_domains"):
        groups = [ensure_members_group(members)] + groups
    registered = ensure_registration(resource_name, url, registered)
    client_id = str(registered["appId"])
    signin = ensure_signin_secret(settings, resource_name, registered["id"], held, keep)
    console.step(f"deploying Container App {console.value(resource_name)}")
    body = app_body(settings, app, pinned, identity_id, secret_uri,
                    store_url(store, name) if store else None, fingerprint, url,
                    signin and signin["secretText"],
                    signin["endDateTime"][:10] if signin else "")
    gate_body = json.dumps(auth_body(settings, client_id, groups, bool(signin)))
    ingress = body["properties"]["configuration"]["ingress"]
    if current is None:
        # A new app gets its public address only after the sign-in is in front of it.
        ingress["external"] = False
        put_app(settings, resource_name, body, False)
        run_quiet("rest", "--method", "put",
                  "--url", app_url(settings, resource_name, "/authConfigs/current"),
                  "--body", gate_body)
        ingress["external"] = True
    resource = put_app(settings, resource_name, body, True)
    principal = (resource.get("identity") or {}).get("principalId")
    if not principal:
        fail(f"could not read the identity of Container App {console.value(resource_name)}")
    console.step(f"putting {console.value(gate)} in front of {console.value(url)}")
    run_quiet("rest", "--method", "put",
              "--url", app_url(settings, resource_name, "/authConfigs/current"),
              "--body", gate_body)
    if signin and not ensure_consent(client_id):
        console.warn("Microsoft Entra did not let pdt grant the sign-in's permissions for every "
                     "account of your tenant. Each person sees a permissions question at the "
                     "first sign-in, and a tenant that restricts user consent blocks the person. "
                     "An account with the role Cloud Application Administrator, Application "
                     "Administrator, or Global Administrator can grant them: sign in with it and "
                     f"run {console.value(f'pdt deploy {name} --force')}.")
    renewed = signin is not None and signin["keyId"] != (held or {}).get("keyId")
    properties = resource.get("properties") or {}
    if renewed and current and properties.get("runningStatus") != "Stopped":
        # A running revision holds the client secret it started with.
        run_quiet("containerapp", "revision", "restart", "--name", resource_name,
                  "--resource-group", rg, "--revision", properties.get("latestRevisionName"),
                  slow=f"restarting: Container App {console.value(resource_name)}")
    set_stopped(settings, resource_name, app["pause"], resource)
    if not app["pause"]:
        wait_for_gate(url, name)
    if signin:
        remove_other_signin_secrets(registered, signin)
    if secret_uri:
        if current_secret != payload:
            previous_secret = state["secret"][1] if state["secret"] else None
            disable_secret_version((previous_secret or {}).get("id"))
        assign_role(secret_scope(settings, sid), principal, SECRET_ROLE)
    if store:
        assign_role(store["container_id"], principal, STORE_ROLE, condition=store_condition(name))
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


def deployed_runs(settings: dict, name: str) -> list[runs_cli.Run]:
    """The deployed app as one run: started at its last deploy, running while it serves. []
    when nothing is deployed."""
    current = app_resource(settings, name)
    if current is None:
        return []
    props = current.get("properties") or {}
    revision = arm_get(settings["token"],
                       app_url(settings, name, f"/revisions/{props.get('latestRevisionName')}"),
                       ("containerapp", "revision", "show", "--name", name)) or {}
    latest = revision.get("properties") or {}
    when = latest.get("createdTime") or (current.get("systemData") or {}).get("createdAt")
    status = "running"
    if (props.get("provisioningState") == "Failed" or latest.get("healthState") == "Unhealthy"
            or latest.get("runningState") in ("Failed", "Degraded")):
        status = "failed"
    ends = (current.get("tags") or {}).get(SIGNIN_END_TAG) or NO_SIGNIN_SECRET
    if ends != NO_SIGNIN_SECRET and day_reached(ends):
        status = "failed"
    if props.get("runningStatus") == "Stopped":
        status = "stopped"
    return [runs_cli.Run(name, datetime.datetime.fromisoformat(when), None, status)]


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
    return runs_cli.runs(lambda: deployed_runs(settings, name), app["name"], rest,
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
    url = site_url(name, default_domain(environment_resource(settings)))
    if not url:
        fail(f"Container Apps environment {console.value(settings['environment'])} does not "
             f"exist; run {console.value(f'pdt deploy {app['name']}')} first")
    console.done(f"Opening {console.value(url)}")
    webbrowser.open(url)
    return 0


def secrets(app: dict, settings: dict, action: str, assume_yes: bool,
            name: str | None = None) -> int:
    app_name = app["name"]
    sid = secret_name(app_name)
    resource_name = job_name(settings, app_name)
    with console.waiting("reading: resources"):
        current_app = app_resource(settings, resource_name)
        secret_result = secret_reads(settings, access_token(VAULT_RESOURCE), app_name, True)
    previous_secret_id = (secret_result[1] or {}).get("id") if secret_result else None
    _vault_exists, current = secret_state(settings, sid, app_name, secret_result)

    def write(values: dict[str, str]) -> None:
        payload = json.dumps(values, sort_keys=True)
        ensure_secret(settings, sid, values, payload, current, app_name)
        if current != payload:
            disable_secret_version(previous_secret_id)
        # A running server holds the values it started with.
        revision = ((current_app or {}).get("properties") or {}).get("latestRevisionName")
        if revision:
            run_quiet("containerapp", "revision", "restart", "--name", resource_name,
                      "--resource-group", settings["resource_group"], "--revision", revision,
                      slow=f"restarting: Container App {console.value(resource_name)}")

    return run_secrets(action, app, current, write, assume_yes, name)


def destroy(app: dict, assume_yes: bool) -> int:
    console.status("Checking your Azure sign-in...")
    settings = preflight(app, azure_settings(app))
    name = app["name"]
    resource_name = job_name(settings, name)
    sid = secret_name(name)
    rg = settings["resource_group"]
    token = settings["token"]
    group_id_path = f"/subscriptions/{settings['subscription']}/resourceGroups/{rg}"
    locks = shared_locks(settings, lock_owner(name))
    store = store_settings(settings) if app["storage"] else None
    console.status("Checking current state in Azure subscription "
                   f"{console.value(settings['subscription'])} "
                   f"({console.value(settings['region'])})...")
    release_read = vault_read = None
    image_exists = False
    with console.waiting("reading: resources"), ThreadPoolExecutor(READ_THREADS) as pool:
        app_read = pool.submit(app_resource, settings, resource_name)
        group_read = pool.submit(arm_get, token, arm_url(group_id_path),
                                 ("group", "show", "--name", rg))
        resources_read = pool.submit(arm_list, token, arm_url(f"{group_id_path}/resources"),
                                     ("resource", "list", "--resource-group", rg))
        registry_read = pool.submit(registry_resource, settings)
        held_read = pool.submit(lambda: [lock for lock in locks if lock.exists(token)])
        store_read = pool.submit(store_reads, token, store) if store else None
        secret_owned_read = pool.submit(
            lambda: secret_owned(settings, access_token(VAULT_RESOURCE), sid, name))
        group_exists = group_read.result() is not None
        others = other_pdt_apps(resources_read.result() or [], name)
        deletable = not group_exists or group_can_be_deleted(
            group_read.result(), resources_read.result(), others)
        if deletable:
            release_read = pool.submit(environment_release, settings)
            if not group_exists:
                vault_read = pool.submit(deleted_vault, settings)
        else:
            # The Azure CLI runs in this process, so its reads here stay on this thread.
            image_exists = has_image(settings, name, registry_read.result())
        registered = registration(resource_name)
        current = app_read.result()
        managed = owned_by(current, name)
        owned_secret = secret_owned_read.result()
        if current and not managed:
            console.note(f"Container App {console.value(resource_name)} is not owned by this "
                         "app; keeping it")
        store_present = store_exists(store, store_read.result()) if store else False
        deployer = cli_credential_store(settings, name) if store_present else None
        principal_id = ((current or {}).get("identity") or {}).get("principalId")
        grant = ""
        if deployer and managed and principal_id:
            grant = console.Markup(f"revoke {console.value(resource_name)}'s write access to "
                                   f"{console.value(f'{name}/')} in {store_description(store)}")
            warn_if_locked(deployer, name)
    if registered is not None and REGISTRATION_TAG not in (registered.get("tags") or []):
        console.note(f"Microsoft Entra application {console.value(resource_name)} is not "
                     "managed by PDT; keeping it")
        registered = None
    held = held_read.result()
    actions = [console.Markup(f"remove lock {console.value(lock.name)} from {lock.label}")
               for lock in held]
    if grant:
        actions.append(grant)
    members = None
    if registered:
        actions.append(console.Markup(f"delete Microsoft Entra application "
                                      f"{console.value(resource_name)}"))
        others = az_json("ad", "app", "list", "--filter",
                         f"tags/any(tag: tag eq '{REGISTRATION_TAG}')", "--query", "[].id")
        if others == [registered["id"]]:
            members = members_group()
    if members:
        actions.append(console.Markup(f"delete Microsoft Entra group {console.value(MEMBERS_GROUP)}"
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
        if owned_secret:
            actions.append(console.Markup(f"delete and purge Key Vault secret "
                                          f"{console.value(sid)}"))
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
    if members:
        run_quiet("rest", "--method", "delete", "--url", f"{GRAPH}/groups/{members['id']}")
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
        if deletable:
            list_remaining(rg)
        else:
            report_shared_kept(rg, others)
    if deployer:
        console.say(kept_line(store, deployer, name))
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
