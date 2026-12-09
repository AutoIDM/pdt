"""The web profile on Google Cloud: a Cloud Run service behind Identity-Aware Proxy.

Entered through deploy_google_cloud.py, which owns the uv script header, the
gcloud copy, the sign-in, the project, the image build, the shared service
account, the bucket, and the secret code. This module keeps what only a web
app needs.

Resources per app, in the configured project and region:
  Cloud Run service      pdt-<app>      (labels managed-by=pdt, pdt-build=<fingerprint>,
                                         pdt-deploy and pdt-secret=<target hashes>);
                         IAP on, no unauthenticated caller
  Secret Manager secret  pdt-<app>-env  (as for a job, when the app has env values)
  service account        pdt-web-<app>  the service's identity, for this app only: it may
                         read its own secret, write its own storage folder, and read
                         each storage.read folder, and nothing else
  IAP IAM bindings       roles/iap.httpsResourceAccessor on the service for each
                         web.auth.allowed_domains entry (domain:) and allowed_groups
                         entry (group:); they go with the service
web.resources sets the instance size and scale; RESOURCE_DEFAULTS in web_app.py
fills in each key it does not set.
Shared with the project's jobs: the Artifact Registry repo and the bucket
pdt-data-<suffix>. A web app runs as its own account, as each job does, so a flaw
in it cannot reach a job's secret or write a job's files.

With `web.auth.provider: microsoft`, IAP signs visitors in with accounts of one
Microsoft Entra tenant through Workforce Identity Federation. The tenant is the one
that holds web.auth.allowed_domains, or the tenant of the deployer's Microsoft
sign-in when the app lists only groups. Shared by the project's web apps that sign
in through the same tenant, and removed with the last of them (the service label
pdt-workforce-pool names the pool each one uses):
  workforce pool         pdt-<hash of project and tenant>, in the project's organization
                         (a pool ID is unique across Google Cloud); provider `entra`,
                         OIDC code flow with the tenant as issuer
  Entra application      "pdt Google Cloud <project>" in the tenant (entra_signin.py), with a
                         client secret that only the provider holds; a deploy adds a
                         new one 30 days before the old one ends
  OAuth client           pdt-iap in the project, for every Microsoft web app of the
                         project; IAP reads its secret from the client's credential
IAP grants each member account of the tenant (attribute.acct/0) when the app lists
domains, and each listed Entra group (group/<object id>), guests too. Google Cloud
keeps a deleted pool or OAuth client for 30 days, with no way to delete it at once;
a deploy restores one it finds deleted. The deployer needs
roles/iam.workforcePoolAdmin on the organization.

A web app with `storage.read` gets each named app's folder of the bucket mounted
read-only at /pdt/storage/<app>/ (a Cloud Storage volume, through Cloud Storage
FUSE, limited to that folder with `only-dir`). The service account gets Storage
Object Viewer on each such folder. A file the job writes shows up within about a
minute, the FUSE metadata cache's lifetime.

The URL is known before the first deploy:
https://pdt-<app>-<project number>.<region>.run.app. IAP signs each visitor in
with Google through the Google-managed OAuth client, so nothing is made in the
Cloud console by hand, and forwards the email in X-Goog-Authenticated-User-Email.
With Microsoft sign-in it names the visitor only in its JWT, where
`pdt.utils.auth.current_user` reads it.

`pause` stops the service (manual scaling to 0 instances), and `unpause` sets
automatic scaling again. A deploy keeps a paused app stopped.
`runs` shows the deployed service as one row, so `pdt health` reads it; `logs`
reads what the deployed service wrote since its last deploy: both output streams
and Cloud Run's system log (startup probes, instance starts and stops). IAP on
Cloud Run writes no audit entry per sign-in check, even with the Data Access
audit log on, and a refused request never reaches the service, so no log pdt can
read shows who was turned away.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
import os
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from pdt import console, deploy_google_cloud as gc, entra_signin as entra, regions, runs_cli
from pdt.deploy import DECLINED, confirm, show_plan
from pdt.deploy_common import (
    BUILD_TAG, DEPLOY_TAG, STORE_TAGS, CostEstimate, build_in_cloud, cached_price, ensure_image,
    fail, fetch_json, gather_secrets, image_action, secret_contents, skip_unchanged,
    store_kept_line, store_plan_lines, target_labels, warn_if_locked)
from pdt import web_app
from pdt.web_app import (
    MONTH_SECONDS, REQUESTS_A_VISIT, SECONDS_A_VISIT, VISITS_A_WEEKDAY, VISITS_A_WEEKEND_DAY,
    WEEKDAYS_A_MONTH, WEEKEND_DAYS_A_MONTH)

IAP_API = "iap.googleapis.com"
# `gcloud run deploy --iap` reads the project through Resource Manager, and asks to turn the API
# on when it is off; a deploy turns it on first so gcloud asks nothing.
RESOURCE_MANAGER_API = "cloudresourcemanager.googleapis.com"
APIS = (*(api for api in gc.APIS if api != "cloudscheduler.googleapis.com"),
        "monitoring.googleapis.com")
DESTROY_APIS = tuple(api for api in gc.DESTROY_APIS if api != "cloudscheduler.googleapis.com")
IAP_ROLE = "roles/iap.httpsResourceAccessor"
# Service annotations that mark a stopped service: manual scaling with 0 instances.
SCALING_MODE = "run.googleapis.com/scalingMode"
MANUAL_COUNT = "run.googleapis.com/manualInstanceCount"
APP_CONTAINER = "app"
# The startup probe asks web.health_path every 5 s for up to 90 s.
PROBE = "periodSeconds=5,timeoutSeconds=5,failureThreshold=18"
# A service account ID has 6 to 30 characters.
SA_ID_MAX = 30
SA_DISPLAY_NAME = gc.WEB_DISPLAY_NAME
# `gcloud ... --set-env-vars` splits on commas unless the value starts with ^<delimiter>^.
ENV_DELIMITER = "|"
SERVICE_USAGE = "https://serviceusage.googleapis.com/v1beta1"
DIRECTORY = "https://admin.googleapis.com/admin/directory/v1"
RESOURCE_MANAGER = "https://cloudresourcemanager.googleapis.com/v1"
IAP = "https://iap.googleapis.com/v1"
REVISION_FILTER = 'resource.type="cloud_run_revision"'
# The service's own output and Cloud Run's system log about it.
# Cloud Run writes its system log under two names: varlog/system and //var/log/system.
SERVICE_LOGS = ('(log_id("run.googleapis.com/stdout") OR log_id("run.googleapis.com/stderr") '
                'OR log_id("run.googleapis.com/varlog/system") '
                'OR log_id("run.googleapis.com//var/log/system"))')
IAM = "https://iam.googleapis.com/v1"
WORKFORCE_PROVIDER = "entra"
OAUTH_CLIENT = "pdt-iap"
POOL_LABEL = "pdt-workforce-pool"
# Workforce pools and OAuth clients have no labels; their description marks the ones pdt made.
OWNED = "Managed by PDT"
PDT_POOLS = "principalSet://iam.googleapis.com/locations/global/workforcePools/pdt-"
WORKFORCE_POOL_ROLE = "roles/iam.workforcePoolAdmin"
OAUTH_CLIENT_ROLE = "roles/iam.oauthClientAdmin"
# Entra sends the visitor back to the provider's callback, which serves each browser sign-in
# through the pool (https://docs.cloud.google.com/iam/docs/workforce-sign-in-microsoft-entra-id).
SIGNIN_CALLBACK = ("https://auth.cloud.google/signin-callback/locations/global/workforcePools/"
                   "{pool}/providers/" + WORKFORCE_PROVIDER)
IAP_REDIRECT = "https://iap.googleapis.com/v1/oauth/clientIds/{client}:handleRedirect"
# `acct` is 0 for a member of the tenant and 1 for a guest. IAP passes google.email to the app
# as the `email` claim of its JWT, and no other claim of the IdP
# (https://docs.cloud.google.com/iap/docs/use-workforce-identity-federation).
ATTRIBUTE_MAPPING = {"google.subject": "assertion.oid", "google.groups": "assertion.groups",
                     "google.email": "assertion.preferred_username",
                     "attribute.acct": "string(assertion.acct)"}
MEMBER_ACCT = "0"
OPERATION_POLLS, OPERATION_POLL_SECONDS = 60, 2


def service_name(app_name: str) -> str:
    return f"pdt-{app_name}"


def repo_name() -> str:
    return os.environ.get("PDT_ARTIFACT_REGISTRY_REPO", "").strip() or "pdt"


def service_account_id(app_name: str) -> str:
    """pdt-web-<app>; a name past the 30-character limit keeps its first 25 characters and
    ends with a hash of the whole name, so two long names do not meet."""
    account = "pdt-web-" + re.sub(r"[^a-z0-9-]", "-", app_name.lower())
    if len(account) <= SA_ID_MAX:
        return account
    return f"{account[:SA_ID_MAX - 5]}-{hashlib.sha256(app_name.encode()).hexdigest()[:4]}"


def service_account(project: str, app_name: str) -> str:
    return f"{service_account_id(app_name)}@{project}.iam.gserviceaccount.com"


def service_account_owned(account: dict | None, app_name: str) -> bool:
    return account is not None and account.get("displayName") == f"{SA_DISPLAY_NAME} {app_name}"


def iap_agent(project_number: str) -> str:
    return f"service-{project_number}@gcp-sa-iap.iam.gserviceaccount.com"


def project_number(project: str) -> str:
    found = gc.rest_json(f"{RESOURCE_MANAGER}/projects/{project}", lambda: None) or {}
    return found.get("projectNumber") or gc.run_quiet(
        "projects", "describe", project, "--format=value(projectNumber)").strip()


def service_url(app_name: str, number: str, region: str) -> str:
    """The URL Cloud Run gives a service, known before the first deploy."""
    return f"https://{service_name(app_name)}-{number}.{region}.run.app/"


def env_flag(pairs: list[tuple[str, str]]) -> str:
    """One --set-env-vars value whose values may hold commas (a JSON of folder URLs)."""
    return f"^{ENV_DELIMITER}^" + ENV_DELIMITER.join(f"{key}={value}" for key, value in pairs)


def read_urls(app: dict, bucket: str) -> dict[str, str]:
    return {other: gc.store_url(bucket, other) for other in app["storage_read"]}


def iap_members(app: dict) -> list[str]:
    auth = app["auth"]
    return ([f"domain:{domain}" for domain in auth.get("allowed_domains") or []]
            + [f"group:{group}" for group in auth.get("allowed_groups") or []])


def iap_policy_members(project: str, number: str, region: str, service: str) -> list[str]:
    policy = gc.rest_json(
        f"{IAP}/projects/{number}/iap_web/cloud_run-{region}/services/{service}:getIamPolicy",
        lambda: gc.describe_json("iap", "web", "get-iam-policy", "--resource-type=cloud-run",
                                 "--service", service, "--region", region, "--project", project),
        data=json.dumps({"options": {"requestedPolicyVersion": 3}}).encode())
    return [member for binding in (policy or {}).get("bindings") or []
            if binding.get("role") == IAP_ROLE for member in binding.get("members") or []]


def iap_changes(current: list[str], wanted: list[str]) -> tuple[list[str], list[str]]:
    """(members to add, members to remove). pdt removes only the domain:, group:, and pdt
    workforce pool members it could have made; a user: or serviceAccount: someone added by hand
    stays."""
    add = [member for member in wanted if member not in current]
    remove = [member for member in current if member not in wanted
              and (member.split(":", 1)[0] in ("domain", "group") or member.startswith(PDT_POOLS))]
    return add, remove


def pool_id(project: str, tenant: str) -> str:
    """The project's workforce pool for the Microsoft Entra tenant. A pool ID is unique across
    all of Google Cloud, so it is a hash."""
    return "pdt-" + hashlib.sha256(f"{project}/{tenant}".encode()).hexdigest()[:16]


def pool_path(pool: str) -> str:
    return f"locations/global/workforcePools/{pool}"


def registration_name(project: str) -> str:
    """The name of the application pdt registers in Microsoft Entra for the project."""
    return f"pdt Google Cloud {project}"


def workforce_members(app: dict, pool: str, groups: list[str]) -> list[str]:
    """Who may enter through the pool: with allowed_domains every member account of the
    tenant, and the members of each group (their object IDs), guests too."""
    base = f"principalSet://iam.googleapis.com/{pool_path(pool)}"
    members = [f"{base}/attribute.acct/{MEMBER_ACCT}"] if app["auth"].get("allowed_domains") else []
    return members + [f"{base}/group/{group}" for group in groups]


def workforce_read(*args: str) -> tuple[dict | None, bool]:
    """(the resource gcloud describes, or None when it does not exist; False when the deployer
    may not read it)."""
    proc = gc.gcloud(*args, "--format=json")
    if proc.returncode == 0:
        return json.loads(proc.stdout or "null"), True
    if "PERMISSION_DENIED" in proc.stderr:
        return None, False
    if gc.not_found(proc.stderr):
        return None, True
    console.say(console.escape(proc.stderr.strip()))
    fail(f"{console.value('pdt gcloud ' + ' '.join(args[:4]))} failed; fix the problem above "
         "and re-run")


def role_line(role: str, scope: str, scope_id: str) -> str:
    """The command that gives the signed-in account `role` on the organization or project."""
    account = gc.gcloud("auth", "list", "--filter=status:ACTIVE",
                        "--format=value(account)").stdout.strip() or "YOUR_ACCOUNT"
    kind = "serviceAccount" if account.endswith(".gserviceaccount.com") else "user"
    return (f"gcloud {scope}s add-iam-policy-binding {scope_id} --member={kind}:{account} "
            f"--role={role}")


def owned(resource: dict | None) -> bool:
    return str((resource or {}).get("description") or "").startswith(OWNED)


def key_id(provider: dict | None) -> str:
    """The key ID of the Entra client secret that pdt gave the provider, from its description."""
    return str((provider or {}).get("description") or "").rpartition(" ")[2]


def issuer(tenant: str) -> str:
    return f"https://login.microsoftonline.com/{tenant}/v2.0"


@dataclass
class Workforce:
    """What Microsoft sign-in through Identity-Aware Proxy needs, as a deploy found it. `token`
    and `tenant` are "" when a plan finds no Microsoft sign-in."""
    org: str
    tenant: str
    token: str
    groups: list[str]
    registered: list[dict]
    pool: dict | None
    provider: dict | None
    client: dict | None
    credential: dict | None
    may_read_pool: bool

    def pool_id(self, project: str) -> str:
        return pool_id(project, self.tenant) if self.tenant else ""


def read_workforce(app: dict, project: str, plan_only: bool) -> Workforce:
    """Read the Microsoft Entra tenant, the application pdt registered in it, and the
    workforce pool, provider, and OAuth client of the project. Stops the deploy before any
    change when one of them cannot be used."""
    org = organization_id(project)
    if org is None:
        fail("pdt may not read the project's organization; Microsoft sign-in needs a workforce "
             "pool in it")
    if not org:
        fail("the project has no organization, and Microsoft sign-in through Identity-Aware "
             "Proxy needs a workforce pool, which belongs to an organization; move the project "
             "into an organization")
    domains = app["auth"].get("allowed_domains") or []
    with console.waiting("reading: Microsoft Entra tenants"):
        tenants = {domain: entra.tenant_of(domain) for domain in domains}
    unknown = [domain for domain, tenant in tenants.items() if tenant in ("", entra.CONSUMER_TENANT)]
    if unknown:
        fail("web.auth.allowed_domains: " + ", ".join(console.value(d) for d in unknown)
             + " is not a domain of a Microsoft Entra tenant, so its accounts cannot sign in")
    if len(set(tenants.values())) > 1:
        fail("web.auth.allowed_domains: the domains belong to "
             f"{console.value(len(set(tenants.values())))} Microsoft Entra tenants, and one app "
             "signs in the accounts of one tenant; list the domains of one tenant")
    tenant = next(iter(tenants.values()), "")
    token = entra.graph_token(tenant, plan_only)
    tenant = tenant or (entra.token_tenant(token) if token else "")
    groups, registered = [], []
    if token:
        with console.waiting("reading: Microsoft Entra"):
            verified = entra.verified_domains(token)
            others = [domain for domain in domains if domain.lower() not in verified]
            if others:
                fail("web.auth.allowed_domains: " + ", ".join(console.value(d) for d in others)
                     + f" is not a verified domain of Microsoft Entra tenant "
                     f"{console.value(tenant)}")
            groups = [entra.group_id(token, group)
                      for group in app["auth"].get("allowed_groups") or []]
            registered = entra.applications(token, registration_name(project))
    pool = provider = client = credential = None
    may_read_pool = True
    with console.waiting("reading: workforce pool"):
        if tenant:
            name = pool_id(project, tenant)
            pool, may_read_pool = workforce_read("iam", "workforce-pools", "describe", name,
                                                 "--location=global")
            if pool is not None and not owned(pool):
                fail(f"workforce pool {console.value(name)} exists but is not managed by PDT")
            if pool is not None:
                provider, _ = workforce_read("iam", "workforce-pools", "providers", "describe",
                                             WORKFORCE_PROVIDER, f"--workforce-pool={name}",
                                             "--location=global")
        client, may_read_client = workforce_read("iam", "oauth-clients", "describe", OAUTH_CLIENT,
                                                 "--project", project, "--location=global")
        if client is not None and not owned(client):
            fail(f"OAuth client {console.value(OAUTH_CLIENT)} exists but is not managed by PDT")
        if client is not None:
            credential, _ = workforce_read("iam", "oauth-clients", "credentials", "describe",
                                           OAUTH_CLIENT, f"--oauth-client={OAUTH_CLIENT}",
                                           "--project", project, "--location=global")
    if not plan_only and not may_read_pool:
        fail(f"your Google account may not manage workforce pools in organization "
             f"{console.value(org)}. An organization administrator can allow it with: "
             f"{console.value(role_line(WORKFORCE_POOL_ROLE, 'organization', org))}")
    if not plan_only and not may_read_client:
        fail(f"your Google account may not manage OAuth clients in project "
             f"{console.value(project)}; allow it with: "
             f"{console.value(role_line(OAUTH_CLIENT_ROLE, 'project', project))}")
    return Workforce(org, tenant, token, groups, registered, pool, provider, client, credential,
                     may_read_pool)


def workforce_actions(app: dict, project: str, wf: Workforce) -> list:
    """The plan lines of the Microsoft side and the Google side of the sign-in."""
    tenant = console.value(wf.tenant) if wf.tenant else "of your Microsoft sign-in"
    actions = []
    if not wf.token:
        actions.append(console.Markup(
            "sign in to Microsoft (the plan read nothing from Microsoft Entra, so it does not "
            "check allowed_domains and allowed_groups there)"))
    actions.append(console.Markup(
        ("use existing" if wf.registered else "register")
        + f" application {console.value(registration_name(project))} in Microsoft Entra tenant "
        f"{tenant}, for the sign-in of its accounts"))
    pool = wf.pool_id(project) or "pdt-<hash of the project and the tenant>"
    verb = {"ACTIVE": "use existing", "DELETED": "restore deleted"}.get(
        (wf.pool or {}).get("state"), "create")
    actions.append(console.Markup(
        verb + f" workforce pool {console.value(pool)} in organization {console.value(wf.org)}"
        + ("" if wf.may_read_pool else
           f" (needs {console.value(WORKFORCE_POOL_ROLE)} on the organization, which your "
           "account does not have)")))
    actions.append(console.Markup(
        ("update" if wf.provider else "create")
        + f" provider {console.value(WORKFORCE_PROVIDER)} in {console.value(pool)}: Microsoft "
        f"Entra tenant {tenant}, authorization code flow with a client secret of the "
        "application"))
    actions.append(console.Markup(
        ("use existing" if wf.client else "create")
        + f" OAuth client {console.value(OAUTH_CLIENT)} for Identity-Aware Proxy in project "
        f"{console.value(project)}"))
    actions.append(console.Markup(f"sign visitors in through workforce pool {console.value(pool)}"))
    if app["auth"].get("allowed_domains"):
        actions.append(console.Markup(
            f"allow every member account of Microsoft Entra tenant {tenant} ("
            + ", ".join(console.value(d) for d in app["auth"]["allowed_domains"])
            + ") to enter; guest accounts enter only through allowed_groups"))
    for group in app["auth"].get("allowed_groups") or []:
        actions.append(console.Markup(f"allow the members of Microsoft Entra group "
                                      f"{console.value(group)} to enter"))
    return actions


def iam_operation(answer: dict | None, what: str) -> None:
    """Wait until the IAM long-running operation `answer` is done."""
    for _ in range(OPERATION_POLLS):
        if not answer or answer.get("done"):
            break
        time.sleep(OPERATION_POLL_SECONDS)
        answer = gc.api_json(f"{IAM}/{answer['name']}")
    if answer and (answer.get("error") or not answer.get("done")):
        fail(f"{console.escape(what)} did not finish: "
             f"{console.escape(str((answer.get('error') or {}).get('message') or 'timed out'))}")


def ensure_workforce(app: dict, project: str, wf: Workforce) -> tuple[str, str]:
    """Make the Microsoft side and the Google side of the sign-in, and return the OAuth client
    ID and secret that Identity-Aware Proxy signs visitors in with."""
    pool = wf.pool_id(project)
    application = entra.ensure_application(
        wf.token, wf.registered[0] if wf.registered else None, registration_name(project),
        SIGNIN_CALLBACK.format(pool=pool))
    if (wf.pool or {}).get("state") == "DELETED":
        console.step(f"restoring workforce pool {console.value(pool)}")
        gc.run_quiet("iam", "workforce-pools", "undelete", pool, "--location=global")
    elif wf.pool is None:
        console.step(f"creating workforce pool {console.value(pool)}")
        made = gc.gcloud("iam", "workforce-pools", "create", pool, f"--organization={wf.org}",
                         "--location=global", "--display-name=pdt Microsoft sign-in",
                         f"--description={OWNED}: Microsoft Entra sign-in for project {project}",
                         slow=f"creating: workforce pool {console.value(pool)}")
        if made.returncode != 0 and "ALREADY_EXISTS" not in made.stderr:
            console.say(console.escape(made.stderr.strip()))
            fail(f"{console.value('pdt gcloud iam workforce-pools create')} failed; fix the "
                 "problem above and re-run the deploy")
    provider = wf.provider
    if (provider or {}).get("state") == "DELETED":
        gc.run_quiet("iam", "workforce-pools", "providers", "undelete", WORKFORCE_PROVIDER,
                     f"--workforce-pool={pool}", "--location=global")
    oidc = (provider or {}).get("oidc") or {}
    same_app = oidc.get("clientId") == application["appId"]
    secret = ""
    held = key_id(provider)
    if not same_app or not entra.secret_usable(application, held):
        held, secret = entra.add_secret(wf.token, application)
    body = {"displayName": "Microsoft Entra", "description": f"{OWNED}; client secret {held}",
            "attributeMapping": ATTRIBUTE_MAPPING,
            "oidc": {"issuerUri": issuer(wf.tenant), "clientId": application["appId"],
                     "webSsoConfig": {"responseType": "CODE",
                                      "assertionClaimsBehavior": "ONLY_ID_TOKEN_CLAIMS"}}}
    if secret:
        body["oidc"]["clientSecret"] = {"value": {"plainText": secret}}
    url = f"{IAM}/{pool_path(pool)}/providers"
    current = {key: (provider or {}).get(key) for key in ("description", "attributeMapping")}
    current["oidc"] = {key: oidc.get(key) for key in ("issuerUri", "clientId", "webSsoConfig")}
    wanted = {**body, "oidc": {k: v for k, v in body["oidc"].items() if k != "clientSecret"}}
    wanted.pop("displayName")
    try:
        if provider is None:
            console.step(f"creating provider {console.value(WORKFORCE_PROVIDER)} in "
                         f"{console.value(pool)}")
            iam_operation(gc.api_json(f"{url}?workforcePoolProviderId={WORKFORCE_PROVIDER}",
                                      json.dumps(body).encode()), "creating the provider")
        elif secret or current != wanted:
            console.step(f"updating provider {console.value(WORKFORCE_PROVIDER)} in "
                         f"{console.value(pool)}")
            mask = "description,attributeMapping,oidc.issuerUri,oidc.clientId,oidc.webSsoConfig"
            iam_operation(gc.api_json(
                f"{url}/{WORKFORCE_PROVIDER}?updateMask={mask}"
                + (",oidc.clientSecret" if secret else ""), json.dumps(body).encode(), "PATCH"),
                "updating the provider")
    except gc.ApiReadError as exc:
        fail(f"Google Cloud refused the provider of workforce pool {console.value(pool)} (HTTP "
             f"{console.value(exc.status)}); an organization administrator can allow it with: "
             f"{console.value(role_line(WORKFORCE_POOL_ROLE, 'organization', wf.org))}")
    if secret:
        entra.remove_secrets(wf.token, application, held)
    client = wf.client
    location = ("--project", project, "--location=global")
    if (client or {}).get("state") == "DELETED":
        gc.run_quiet("iam", "oauth-clients", "undelete", OAUTH_CLIENT, *location)
    elif client is None:
        console.step(f"creating OAuth client {console.value(OAUTH_CLIENT)}")
        made = gc.gcloud("iam", "oauth-clients", "create", OAUTH_CLIENT, *location,
                         "--client-type=CONFIDENTIAL_CLIENT",
                         "--display-name=pdt Identity-Aware Proxy", f"--description={OWNED}",
                         "--allowed-scopes=https://www.googleapis.com/auth/cloud-platform",
                         "--allowed-redirect-uris=https://localhost/",
                         "--allowed-grant-types=authorization_code_grant")
        if made.returncode != 0 and "ALREADY_EXISTS" not in made.stderr:
            console.say(console.escape(made.stderr.strip()))
            fail(f"{console.value('pdt gcloud iam oauth-clients create')} failed; fix the "
                 "problem above and re-run the deploy")
    if client is None or client.get("state") == "DELETED":
        client = json.loads(gc.run_quiet("iam", "oauth-clients", "describe", OAUTH_CLIENT,
                                         *location, "--format=json") or "{}")
    redirect = IAP_REDIRECT.format(client=client["clientId"])
    if client.get("allowedRedirectUris") != [redirect]:
        gc.run_quiet("iam", "oauth-clients", "update", OAUTH_CLIENT, *location,
                     f"--allowed-redirect-uris={redirect}")
    credential = wf.credential
    if credential is None:
        made = gc.gcloud("iam", "oauth-clients", "credentials", "create", OAUTH_CLIENT,
                         f"--oauth-client={OAUTH_CLIENT}", *location, "--display-name=pdt")
        if made.returncode != 0 and "ALREADY_EXISTS" not in made.stderr:
            console.say(console.escape(made.stderr.strip()))
            fail(f"{console.value('pdt gcloud iam oauth-clients credentials')} failed; fix the "
                 "problem above and re-run the deploy")
        credential = json.loads(gc.run_quiet(
            "iam", "oauth-clients", "credentials", "describe", OAUTH_CLIENT,
            f"--oauth-client={OAUTH_CLIENT}", *location, "--format=json") or "{}")
    return str(client["clientId"]), str(credential["clientSecret"])


def iap_settings_url(number: str, region: str, service: str) -> str:
    return f"{IAP}/projects/{number}/iap_web/cloud_run-{region}/services/{service}:iapSettings"


def iap_identity_sources(number: str, region: str, service: str) -> list[str]:
    try:
        settings = gc.api_json(iap_settings_url(number, region, service)) or {}
    except gc.ApiReadError:
        return []
    return list((settings.get("accessSettings") or {}).get("identitySources") or [])


def set_iap_settings(number: str, region: str, service: str, access: dict) -> None:
    """Write the identity source of Identity-Aware Proxy for the service: the workforce pool
    and OAuth client in `access`, or Google accounts when it is empty."""
    mask = "iapSettings.accessSettings.identitySources"
    if access:
        mask += ("," + ",".join(f"iapSettings.accessSettings.workforceIdentitySettings.{field}"
                                for field in ("workforcePools", "oauth2.clientId",
                                              "oauth2.clientSecret")))
    body = {"accessSettings": access or {"identitySources": []}}
    try:
        gc.api_json(f"{iap_settings_url(number, region, service)}?updateMask={mask}",
                    json.dumps(body).encode(), "PATCH")
    except gc.ApiReadError as exc:
        fail(f"Google Cloud refused the settings of Identity-Aware Proxy for "
             f"{console.value(service)} (HTTP {console.value(exc.status)})")


@dataclass
class Organization:
    """The project's organization, as far as the deployer may read it."""
    primary: str  # "" for a project with no organization
    domains: set[str]  # lower case: the primary domain and every other domain pdt found
    complete: bool  # the Directory API listed every domain of the Workspace account


def organization_id(project: str) -> str | None:
    """The ID of the project's organization, "" for a project with no organization, or None
    when the deployer may not read it."""
    def ancestors() -> dict | None:
        found = gc.describe_json("projects", "get-ancestors", project)
        return None if found is None else {"ancestor": [{"resourceId": item} for item in found]}

    ancestry = gc.rest_json(f"{RESOURCE_MANAGER}/projects/{project}:getAncestry", ancestors,
                            data=b"{}")
    if ancestry is None:
        return None
    return str(next((item["resourceId"].get("id") for item in ancestry.get("ancestor") or []
                     if (item.get("resourceId") or {}).get("type") == "organization"), ""))


def organization(project: str) -> Organization | None:
    """The project's organization, or None when the deployer may not read it."""
    org = organization_id(project)
    if org is None:
        return None
    if not org:
        return Organization("", set(), True)
    described = gc.rest_json(f"{RESOURCE_MANAGER}/organizations/{org}",
                             lambda: gc.describe_json("organizations", "describe", str(org)))
    if described is None:
        return None
    primary = described.get("displayName", "")
    customer = (described.get("owner") or {}).get("directoryCustomerId")
    listed = directory_domains(customer) if customer else None
    if listed is not None:
        return Organization(primary, {primary.lower(), *listed}, True)
    # A deployer of an organization's project most often has an account of that organization.
    account = gc.gcloud("auth", "list", "--filter=status:ACTIVE", "--format=value(account)")
    own = account.stdout.strip().rpartition("@")[2].lower()
    return Organization(primary, {primary.lower()} | ({own} if own and not
                                                     own.endswith(".gserviceaccount.com") else set()),
                        False)


def directory_domains(customer: str) -> set[str] | None:
    """Every domain of the Workspace account, or None when the deployer may not list them: the
    Directory API needs a Workspace admin and the admin.directory.domain.readonly scope."""
    token = gc.access_token()
    request = urllib.request.Request(f"{DIRECTORY}/customer/{customer}/domains",
                                     headers={"Authorization": f"Bearer {token}"})
    try:
        answer = fetch_json(request, open_url=gc.API_OPENER.open) or {}
    except Exception:  # most deployers' tokens lack the scope
        return None
    return {domain["domainName"].lower() for domain in answer.get("domains") or []
            if domain.get("domainName")}


def audience_problems(app: dict, org: Organization | None) -> tuple[list[str], list[str]]:
    """Who the Google-managed OAuth client cannot sign in, as (problems that stop the deploy,
    cautions): it serves only accounts of the project's organization
    (https://docs.cloud.google.com/run/docs/securing/identity-aware-proxy-cloud-run)."""
    if org is None:
        return [], ["pdt may not read the project's organization, so it cannot check that the "
                    "accounts in allowed_domains can sign in"]
    if not org.primary:
        return ["the project has no organization, so Identity-Aware Proxy's Google-managed sign-in "
                "lets no one in; move the project into an organization"], []
    others = [other for other in app["auth"].get("allowed_domains") or []
              if other.lower() not in org.domains]
    if org.complete:
        return [f"{other} is not a domain of the project's organization ({org.primary}), so its "
                f"accounts cannot sign in" for other in others], []
    return [], [f"{other} is not the organization's primary domain ({org.primary}), and pdt may not "
                f"list its other domains; if {other} is not one of them, its accounts cannot sign in"
                for other in others]


def ensure_iap_agent(project: str, number: str) -> str:
    """The IAP service agent's email; Service Usage creates the agent when the project has
    none yet (the gcloud form of this call needs the beta component)."""
    email = iap_agent(number)
    token = gc.run_quiet("auth", "print-access-token").strip()
    request = urllib.request.Request(
        f"{SERVICE_USAGE}/projects/{project}/services/{IAP_API}:generateServiceIdentity",
        data=b"", method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Length": "0"})
    try:
        answer = fetch_json(request, open_url=gc.API_OPENER.open) or {}
    except Exception as exc:  # the agent most often exists already; the binding below tells
        console.note(f"could not ask Service Usage for the IAP service agent "
                     f"({console.escape(str(exc))}); using {console.value(email)}")
        return email
    return (answer.get("response") or answer).get("email") or email


def volume_name(other: str) -> str:
    """A Cloud Run volume name for another app's folder: lower case, digits, and hyphens."""
    return "read-" + re.sub(r"[^a-z0-9-]", "-", other.lower())[:50]


def deploy_args(app: dict, project: str, region: str, sa: str, image: str, url: str,
                fingerprint: str, sid: str | None, store_url: str | None, bucket: str,
                pool: str = "") -> list[str]:
    """The `gcloud run deploy` arguments for the service and its one container. `pool` names
    the workforce pool of Microsoft sign-in."""
    service = service_name(app["name"])
    port = str(web_app.port(app))
    size = web_app.resources(app)
    args = ["run", "deploy", service, "--region", region, "--project", project,
            "--service-account", sa, "--platform", "managed", "--execution-environment", "gen2",
            "--ingress", "all", "--scaling", "0" if app["pause"] else "auto",
            "--min-instances", str(size["min_instances"]),
            "--max-instances", str(size["max_instances"]),
            "--concurrency", str(size["concurrency"]), "--timeout", str(size["timeout"]),
            "--labels", f"managed-by=pdt,{BUILD_TAG}={fingerprint}"
                        + (f",{POOL_LABEL}={pool}" if pool else ""),
            "--no-allow-unauthenticated", "--iap",
            "--image", image, "--port", port, "--cpu", str(size["cpu"]),
            "--memory", f"{web_app.memory_mib(size['memory'])}Mi",
            "--startup-probe", f"httpGet.path={web_app.health_path(app)},httpGet.port={port},{PROBE}",
            # Volumes are set whole on every deploy, so a removed storage.read entry goes too.
            "--clear-volumes", "--clear-volume-mounts"]
    for other in app["storage_read"]:
        volume = volume_name(other)
        args += ["--add-volume", f"name={volume},type=cloud-storage,bucket={bucket},readonly=true,"
                                 f"mount-options=only-dir={other}",
                 "--add-volume-mount", f"volume={volume},mount-path={web_app.STORAGE_READ_DIR}/{other}"]
    env = [(web_app.ENV_PORT, port), (web_app.ENV_URL, url),
           (web_app.ENV_STORAGE_READ_DIR, web_app.STORAGE_READ_DIR)]
    if app["storage_read"]:
        env.append(("PDT_STORAGE_READ_URLS", json.dumps(read_urls(app, bucket), sort_keys=True)))
    if sid:
        env.append(("PDT_ENV_SECRET_RESOURCE", f"projects/{project}/secrets/{sid}"))
    if store_url:
        env.append(("PDT_STORAGE_URL", store_url))
    args += ["--set-env-vars", env_flag(env)]
    # With no secret, a binding from an earlier deploy must go, or the app keeps old values.
    args += ["--set-secrets", f"PDT_ENV_JSON={sid}:latest"] if sid else ["--clear-secrets"]
    return args


# How far back the estimate reads the deployed service's use, and the least of a weekday (or of
# a weekend) it needs before it trusts the measured numbers.
HISTORY_DAYS = 14
MIN_COVERED_DAYS = 0.25
FREE_REQUESTS = 2_000_000
FREE_REGISTRY_GIB = 0.5
MONITORING = "https://monitoring.googleapis.com/v3"
REGISTRY = "https://artifactregistry.googleapis.com/v1"
# Cloud Billing catalog descriptions.
CPU_SKU = "Services CPU (Request-based billing)"
MEMORY_SKU = "Services Memory (Request-based billing)"
MIN_CPU_SKU = "Services Min Instance CPU (Request-based billing)"
MIN_MEMORY_SKU = "Services Min Instance Memory (Request-based billing)"
REQUESTS_SKU = "Requests"
REGISTRY_SKU = "Artifact Registry Storage"


@dataclass
class Use:
    """A deployed service's use: billed seconds and requests on weekdays and on weekend days,
    and how many of each it covers (a part day counts as its share of 24 hours)."""
    weekday_seconds: float = 0.0
    weekday_requests: float = 0.0
    weekdays: float = 0.0
    weekend_seconds: float = 0.0
    weekend_requests: float = 0.0
    weekend_days: float = 0.0


def hourly(project: str, service: str, metric: str, start: datetime.datetime,
           end: datetime.datetime, token: str) -> dict[datetime.datetime, float]:
    """The sum of a Cloud Monitoring metric of the service in each hour from start to end."""
    params = urllib.parse.urlencode({
        "filter": f'metric.type="run.googleapis.com/{metric}" '
                  f'AND resource.labels.service_name="{service}"',
        "interval.startTime": start.isoformat(), "interval.endTime": end.isoformat(),
        "aggregation.alignmentPeriod": "3600s", "aggregation.perSeriesAligner": "ALIGN_SUM",
        "aggregation.crossSeriesReducer": "REDUCE_SUM"})
    answer = fetch_json(urllib.request.Request(
        f"{MONITORING}/projects/{project}/timeSeries?{params}",
        headers={"Authorization": f"Bearer {token}"}), open_url=gc.API_OPENER.open) or {}
    sums: dict[datetime.datetime, float] = {}
    for series in answer.get("timeSeries") or []:
        for point in series.get("points") or []:
            hour = datetime.datetime.fromisoformat(point["interval"]["endTime"].replace("Z", "+00:00"))
            value = point.get("value") or {}
            sums[hour] = sums.get(hour, 0.0) + float(value.get("doubleValue")
                                                     or value.get("int64Value") or 0)
    return sums


def measured_use(project: str, service: str, deployed: datetime.datetime,
                 now: datetime.datetime | None = None) -> Use:
    """The service's use from Cloud Monitoring, from its first deploy or HISTORY_DAYS ago."""
    end = (now or datetime.datetime.now(datetime.timezone.utc)).replace(
        minute=0, second=0, microsecond=0)
    start = max(deployed, end - datetime.timedelta(days=HISTORY_DAYS))
    use = Use()
    if end - start < datetime.timedelta(hours=1):
        return use
    token = gc.access_token()
    seconds = hourly(project, service, "container/billable_instance_time", start, end, token)
    requests = hourly(project, service, "request_count", start, end, token)
    hour = start.replace(minute=0, second=0, microsecond=0)
    while hour < end:
        share = (min(hour + datetime.timedelta(hours=1), end) - max(hour, start)) / \
            datetime.timedelta(hours=1) / 24
        stamp = hour + datetime.timedelta(hours=1)
        if hour.weekday() < 5:
            use.weekdays += share
            use.weekday_seconds += seconds.get(stamp, 0.0)
            use.weekday_requests += requests.get(stamp, 0.0)
        else:
            use.weekend_days += share
            use.weekend_seconds += seconds.get(stamp, 0.0)
            use.weekend_requests += requests.get(stamp, 0.0)
        hour += datetime.timedelta(hours=1)
    return use


def registry_bytes(project: str, region: str, repo: str) -> int:
    """The size of the image repository; gcloud's JSON leaves it out, the REST answer has it."""
    token = gc.access_token()
    answer = fetch_json(urllib.request.Request(
        f"{REGISTRY}/projects/{project}/locations/{region}/repositories/{repo}",
        headers={"Authorization": f"Bearer {token}"}), open_url=gc.API_OPENER.open) or {}
    return int(answer.get("sizeBytes") or 0)


def monthly_use(use: Use | None) -> tuple[float, float, str]:
    """(billed seconds, requests, how pdt got them) for a month."""
    if use is None or use.weekdays + use.weekend_days < MIN_COVERED_DAYS:
        seconds = SECONDS_A_VISIT * (VISITS_A_WEEKDAY * WEEKDAYS_A_MONTH
                                     + VISITS_A_WEEKEND_DAY * WEEKEND_DAYS_A_MONTH)
        return seconds, seconds / SECONDS_A_VISIT * REQUESTS_A_VISIT, "new app"
    # With only weekdays measured, a weekend day is the share of a weekday that a new app gets.
    share = VISITS_A_WEEKEND_DAY / VISITS_A_WEEKDAY
    if use.weekdays >= MIN_COVERED_DAYS:
        day_seconds, day_requests = use.weekday_seconds / use.weekdays, use.weekday_requests / use.weekdays
    else:
        day_seconds = use.weekend_seconds / use.weekend_days / share
        day_requests = use.weekend_requests / use.weekend_days / share
    if use.weekend_days >= MIN_COVERED_DAYS:
        end_seconds, end_requests = use.weekend_seconds / use.weekend_days, use.weekend_requests / use.weekend_days
    else:
        end_seconds, end_requests = day_seconds * share, day_requests * share
    return (day_seconds * WEEKDAYS_A_MONTH + end_seconds * WEEKEND_DAYS_A_MONTH,
            day_requests * WEEKDAYS_A_MONTH + end_requests * WEEKEND_DAYS_A_MONTH, "measured")


# Seconds between reads of the Cloud Billing catalog after a failed read.
CATALOG_WAITS = (10, 20, 40)


def cost_estimate(app: dict, project: str, region: str, use: Use | None = None,
                  registry_bytes: int = 0) -> CostEstimate | None:
    """Monthly cost from the service's measured use, or from the defaults for a new app, at the
    Cloud Billing catalog's list prices for the region; None when the catalog does not answer
    after CATALOG_WAITS."""
    currency = regions.local_currency()

    def price(service: str, description: str, in_currency: str) -> float:
        def read() -> list:
            ids = {s.get("displayName"): s.get("serviceId")
                   for s in gc.billing_list("services", "services", project)}
            skus = gc.billing_list(f"services/{ids[service]}/skus", "skus", project,
                                   in_currency)
            return list(gc.sku_price(skus, region, description))

        amount, _unit = cached_price("google-cloud", region, in_currency,
                                     f"{service}: {description}", read,
                                     "reading: prices from the Cloud Billing catalog")
        return amount

    size = web_app.resources(app)
    vcpu, gib = float(size["cpu"]), web_app.memory_mib(size["memory"]) / 1024
    seconds, requests, source = monthly_use(use)
    for wait in (0, *CATALOG_WAITS):
        time.sleep(wait)
        for in_currency in dict.fromkeys((currency, "USD")):
            try:
                cpu, memory = price("Cloud Run", CPU_SKU, in_currency), price("Cloud Run", MEMORY_SKU,
                                                                              in_currency)
                request = price("Cloud Run", REQUESTS_SKU, in_currency)
                stored = price("Artifact Registry", REGISTRY_SKU, in_currency)
                idle = 0.0
                if size["min_instances"]:
                    idle = size["min_instances"] * MONTH_SECONDS * (
                        vcpu * price("Cloud Run", MIN_CPU_SKU, in_currency)
                        + gib * price("Cloud Run", MIN_MEMORY_SKU, in_currency))
            except Exception as exc:  # the billing catalog is a nicety; the deploy goes on
                detail = gc.billing_detail(exc)
                continue
            items = [(f"Cloud Run: {seconds / 60:,.0f} min a month ({source})",
                      seconds * (vcpu * cpu + gib * memory))]
            if size["min_instances"]:
                items.append((f"{size['min_instances']} idle instance(s) kept running", idle))
            items.append((f"Requests: {requests:,.0f} a month (2 million free)",
                          max(0.0, requests - FREE_REQUESTS) * request))
            items.append(("Identity-Aware Proxy", 0.0))
            if web_app.auth_provider(app) == "microsoft":
                items.append(("Workforce Identity Federation", 0.0))
            registry_gib = registry_bytes / 1024 ** 3
            items.append((f"Artifact Registry: {registry_gib:.2f} GiB of images, shared "
                          "(0.5 GiB free)", max(0.0, registry_gib - FREE_REGISTRY_GIB) * stored))
            converted = "" if in_currency == "USD" else ", converted from USD by Google Cloud"
            return CostEstimate(items, f"{region} list prices{converted}, {vcpu:g} vCPU / {gib:g} GiB "
                                "billed per second while a request runs, before the Cloud Run "
                                "free tier", "excludes network egress", currency=in_currency)
    console.warn(f"No cost estimate: the Cloud Billing catalog did not answer"
                 f"{': ' + console.escape(detail) if detail else ''}")
    return None


def deploy(app: dict, assume_yes: bool, plan_only: bool = False) -> int:
    name = app["name"]
    project, region = gc.project_region(app)
    console.status("Checking your Google Cloud sign-in...")
    project = gc.preflight(app, project, assume_yes)
    service = service_name(name)
    values = gather_secrets(app)
    repo = repo_name()
    target = target_labels(app, "linux/amd64", values,
                           {"project": project, "region": region, "repo": repo})
    if skip_unchanged(app, gc.deployed_labels("services", service, region, project), target,
                      plan_only):
        return 0
    cloud = build_in_cloud(app, "Cloud Build", "linux/amd64")
    gate = web_app.gate(app, "google-cloud")
    apis = (*APIS, *((IAP_API, RESOURCE_MANAGER_API) if gate else ()), *((gc.CLOUD_BUILD_API,) if cloud else ()))
    gc.ensure_apis(project, assume_yes, apis)
    microsoft = web_app.auth_provider(app) == "microsoft"
    wf = read_workforce(app, project, plan_only) if microsoft else None
    if gate and not microsoft:
        stops, cautions = audience_problems(app, organization(project))
        if stops:
            fail("web.auth: " + "; ".join(console.escape(problem) for problem in stops))
        for caution in cautions:
            console.warn(f"web.auth: {console.escape(caution)}")

    image = f"{region}-docker.pkg.dev/{project}/{repo}/{name}:latest"
    sa = service_account(project, name)
    bucket = gc.store_bucket(project)
    store = gc.deployer_store(project, name) if app["storage"] else None
    needs_bucket = bool(app["storage"] or app["storage_read"])

    builder = gc.builder_email(project)
    builds = gc.build_bucket(project)
    sid = gc.secret_id(name)
    console.status(f"Checking current state in project {console.value(project)} "
                   f"({console.value(region)})...")
    with console.waiting("reading: resources"), ThreadPoolExecutor(gc.READ_THREADS) as pool:
        number = project_number(project)
        url = service_url(name, number, region)
        repository_read = gc.submit(pool, gc.repository_or_none, project, region, repo)
        accounts_read = gc.submit(pool, gc.service_accounts, project)
        builds_read = gc.submit(pool, gc.bucket_or_none, builds) if cloud else None
        bucket_read = gc.submit(pool, gc.bucket_or_none, bucket)
        held_read = gc.submit(pool, gc.held_reads, bucket, sa, name)
        usage_read = gc.submit(pool, gc.store_usage, project, name) if store else None
        folder_read = (gc.submit(pool, gc.folder_grant_exists, bucket, name, sa)
                       if not app["storage"] else None)
        other_read = gc.submit(pool, gc.other_profile, app, project, region)
        service_read = gc.submit(pool, gc.run_or_none, "services", service, region, project)
        secret_read = gc.submit(pool, gc.secret_or_none, project, sid)
        value_read = gc.submit(pool, gc.secret_value, project, sid) if values else None
        members_read = (gc.submit(pool, iap_policy_members, project, number, region, service)
                        if gate else None)
        repository = repository_read()
        gc.require_managed(repository, f"Artifact Registry repository {console.value(repo)}")
        repo_exists = repository is not None
        accounts = accounts_read()
        account = next((item for item in accounts if item.get("email") == sa), None)
        if account is not None and not service_account_owned(account, name):
            fail(f"service account {console.value(sa)} exists but is not managed by PDT")
        sa_exists = account is not None
        builder_exists = builds_exists = False
        if cloud:
            builder_account = next((item for item in accounts if item.get("email") == builder),
                                   None)
            if builder_account is not None and not gc.builder_owned(builder_account):
                fail(f"service account {console.value(builder)} exists but is not managed by PDT")
            builder_exists = builder_account is not None
            described = builds_read()
            gc.require_managed(described, f"bucket {console.value(builds)}")
            builds_exists = described is not None
        described = bucket_read()
        gc.require_managed(described, f"bucket {console.value(bucket)}")
        bucket_exists = described is not None
        # Grants an earlier deploy made that the config no longer names.
        held, unread = held_read() if bucket_exists else ([], "")
        if unread:
            fail(f"reading who may use {console.value(f'{bucket}/{unread}/')} failed; fix the "
                 "problem above and re-run the deploy")
        stale_reads = [other for other in held if other not in app["storage_read"]]
        stale_folder = bucket_exists and not app["storage"] and folder_read()
        usage = (usage_read() if bucket_exists else (0, 0)) if store else None
        gc.refuse_profile_change(app, other_read(), "deploy")
        current = service_read()
        gc.require_managed(current, f"Cloud Run service {console.value(service)}")
        service_exists = current is not None
        deployed = (((current or {}).get("metadata") or {}).get("labels") or {}).get(BUILD_TAG)
        secret = secret_read()
        gc.require_managed(secret, f"Secret Manager secret {console.value(sid)}")
        payload = json.dumps(values, sort_keys=True)
        secret_state = None
        if values:
            if secret is None:
                secret_state = "create"
            else:
                secret_state = "unchanged" if value_read() == payload else "update"
        members = members_read() if service_exists and gate else []
        sources = iap_identity_sources(number, region, service) if service_exists else []

        pool = wf.pool_id(project) if wf else ""
        wanted = workforce_members(app, pool, wf.groups) if wf else iap_members(app)
        add_members, remove_members = iap_changes(members, wanted if gate else [])
        groups_unknown = wf and not wf.token
        if groups_unknown:
            remove_members = [member for member in remove_members
                              if not member.startswith(PDT_POOLS)]
        reset_sources = not microsoft and "WORKFORCE_IDENTITY_FEDERATION" in sources

    actions = [console.Markup(("use existing" if repo_exists else "create")
                              + f" Artifact Registry repo {console.value(repo)}")]
    set_cleanup = not gc.cleanup_policies_set(repository)
    if set_cleanup:
        actions.append(console.Markup(f"set the clean-up policy of {console.value(repo)}: "
                                      f"{console.escape(gc.CLEANUP_LINE)}"))
    if cloud:
        actions.append(console.Markup(("use existing" if builder_exists else "create")
                                      + f" service account {console.value(builder)} for "
                                      "Cloud Build"))
        actions.append(console.Markup(("use existing" if builds_exists else "create")
                                      + f" bucket {console.value(builds)} for the Cloud Build "
                                      "upload and log (objects deleted after 1 day)"))
    actions.append(image_action(app, console.Markup(
        f"build and push image {console.value(image)}"), "Cloud Build" if cloud else ""))
    if secret_state:
        actions.append(console.Markup(f"{secret_state} secret {console.value(sid)} "
                                      f"({secret_contents(values)}, as one json blob)"))
    actions.append(console.Markup(("use existing" if sa_exists else "create")
                                  + f" service account {console.value(sa)}"))
    if store:
        actions += store_plan_lines(f"bucket {console.value(bucket)}", bucket_exists, sa, name)
    for other in app["storage_read"]:
        actions.append(console.Markup(f"allow {console.value(sa)} to read "
                                      f"{console.value(f'{bucket}/{other}/')}, mounted read-only at "
                                      f"{console.value(f'{web_app.STORAGE_READ_DIR}/{other}/')}"))
    for other in stale_reads:
        actions.append(console.Markup(f"remove {console.value(sa)} read access to "
                                      f"{console.value(f'{bucket}/{other}/')}"))
    if stale_folder:
        actions.append(console.Markup(f"remove {console.value(sa)} write access to "
                                      f"{console.value(f'{bucket}/{name}/')}"))
    size = web_app.resources(app)
    actions.append(console.Markup(
        ("update" if service_exists else "create")
        + f" Cloud Run service {console.value(service)}: {console.value(str(size['cpu']))} vCPU, "
        f"{console.value(size['memory'])}, {console.value(str(size['min_instances']))} to "
        f"{console.value(str(size['max_instances']))} instances, "
        f"{console.value(str(size['concurrency']))} requests each, "
        f"{console.value(str(size['timeout']))} s timeout, port "
        f"{console.value(str(web_app.port(app)))}, health check on "
        f"{console.value(web_app.health_path(app))}"
        + (" (paused)" if app["pause"] else "")))
    if gate:
        actions.append(console.Markup(f"put {console.value(gate)} in front of {console.value(url)}"))
        if wf:
            actions += workforce_actions(app, project, wf)
        else:
            for member in add_members:
                actions.append(console.Markup(f"allow {console.value(member)} to enter"))
        if reset_sources:
            actions.append(console.Markup("sign visitors in with Google accounts again, not "
                                          "through a workforce pool"))
        for member in remove_members:
            actions.append(console.Markup(f"no longer allow {console.value(member)} to enter"))
    use = None
    if service_exists:
        try:
            use = measured_use(project, service, datetime.datetime.fromisoformat(
                ((current.get("metadata") or {}).get("creationTimestamp") or "")
                .replace("Z", "+00:00")))
        except Exception as exc:  # Cloud Monitoring is a nicety; the estimate uses the defaults
            console.note(f"could not read the use of {console.value(service)} from Cloud "
                         f"Monitoring ({console.escape(str(exc))}); the estimate uses the "
                         "defaults for a new app")
    stored = 0
    if repo_exists:
        try:
            stored = registry_bytes(project, region, repo)
        except Exception:  # the repository's size is a nicety; the estimate shows 0
            pass
    cost = cost_estimate(app, project, region, use, stored)

    if plan_only:
        return show_plan(actions, cost)
    if not confirm(actions, assume_yes, cost):
        console.warn("Aborted; nothing was changed.")
        return DECLINED

    if DEPLOY_TAG in gc.run_labels(current) and not gc.write_deploy_labels(
            "services", service, current, region, project, {}):
        fail(f"removing label {console.value(DEPLOY_TAG)} from Cloud Run service "
             f"{console.value(service)} failed; nothing was changed. Run the deploy again.")
    if not repo_exists:
        console.step(f"creating Artifact Registry repo {console.value(repo)}")
        gc.run_quiet("artifacts", "repositories", "create", repo,
                     "--repository-format", "docker", "--location", region,
                     "--project", project, "--labels", "managed-by=pdt",
                     slow=f"creating: Artifact Registry repository {console.value(repo)}")
    if set_cleanup:
        gc.set_cleanup_policies(project, region, repo)
    containers = ((((current or {}).get("spec") or {}).get("template") or {}).get("spec") or {}
                  ).get("containers") or []
    pinned = next((c.get("image") for c in containers
                   if c.get("name", APP_CONTAINER) == APP_CONTAINER), None)

    def build(stage: Path) -> None:
        nonlocal pinned
        if cloud:
            gc.ensure_builder(project, region, repo, builder, builds, builder_exists,
                              builds_exists)
            gc.cloud_build_image(stage, image, project, region, builder, builds)
        else:
            gc.build_image(stage, image, region)
        pinned = gc.pushed_image(image, project)
        if pinned is None:
            fail(f"Artifact Registry holds no image {console.value(image)} after the build")

    fingerprint = ensure_image(app, image, "linux/amd64", "Cloud Build" if cloud else "",
                               deployed, lambda: gc.pushed_image(image, project) == pinned, build)
    if not sa_exists:
        console.step(f"creating service account {console.value(sa)}")
        gc.run_quiet("iam", "service-accounts", "create", service_account_id(name),
                     "--project", project, "--display-name", f"{SA_DISPLAY_NAME} {name}",
                     "--description", "Managed by PDT")
    if needs_bucket and not bucket_exists:
        console.step(f"creating bucket {console.value(bucket)}")
        gc.run_quiet("storage", "buckets", "create", f"gs://{bucket}",
                     "--location", region, "--project", project,
                     "--uniform-bucket-level-access", "--public-access-prevention")
        gc.run_quiet("storage", "buckets", "update", f"gs://{bucket}", "--update-labels",
                     ",".join(f"{key}={value}" for key, value in STORE_TAGS.items()))
    gc.write_all([*((gc.grant_store_access(bucket, name, sa),) if store else ()),
                  *(gc.grant_store_read(bucket, other, sa) for other in app["storage_read"]),
                  *(gc.revoke_store_read(bucket, other, sa) for other in stale_reads)])
    if stale_folder:
        gc.revoke_store_access(bucket, name, sa, True, False)
    if secret_state == "create":
        console.step(f"creating secret {console.value(sid)}")
        gc.run_quiet("secrets", "create", sid, "--project", project,
                     "--replication-policy", "automatic", "--labels", "managed-by=pdt",
                     "--data-file", "-", data=payload)
    elif secret_state == "update":
        console.step(f"updating secret {console.value(sid)}")
        gc.run_quiet("secrets", "versions", "add", sid, "--project", project,
                     "--data-file", "-", data=payload)
        gc.destroy_old_secret_versions(project, sid)
    if values:
        for role in ("roles/secretmanager.secretAccessor",
                     "roles/secretmanager.secretVersionManager"):
            gc.run_quiet("secrets", "add-iam-policy-binding", sid, "--project", project,
                         "--member", f"serviceAccount:{sa}", "--role", role)
    if gate:
        agent = ensure_iap_agent(project, number)
    if wf:
        client_id, client_secret = ensure_workforce(app, project, wf)
    console.step(f"deploying Cloud Run service {console.value(service)}")
    if any(c.get("name") == "storage-sync" for c in containers):
        fail(f"Cloud Run service {console.value(service)} still has the storage sidecar of an "
             f"earlier pdt; run {console.value(f'pdt destroy {name}')}, then deploy again")
    args = deploy_args(app, project, region, sa, pinned, url, fingerprint,
                       sid if values else None, store.url if store else None, bucket, pool)
    gc.run_quiet(*args, slow=f"deploying: Cloud Run service {console.value(service)}",
                 transient=gc.TRANSIENT if sa_exists else gc.NEW_ACCOUNT_TRANSIENT)
    described = gc.read_json_or_none("run", "services", "describe", service,
                                     "--region", region, "--project", project) or {}
    # status.url is the older hash URL; status.urls also lists the deterministic one, which the
    # console shows and PDT_URL already holds.
    urls = (described.get("status") or {}).get("urls") or []
    if urls and url.rstrip("/") not in urls:
        console.note(f"Cloud Run lists {console.value(', '.join(urls))}, not "
                     f"{console.value(url)}; the app's PDT_URL may be wrong")
    if gate:
        console.step(f"letting {console.value(gate)} call {console.value(service)}")
        gc.run_quiet("run", "services", "add-iam-policy-binding", service, "--region", region,
                     "--project", project, "--member", f"serviceAccount:{agent}",
                     "--role", "roles/run.invoker")
        if wf:
            console.step(f"signing visitors in through workforce pool {console.value(pool)}")
            set_iap_settings(number, region, service, {
                "identitySources": ["WORKFORCE_IDENTITY_FEDERATION"],
                "workforceIdentitySettings": {"workforcePools": [pool_path(pool)],
                                              "oauth2": {"clientId": client_id,
                                                         "clientSecret": client_secret}}})
        elif reset_sources:
            console.step("signing visitors in with Google accounts again")
            set_iap_settings(number, region, service, {})
        for member in add_members:
            console.step(f"allowing {console.value(member)} to enter")
            gc.run_quiet("iap", "web", "add-iam-policy-binding", "--resource-type=cloud-run",
                         "--service", service, "--region", region, "--project", project,
                         "--member", member, "--role", IAP_ROLE)
        for member in remove_members:
            console.step(f"no longer allowing {console.value(member)} to enter")
            gc.run_quiet("iap", "web", "remove-iam-policy-binding", "--resource-type=cloud-run",
                         "--service", service, "--region", region, "--project", project,
                         "--member", member, "--role", IAP_ROLE)
    gc.record_deploy("services", service, region, project, target)
    console.done(f"Deployed {console.value(name)}: {console.value(url)}")
    if app["pause"]:
        console.note(f"{console.value(name)} is paused; {console.value(f'pdt unpause {name}')} "
                     "starts it")
    return 0


def destroy(app: dict, assume_yes: bool) -> int:
    name = app["name"]
    project, region = gc.project_region(app)
    console.status("Checking your Google Cloud sign-in...")
    project = gc.preflight(app, project, assume_yes)
    gc.ensure_apis(project, assume_yes, DESTROY_APIS)
    service = service_name(name)
    repo = repo_name()
    image = f"{region}-docker.pkg.dev/{project}/{repo}/{name}"
    sa = service_account(project, name)
    bucket = gc.store_bucket(project)
    sid = gc.secret_id(name)

    console.status(f"Checking current state in project {console.value(project)} "
                   f"({console.value(region)})...")
    with console.waiting("reading: resources"):
        gc.refuse_profile_change(app, gc.other_profile(app, project, region), "destroy")
        current = gc.read_json_or_none("run", "services", "describe", service,
                                       "--region", region, "--project", project)
        delete_service = gc.managed_by_pdt(current)
        if current is not None and not delete_service:
            console.note(f"Cloud Run service {console.value(service)} is not managed by PDT; "
                         "keeping it")
        other_jobs, other_services, incomplete = gc.remaining_deploys(project, "services",
                                                                      service, region)
        jobs = [item for item in other_jobs if gc.managed_by_pdt(item)]
        services = [item for item in other_services if gc.managed_by_pdt(item)]
        # The secret, the account, and the storage grants are the project's: each stays while
        # a remaining job or service, of any app in any region, runs as the account it serves.
        accounts, pairs = gc.deploy_uses([*other_jobs, *other_services])
        elsewhere = [item for item in [*jobs, *services]
                     if gc.run_job_identity(item)[0] == service]
        secret = gc.read_json_or_none("secrets", "describe", sid, "--project", project)
        secret_owned = gc.managed_by_pdt(secret)
        delete_secret = secret_owned and not elsewhere and not incomplete
        revoke_secret = ([] if delete_secret or not secret_owned or incomplete
                         or sa in {gc.run_account(item) for item in elsewhere}
                         else gc.secret_roles(project, sid, sa))
        secret_unread = revoke_secret is None
        if secret is not None and not secret_owned:
            console.note(f"Secret Manager secret {console.value(sid)} is not managed by PDT; "
                         "keeping it")
        account = gc.service_account_or_none(project, sa)
        delete_account = (service_account_owned(account, name) and sa not in accounts
                          and not incomplete and not secret_unread)
        repository = gc.read_json_or_none("artifacts", "repositories", "describe", repo,
                                          "--location", region, "--project", project)
        images = []
        if gc.managed_by_pdt(repository):
            images = gc.list_json("artifacts", "docker", "images", "list",
                                  f"{region}-docker.pkg.dev/{project}/{repo}",
                                  "--include-tags", "--project", project)
        other_images = [item for item in images if gc.image_name(item) != name]
        delete_repo = gc.managed_by_pdt(repository) and not other_images
        delete_image = any(gc.image_name(item) == name for item in images) and not delete_repo
        # The builder and the build bucket go with the last of the project's jobs and web apps.
        last_app = not jobs and not services and not incomplete
        builder = gc.builder_email(project)
        builder_account = gc.service_account_or_none(project, builder)
        builds = gc.build_bucket(project)
        builds_bucket = gc.read_json_or_none("storage", "buckets", "describe", f"gs://{builds}")
        delete_builder = last_app and gc.builder_owned(builder_account)
        delete_builds = last_app and gc.managed_by_pdt(builds_bucket)
        store = gc.deployer_store(project, name) if app["storage"] else None
        bucket_present = gc.read_json_or_none("storage", "buckets", "describe",
                                              f"gs://{bucket}") is not None
        pool =gc.run_labels(current).get(POOL_LABEL, "") if delete_service else ""
        pools = {gc.run_labels(item).get(POOL_LABEL) for item in services} - {None}
        delete_pool = delete_client = False
        tenant = None
        if pool and not incomplete:
            found, _ = workforce_read("iam", "workforce-pools", "describe", pool,
                                      "--location=global")
            delete_pool = pool not in pools and owned(found) and found.get("state") == "ACTIVE"
            client, _ = workforce_read("iam", "oauth-clients", "describe", OAUTH_CLIENT,
                                       "--project", project, "--location=global")
            delete_client = not pools and owned(client) and client.get("state") == "ACTIVE"
        if delete_pool:
            provider, _ = workforce_read("iam", "workforce-pools", "providers", "describe",
                                         WORKFORCE_PROVIDER, f"--workforce-pool={pool}",
                                         "--location=global")
            tenant = entra.GUID.search(((provider or {}).get("oidc") or {}).get("issuerUri") or "")
        keep_grant = incomplete or secret_unread or (sa, name) in pairs
        revoke_folder = (bucket_present and not keep_grant
                         and gc.folder_grant_exists(bucket, name, sa))
        revoke_bucket = (bucket_present and not keep_grant
                         and gc.bucket_grant_exists(bucket, name, sa))
        held, unread = (gc.held_reads(bucket, sa, name)
                        if bucket_present and not incomplete and not secret_unread else ([], ""))
        # An account whose read grants cannot all be read stays, with what it holds.
        revoke_reads = [] if unread else [other for other in held if (sa, other) not in pairs]
        delete_account = delete_account and not unread
        if unread:
            revoke_folder = revoke_bucket = False
            revoke_secret = []

    token, registered = "", []
    if tenant:
        token = entra.graph_token(tenant.group(0), False)
        with console.waiting("reading: Microsoft Entra"):
            registered = entra.applications(token, registration_name(project))
    if incomplete:
        console.note(f"The list of Cloud Run jobs and services in other regions is incomplete "
                     f"({console.escape(incomplete)}); keeping what apps share across regions")
    if unread:
        console.note(f"Reading who may use {console.value(f'{bucket}/{unread}/')} failed; "
                     f"keeping {console.value(sa)} and its access")
    if revoke_secret is None:
        console.note(f"Reading who may use secret {console.value(sid)} failed; keeping "
                     f"{console.value(sa)} and its access")
    actions = []
    if revoke_folder or revoke_bucket:
        actions.append(console.Markup(f"remove {console.value(sa)} write access to "
                                      f"{console.value(f'{bucket}/{name}/')}"))
    if revoke_secret:
        actions.append(console.Markup(f"remove {console.value(sa)} access to secret "
                                      f"{console.value(sid)}"))
    for other in revoke_reads:
        actions.append(console.Markup(f"remove {console.value(sa)} read access to "
                                      f"{console.value(f'{bucket}/{other}/')}"))
    if delete_service:
        actions.append(console.Markup(f"delete Cloud Run service {console.value(service)} and "
                                      "its sign-in bindings"))
    if delete_pool:
        actions.append(console.Markup(f"delete workforce pool {console.value(pool)} and its "
                                      "provider (Google Cloud keeps a deleted pool for 30 days)"))
    for application in registered:
        actions.append(console.Markup(f"delete application "
                                      f"{console.value(application['displayName'])} from "
                                      "Microsoft Entra"))
    if delete_client:
        actions.append(console.Markup(f"delete OAuth client {console.value(OAUTH_CLIENT)}"))
    if delete_secret:
        actions.append(console.Markup(f"delete secret {console.value(sid)}"))
    if delete_image:
        actions.append(console.Markup(f"delete Artifact Registry image {console.value(image)}"))
    if delete_account:
        actions.append(console.Markup(f"delete service account {console.value(sa)}"))
    if delete_repo:
        actions.append(console.Markup(f"delete Artifact Registry repository {console.value(repo)}"))
    if delete_builder:
        actions.append(console.Markup(f"delete service account {console.value(builder)}"))
    if delete_builds:
        actions.append(console.Markup(f"delete bucket {console.value(builds)}"))
    kept = []
    if current is not None and not delete_service:
        kept.append(f"Cloud Run service {console.value(service)}")
    for item in elsewhere:
        kind = "job" if item in jobs else "service"
        kept.append(f"Cloud Run {kind} {console.value(service)} "
                    f"({console.value(gc.run_job_identity(item)[1])})")
    if pool and not delete_pool:
        kept.append(f"workforce pool {console.value(pool)}")
    if secret is not None and not delete_secret:
        kept.append(f"Secret Manager secret {console.value(sid)}")
    if account is not None and not service_account_owned(account, name):
        kept.append(f"service account {console.value(sa)} (not managed by PDT)")
    elif account is not None and not delete_account:
        kept.append(f"service account {console.value(sa)}")
    if repository is not None and not delete_repo:
        kept.append(f"Artifact Registry repository {console.value(repo)} (shared)")
    if builder_account is not None and not delete_builder:
        kept.append(f"service account {console.value(builder)}")
    if builds_bucket is not None and not delete_builds:
        kept.append(f"bucket {console.value(builds)}")
    if bucket_present and store is not None:
        kept.append(store_kept_line(f"bucket {console.value(bucket)}", store.usage()[0], name))
    if not actions:
        console.done(f"Nothing to remove for {console.value(name)} in project "
                     f"{console.value(project)}.")
        if kept:
            console.heading("Still present:")
            for resource in kept:
                console.bullet(resource)
        return 0
    if store is not None and (revoke_folder or revoke_bucket):
        warn_if_locked(store, name)
    if not confirm(actions, assume_yes):
        console.warn("Aborted; nothing was changed.")
        return DECLINED

    if revoke_folder or revoke_bucket:
        gc.revoke_store_access(bucket, name, sa, revoke_folder, revoke_bucket)
    gc.write_all([gc.revoke_store_read(bucket, other, sa) for other in revoke_reads])
    if revoke_secret:
        console.step(f"removing {console.value(sa)} access to secret {console.value(sid)}")
        for role in revoke_secret:
            gc.run_quiet("secrets", "remove-iam-policy-binding", sid, "--project", project,
                         "--member", f"serviceAccount:{sa}", "--role", role)
    if delete_service:
        console.step(f"deleting Cloud Run service {console.value(service)}")
        gc.run_quiet("run", "services", "delete", service, "--region", region,
                     "--project", project, "--quiet",
                     slow=f"deleting: Cloud Run service {console.value(service)}")
    if delete_pool:
        console.step(f"deleting workforce pool {console.value(pool)}")
        gc.run_quiet("iam", "workforce-pools", "delete", pool, "--location=global", "--quiet")
    for application in registered:
        entra.delete_application(token, application)
    if delete_client:
        console.step(f"deleting OAuth client {console.value(OAUTH_CLIENT)}")
        gc.run_quiet("iam", "oauth-clients", "delete", OAUTH_CLIENT, "--project", project,
                     "--location=global", "--quiet")
    if delete_secret:
        console.step(f"deleting secret {console.value(sid)}")
        gc.run_quiet("secrets", "delete", sid, "--project", project, "--quiet")
    if delete_image:
        console.step(f"deleting Artifact Registry image {console.value(image)}")
        gc.run_quiet("artifacts", "docker", "images", "delete", image,
                     "--delete-tags", "--project", project, "--quiet",
                     slow=f"deleting: Artifact Registry image {console.value(image)}")
    if delete_account:
        console.step(f"deleting service account {console.value(sa)}")
        gc.run_quiet("iam", "service-accounts", "delete", sa, "--project", project, "--quiet")
    if delete_repo:
        console.step(f"deleting Artifact Registry repository {console.value(repo)}")
        gc.run_quiet("artifacts", "repositories", "delete", repo, "--location", region,
                     "--project", project, "--quiet",
                     slow=f"deleting: Artifact Registry repository {console.value(repo)}")
    if delete_builder:
        console.step(f"deleting service account {console.value(builder)}")
        gc.run_quiet("iam", "service-accounts", "delete", builder, "--project", project, "--quiet")
    if delete_builds:
        console.step(f"deleting bucket {console.value(builds)}")
        gc.run_quiet("storage", "rm", "--recursive", f"gs://{builds}/", "--project", project,
                     slow=f"deleting: bucket {console.value(builds)}")
    console.done(f"Removed {console.value(name)} from project {console.value(project)}.")
    if kept:
        console.heading("Still present:")
        for resource in kept:
            console.bullet(resource)
    return 0


def deployed_runs(project: str, region: str, service: str) -> list[runs_cli.Run]:
    """The deployed service as one run: started at its last deploy, running while it is
    ready. [] when nothing is deployed."""
    current = gc.read_json_or_none("run", "services", "describe", service,
                                   "--region", region, "--project", project)
    if current is None:
        return []
    conditions = {c.get("type"): c for c in (current.get("status") or {}).get("conditions") or []}
    ready = conditions.get("Ready") or {}
    revision = gc.read_json_or_none(
        "run", "revisions", "describe",
        (current.get("status") or {}).get("latestCreatedRevisionName") or "",
        "--region", region, "--project", project) \
        if (current.get("status") or {}).get("latestCreatedRevisionName") else None
    when = (((revision or {}).get("metadata") or {}).get("creationTimestamp")
            or (current.get("metadata") or {}).get("creationTimestamp"))
    status = {"True": "running", "False": "failed"}.get(ready.get("status"), "running")
    annotations = (current.get("metadata") or {}).get("annotations") or {}
    if annotations.get(SCALING_MODE) == "manual" and str(annotations.get(MANUAL_COUNT)) == "0":
        status = "stopped"
    return [runs_cli.Run(service, datetime.datetime.fromisoformat(when), None, status)]


def service_filter(service: str) -> str:
    return f'{REVISION_FILTER} AND resource.labels.service_name="{service}" AND {SERVICE_LOGS}'


def service_line(entry: dict) -> runs_cli.Line:
    line = gc.entry_line(entry)
    if entry.get("logName", "").endswith(("varlog%2Fsystem", "%2Fvar%2Flog%2Fsystem")):
        line.message = f"[system] {line.message}"
    return line


def read_lines(project: str, service: str, since: datetime.datetime | None = None
               ) -> list[runs_cli.Line]:
    after = "" if since is None else f' AND timestamp>="{since.isoformat()}"'
    proc = gc.gcloud("logging", "read", service_filter(service) + after, "--project", project,
                     "--order", "asc", "--format=json")
    if proc.returncode != 0:
        console.warn_once(f"Cloud Logging did not return the lines of {console.value(service)}: "
                          f"{console.escape(proc.stderr.strip())}")
        return []
    return [service_line(entry) for entry in json.loads(proc.stdout or "null") or []]


def stream_lines(project: str, service: str, run: runs_cli.Run,
                 follow: bool) -> Iterator[runs_cli.Line]:
    if not follow:
        yield from read_lines(project, service, run.started)
        return
    stop = threading.Event()
    tail = gc.tail_entries(project, service_filter(service), stop)
    try:
        yield from runs_cli.store_and_tail(
            lambda since: read_lines(project, service, since or run.started),
            (service_line(entry) for entry in tail), gc.HOLD)
    finally:
        stop.set()


def service_page(project: str, region: str, service: str, tab: str = "") -> str:
    return (f"https://console.cloud.google.com/run/detail/{region}/{service}/{tab}"
            f"?project={project}")


def runs(app: dict, rest: list[str], assume_yes: bool) -> int:
    project, region = gc.project_region(app)
    project = gc.preflight(app, project, assume_yes)
    service = service_name(app["name"])
    return runs_cli.runs(lambda: deployed_runs(project, region, service), app["name"], rest,
                         page=service_page(project, region, service),
                         note="The deployed service; it started at its last deploy.")


def logs(app: dict, rest: list[str], assume_yes: bool,
         new: Callable[[runs_cli.Run], bool] | None = None) -> int:
    project, region = gc.project_region(app)
    project = gc.preflight(app, project, assume_yes)
    service = service_name(app["name"])
    return runs_cli.logs(lambda: deployed_runs(project, region, service),
                         lambda run, since: read_lines(project, service, since or run.started),
                         app["name"], rest, store="Cloud Logging", delay=runs_cli.LOG_DELAY,
                         hold=gc.HOLD,
                         stream=lambda run, follow: stream_lines(project, service, run, follow),
                         new=new,
                         place=runs_cli.LogPlace(
                             "Cloud Logging", f"project {project}, by service name", "Service",
                             lambda runs: [run.id for run in runs],
                             lambda: service_page(project, region, service, "logs"),
                             lambda revision: "https://console.cloud.google.com/logs/query;query="
                             f"{urllib.parse.quote(service_filter(service), safe='')}"
                             f"?project={project}"))


def deployed(app: dict, assume_yes: bool) -> int:
    project, region = gc.project_region(app)
    project = gc.preflight(app, project, assume_yes)
    found = gc.read_json_or_none("run", "services", "describe", service_name(app["name"]),
                                 "--region", region, "--project", project)
    console.data(json.dumps(found is not None))
    return 0


def pause(app: dict, paused: bool, assume_yes: bool) -> int:
    project, region = gc.project_region(app)
    project = gc.preflight(app, project, assume_yes)
    service = service_name(app["name"])
    current = gc.read_json_or_none("run", "services", "describe", service,
                                   "--region", region, "--project", project)
    if current is None:
        fail(f"Cloud Run service {console.value(service)} does not exist; run "
             f"{console.value(f'pdt deploy {app['name']}')} first")
    gc.run_quiet("run", "services", "update", service, "--region", region, "--project", project,
                 "--scaling", "0" if paused else "auto",
                 slow=f"{'stopping' if paused else 'starting'}: Cloud Run service "
                      f"{console.value(service)}")
    console.done(f"{'Paused' if paused else 'Unpaused'} {console.value(app['name'])}: Cloud Run "
                 f"service {console.value(service)} is {'stopped' if paused else 'started'}.")
    return 0


def start(app: dict, assume_yes: bool, follow: bool = False) -> int:
    """`pdt run APP --deployed` opens the deployed app in the browser."""
    project, region = gc.project_region(app)
    project = gc.preflight(app, project, assume_yes)
    url = service_url(app["name"], project_number(project), region)
    console.done(f"Opening {console.value(url)}")
    webbrowser.open(url)
    return 0


def command(app: dict, name: str, rest: list[str], assume_yes: bool, plan_only: bool) -> int:
    """One provider command for a web app; `deploy_google_cloud.main` calls it."""
    if name == "runs":
        return runs(app, rest, assume_yes)
    if name == "logs":
        return logs(app, rest, assume_yes)
    if name in ("pause", "unpause"):
        return pause(app, name == "pause", assume_yes)
    if name == "start":
        return start(app, assume_yes, "--follow" in rest)
    if name == "deployed":
        return deployed(app, assume_yes)
    if name == "secrets":
        return gc.secrets(app, rest[0], assume_yes, *rest[1:])
    if name == "deploy":
        return deploy(app, assume_yes, plan_only)
    return destroy(app, assume_yes)
