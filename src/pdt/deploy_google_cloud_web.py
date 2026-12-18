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
                         web.auth.allowed_domains entry (domain:), allowed_groups
                         entry (group:), and allowed_users entry (user:); they go
                         with the service
  IAP OAuth client       when platform.oauth_client_id (or PDT_GOOGLE_OAUTH_CLIENT_ID)
                         and PDT_GOOGLE_OAUTH_CLIENT_SECRET are set, the service's IAP
                         settings sign visitors in with that client instead of the
                         Google-managed one
  domain mapping         <web.domain> (label managed-by=pdt), when web.domain is set: Cloud
                         Run routes the host name to the service, behind the same IAP, and
                         issues its certificate once DNS points at Google. The deploy prints
                         the DNS record; Google maps the domain only for an account that has
                         verified it in Search Console, which the deploy walks through. A
                         mapping pdt made that web.domain no longer names goes, and destroy
                         removes them all. Each deploy (also an unchanged one) reports the
                         domain step by step: its DNS, through Google Public DNS over HTTPS
                         (the records Google named, a proxy in front of the name, CAA records
                         that leave out Google's certificate authorities); Google's
                         certificate, which an interactive deploy offers to wait for; and
                         the live address, which must send a stranger to Google's sign-in.
                         Domain mappings are a Preview feature that gcloud reaches only
                         through its beta component, so pdt calls the API.
resources: sets the instance size, and web: its scale and timeout; web_app.service fills in
each key they do not set.
Shared with the project's jobs: the Artifact Registry repo and the bucket
pdt-data-<suffix>. A web app runs as its own account, as each job does, so a flaw
in it cannot reach a job's secret or write a job's files.

A web app with `storage.read` gets each named app's folder of the bucket mounted
read-only at /pdt/storage/<app>/ (a Cloud Storage volume, through Cloud Storage
FUSE, limited to that folder with `only-dir`). The service account gets Storage
Object Viewer on each such folder. A file the job writes shows up within about a
minute, the FUSE metadata cache's lifetime.

The URL is known before the first deploy:
https://pdt-<app>-<project number>.<region>.run.app. IAP signs each visitor in
with Google through the Google-managed OAuth client, so nothing is made in the
Cloud console by hand, and forwards the email in X-Goog-Authenticated-User-Email.
That client serves only accounts of the project's organization. To let in
accounts from elsewhere (a group of another company, a personal Gmail account),
or to deploy to a project with no organization, the deployer makes an OAuth
client with an External audience in the Cloud console once and puts its id and
secret in .env. This is the one step of a web app on Google Cloud that a person
does by hand, because Google has no API that creates such a client. Each deploy
sets that client on the service's IAP settings. A deploy without it leaves a
client already on the service in place, as it leaves a user: member someone added
by hand, and says so. The two values stay with the deployer: the app never gets
them, and a label holds only a PBKDF2 of the secret.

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

import base64
import datetime
import hashlib
import http.client
import json
import re
import os
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from dotenv import set_key

from pdt import config, console, deploy_google_cloud as gc, regions, runs_cli
from pdt.deploy import DECLINED, confirm, show_plan
from pdt.deploy_common import (
    BUILD_TAG, DEPLOY_TAG, SECRET_HASH_ITERATIONS, STORE_TAGS, CostEstimate, build_in_cloud,
    cached_price, ensure_image, fail, fetch_json, gather_secrets, image_action, report_url,
    require_start_jobs, secret_contents, skip_unchanged, store_kept_line, store_plan_lines,
    target_labels, warn_if_locked)
from pdt import google_oauth, local_signin, web_app
from pdt.utils.env_secret import private_file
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
# The role that may change a service's IAP settings, such as its OAuth client.
IAP_SETTINGS_ROLE = "roles/iap.settingsAdmin"
# The deployer's own OAuth client for IAP, never given to the app. Its id lives in
# platform.oauth_client_id (or PDT_GOOGLE_OAUTH_CLIENT_ID in .env) and its secret in .env.
ENV_OAUTH_CLIENT_ID = web_app.ENV_OAUTH_CLIENT_ID
ENV_OAUTH_CLIENT_SECRET = web_app.ENV_OAUTH_CLIENT_SECRET
# Where IAP sends a visitor back after Google's sign-in; the OAuth client must list it.
OAUTH_REDIRECT = "https://iap.googleapis.com/v1/oauth/clientIds/<client id>:handleRedirect"


def oauth_redirect(client_id: str) -> str:
    """The redirect URI Identity-Aware Proxy needs on the OAuth client: Google makes the client
    ID only when the client is saved, so the URI is added to the client after that."""
    return f"https://iap.googleapis.com/v1/oauth/clientIds/{client_id}:handleRedirect"
# The IAP API reads updateMask from the request, so each path starts at its iapSettings field;
# a path from accessSettings is refused with HTTP 400 "Request contains an invalid argument".
OAUTH_FIELDS = ("iapSettings.accessSettings.oauthSettings.clientId,"
                "iapSettings.accessSettings.oauthSettings.clientSecret")
# Service annotations that mark a stopped service: manual scaling with 0 instances.
SCALING_MODE = "run.googleapis.com/scalingMode"
MANUAL_COUNT = "run.googleapis.com/manualInstanceCount"
APP_CONTAINER = "app"
# The startup probe asks web.health_path every 5 s for up to 90 s.
PROBE = "periodSeconds=5,timeoutSeconds=5,failureThreshold=18"
# A service account ID has 6 to 30 characters.
SA_ID_MAX = 30
SA_DISPLAY_NAME = gc.WEB_DISPLAY_NAME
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


def read_urls(app: dict, bucket: str) -> dict[str, str]:
    return {other: gc.store_url(bucket, other) for other in app["storage_read"]}


def iap_members(app: dict) -> list[str]:
    auth = app["auth"]
    return ([f"domain:{domain}" for domain in auth.get("allowed_domains") or []]
            + [f"group:{group}" for group in auth.get("allowed_groups") or []]
            + [f"user:{user}" for user in auth.get("allowed_users") or []])


def iap_policy_members(project: str, number: str, region: str, service: str) -> list[str]:
    policy = gc.rest_json(
        f"{IAP}/projects/{number}/iap_web/cloud_run-{region}/services/{service}:getIamPolicy",
        lambda: gc.describe_json("iap", "web", "get-iam-policy", "--resource-type=cloud-run",
                                 "--service", service, "--region", region, "--project", project),
        data=json.dumps({"options": {"requestedPolicyVersion": 3}}).encode())
    return [member for binding in (policy or {}).get("bindings") or []
            if binding.get("role") == IAP_ROLE for member in binding.get("members") or []]


def iap_changes(current: list[str], wanted: list[str]) -> tuple[list[str], list[str]]:
    """(members to add, members to remove). pdt removes only the domain:, group:, and user:
    members it could have made; a serviceAccount: someone added by hand stays."""
    add = [member for member in wanted if member not in current]
    remove = [member for member in current
              if member not in wanted and member.split(":", 1)[0] in ("domain", "group", "user")]
    return add, remove


# web.domain is a Cloud Run domain mapping: Google routes the host name to the service, behind
# the same IAP, and issues its certificate once the host name's DNS record points at Google.
# Domain mappings are a Preview feature that gcloud reaches only through its beta component, so
# pdt calls the Cloud Run Admin API itself.
RUN_V1 = "https://run.googleapis.com/v1"
LAUNCH_STAGE = "run.googleapis.com/launch-stage"
SEARCH_CONSOLE = "https://search.google.com/search-console/welcome"
# Seconds between reads of a new mapping until Google names its DNS records: about a minute.
MAPPING_WAITS = (2, 3, 5, 5, 10, 10, 15, 15)


def mappings_url(project: str, region: str, domain: str = "") -> str:
    base = f"{RUN_V1}/projects/{project}/locations/{region}/domainmappings"
    return f"{base}/{domain}" if domain else base


def domain_api(url: str, what: str, body: dict | None = None, method: str | None = None):
    """The answer of the Cloud Run Admin API, or None when it answers 404. gcloud has no
    fallback for domain mappings outside its beta component, so a failure stops the command
    with Google's reason."""
    try:
        return gc.api_json(url, None if body is None else json.dumps(body).encode(), method)
    except gc.ApiReadError as exc:
        gc.main_thread_only()
        reason = exc.message or (f"HTTP {exc.status}" if exc.status else "no answer")
        fail(f"{what} failed: {console.escape(reason)}")


def domain_mapping(project: str, region: str, domain: str) -> dict | None:
    return domain_api(mappings_url(project, region, domain),
                      f"reading domain mapping {console.value(domain)}")


def held_mappings(project: str, region: str, service: str) -> list[dict] | None:
    """The domain mappings pdt made for `service`, or None when the API does not answer (a
    region where Cloud Run has no domain mappings may refuse the read)."""
    try:
        found = gc.api_json(mappings_url(project, region)) or {}
    except gc.ApiReadError:
        return None
    return [item for item in found.get("items") or []
            if gc.managed_by_pdt(item) and (item.get("spec") or {}).get("routeName") == service]


def mapping_name(mapping: dict) -> str:
    return (mapping.get("metadata") or {}).get("name") or ""


def authorized_domains(project: str, region: str) -> list[str]:
    """The domains the signed-in account has verified with Google (in Search Console)."""
    domains, page = [], ""
    while True:
        answer = domain_api(f"{RUN_V1}/projects/{project}/locations/{region}/authorizeddomains"
                            f"?pageToken={page}", "reading the domains you verified with Google"
                            ) or {}
        domains += [item["id"] for item in answer.get("domains") or [] if item.get("id")]
        page = answer.get("nextPageToken")
        if not page:
            return domains


def verified(domain: str, domains: list[str]) -> bool:
    """Whether `domain` is one of `domains`, or a name under one of them."""
    return any(domain == item or domain.endswith(f".{item}") for item in domains)


def parent_domain(domain: str) -> str:
    """The domain to verify for `domain`: its last two labels, such as example.com."""
    return ".".join(domain.split(".")[-2:])


def verify_steps(domain: str) -> str:
    return (f"Google maps {domain} to the app only for a Google account that has verified that it "
            f"owns {parent_domain(domain)} (or {domain} itself): in {SEARCH_CONSOLE}, signed in "
            f"as the account that deploys, add the domain property {parent_domain(domain)}, add "
            "the TXT record it shows at your DNS host, and click Verify; or have an owner of the "
            "property add that account as an owner")


def verify_domain(domain: str, project: str, region: str, interactive: bool) -> None:
    """Have the deployer verify the domain in Search Console when the account has not: Google
    has no API that does it. Stops the deploy when no one can be asked or it stays unverified."""
    if not interactive:
        fail(f"web.domain: {console.value(domain)} is not verified for the Google account that "
             f"deploys; {console.escape(verify_steps(domain))}, then deploy again")
    root = parent_domain(domain)
    console.heading(f"Verify that you own {console.value(root)} (once per domain)")
    console.say(f"Google serves the app at {console.value(domain)} only for a Google account that "
                "has proved it owns the domain. That takes a few minutes in Google Search "
                "Console. pdt waits here while you do it.")
    console.link("   Open", SEARCH_CONSOLE)
    console.bullet("Sign in with the Google account that pdt deploys with.", indent=3)
    console.bullet(f"Under {console.value('Domain')}, enter {console.value(root)} and click "
                   f"{console.value('Continue')}.", indent=3)
    console.bullet("Add the TXT record it shows at your DNS host, then click "
                   f"{console.value('Verify')}. DNS can take a few minutes to show the record.",
                   indent=3)
    try:
        if console.confirm("Open Search Console in your browser now?", default=True):
            webbrowser.open(SEARCH_CONSOLE)
        while True:
            console.read("Press Enter once Search Console says you own the domain: ")
            if verified(domain, authorized_domains(project, region)):
                console.done(f"Google lists {console.value(root)} as yours.")
                return
            console.warn(f"Google does not list {console.value(domain)} for this account yet")
            if not console.confirm("Check again?", default=True):
                break
    except EOFError:
        pass
    fail(f"web.domain: {console.value(domain)} is not verified for the Google account that "
         f"deploys; {console.escape(verify_steps(domain))}, then deploy again")


def mapping_body(project: str, domain: str, service: str) -> dict:
    return {"apiVersion": "domains.cloudrun.com/v1", "kind": "DomainMapping",
            "metadata": {"name": domain, "namespace": project, "labels": {"managed-by": "pdt"},
                         "annotations": {LAUNCH_STAGE: "BETA"}},
            "spec": {"routeName": service, "certificateMode": "AUTOMATIC"}}


def condition(mapping: dict | None, kind: str) -> dict:
    return next((item for item in ((mapping or {}).get("status") or {}).get("conditions") or []
                 if item.get("type") == kind), {})


def mapping_ready(mapping: dict | None) -> bool:
    """Whether the domain serves the app: its DNS points at Google and the certificate is on."""
    return condition(mapping, "Ready").get("status") == "True"


def mapping_records(mapping: dict | None) -> list[dict]:
    return ((mapping or {}).get("status") or {}).get("resourceRecords") or []


def create_mapping(project: str, region: str, domain: str, service: str) -> dict:
    """Maps `domain` to `service` and waits until Google names the DNS records it needs."""
    console.step(f"mapping {console.value(domain)} to {console.value(service)}")
    domain_api(mappings_url(project, region), f"mapping {console.value(domain)}",
               mapping_body(project, domain, service))
    mapping = None
    with console.wait_on(console.value(domain), "", "waiting: Google to name the DNS records of "
                         f"{console.value(domain)}"):
        for seconds in (*MAPPING_WAITS, None):
            mapping = domain_mapping(project, region, domain)
            ready = condition(mapping, "Ready")
            if ready.get("status") == "False":
                # A refused mapping stays as an object that serves nothing; the next deploy
                # would take it for a working one.
                domain_api(mappings_url(project, region, domain),
                           f"removing domain mapping {console.value(domain)}", method="DELETE")
                fail(f"Google did not map {console.value(domain)}: "
                     f"{console.escape(ready.get('message') or ready.get('reason') or '')}")
            if mapping_records(mapping) or seconds is None:
                return mapping or {}
            time.sleep(seconds)


def delete_mapping(project: str, region: str, domain: str) -> None:
    console.step(f"removing domain mapping {console.value(domain)}")
    domain_api(mappings_url(project, region, domain),
               f"removing domain mapping {console.value(domain)}", method="DELETE")


# pdt asks public DNS what a domain points at, through Google Public DNS over HTTPS: that is
# the view Google's certificate authority gets, not this computer's cache, and it needs no DNS
# package. It is a plain HTTPS read with no token.
PUBLIC_DNS = "https://dns.google/resolve"
DNS_TYPES = {"A": 1, "AAAA": 28, "CNAME": 5, "CAA": 257}
# The certificate authorities Google may issue a domain mapping's certificate from; a CAA record
# set that names neither stops the certificate.
GOOGLE_CAS = ("pki.goog", "letsencrypt.org")


def dns_name(value: str) -> str:
    return value.strip().rstrip(".").lower()


def dns_answers(name: str, kind: str) -> list[str] | None:
    """The values of the `kind` records public DNS holds for `name`, lower case and without a
    trailing dot: [] when there are none, None when public DNS did not answer. An A or AAAA
    answer for a name that is a CNAME holds the CNAME too, as `CNAME <target>` first."""
    request = urllib.request.Request(
        f"{PUBLIC_DNS}?{urllib.parse.urlencode({'name': name, 'type': kind})}",
        headers={"Accept": "application/dns-json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            answer = json.load(response)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    # 0 is NOERROR and 3 is NXDOMAIN, a name with no records at all.
    if not isinstance(answer, dict) or answer.get("Status") not in (0, 3):
        return None
    chain = [item for item in answer.get("Answer") or [] if isinstance(item, dict)]
    aliases = [f"CNAME {dns_name(str(item.get('data') or ''))}" for item in chain
               if kind != "CNAME" and item.get("type") == DNS_TYPES["CNAME"]
               and dns_name(str(item.get("name") or "")) == dns_name(name)]
    return aliases + [dns_name(str(item.get("data") or "")) for item in chain
                      if item.get("type") == DNS_TYPES[kind]]


def caa_issuers(domain: str) -> list[str] | None:
    """The certificate authorities the CAA records nearest `domain` allow, from the domain up to
    its parent of two labels; [] when none of them has CAA records (any authority may issue),
    None when public DNS did not answer."""
    labels = domain.split(".")
    for start in range(len(labels) - 1):
        found = dns_answers(".".join(labels[start:]), "CAA")
        if found is None:
            return None
        if found:
            # A record reads `0 issue "pki.goog; ..."`. Only issue tags restrict a name that is
            # not a wildcard, and a set with none restricts nothing (RFC 8659); `issue ";"`
            # allows no authority.
            return [dns_name(parts[2].strip('"').split(";")[0]) or "no authority" for parts in
                    (record.split(None, 2) for record in found)
                    if len(parts) == 3 and parts[1] == "issue"]
    return []


def dns_problems(domain: str, records: list[dict]) -> list[str] | None:
    """What keeps public DNS from sending `domain` to Google as `records` ask, and from letting
    Google issue its certificate: [] when nothing does, None when public DNS did not answer."""
    problems = []
    for kind in sorted({str(record.get("type") or "") for record in records} & set(DNS_TYPES)):
        wanted = sorted({dns_name(str(record.get("rrdata") or "")) for record in records
                         if record.get("type") == kind})
        found = dns_answers(domain, kind)
        if found is None:
            return None
        addresses = []
        if kind == "CNAME" and not found:
            # One Google Public DNS server may know a new CNAME before another; the A answer
            # shows it too.
            addresses = dns_answers(domain, "A") or []
            found = [item.removeprefix("CNAME ") for item in addresses if item.startswith("CNAME ")]
            addresses = [item for item in addresses if not item.startswith("CNAME ")]
        else:
            found = [item for item in found if not item.startswith("CNAME ")]
        if sorted(set(found)) == wanted:
            continue
        if kind == "CNAME" and found:
            problems.append(f"{domain} is a CNAME to {found[0]}, not to {wanted[0]}")
        elif kind == "CNAME":
            if addresses:
                problems.append(f"{domain} has A records ({', '.join(addresses)}), not a CNAME to "
                                f"{wanted[0]}. If your DNS host proxies the name (as "
                                "Cloudflare's orange cloud does), turn the proxy off")
            else:
                problems.append(f"{domain} has no CNAME record yet")
        else:
            problems.append(f"{domain} has the {kind} records "
                            f"{', '.join(found) if found else 'none'}; it needs exactly "
                            f"{', '.join(wanted)}")
    issuers = caa_issuers(domain)
    if issuers and not set(issuers) & set(GOOGLE_CAS):
        problems.append(f"the CAA records of {domain} allow only {', '.join(issuers)} to issue "
                        f"its certificate; add a CAA record {' or '.join(GOOGLE_CAS)} as well, "
                        "such as 0 issue \"pki.goog\"")
    return problems


# How long an interactive deploy waits for Google's certificate, and how often it asks.
CERTIFICATE_WAIT_SECONDS = 30 * 60
CERTIFICATE_POLL_SECONDS = 15
# Where Identity-Aware Proxy sends a visitor with no sign-in.
GOOGLE_SIGN_IN = "accounts.google.com"


@dataclass(frozen=True)
class Domain:
    """A custom domain of a deploy, and what showing its state needs."""

    name: str
    project: str
    region: str
    # The app's run.app address, which works while the domain does not yet.
    service_address: str
    app_name: str
    interactive: bool

    @property
    def url(self) -> str:
        return f"https://{self.name}/"

    @property
    def page(self) -> str:
        """Cloud Run's custom domains page, where Google shows each mapping's DNS and
        certificate as it checks them."""
        return f"https://console.cloud.google.com/run/domains?project={self.project}"

    def show_page(self) -> None:
        console.link("Google's progress", self.page)

    def again(self) -> str:
        return (f"Run {console.value(f'pdt deploy {self.app_name}')} again to check it; it "
                "changes nothing while the app is unchanged")


def certificate_state(mapping: dict) -> str:
    """Google's own words for where the domain's certificate stands."""
    certificate = condition(mapping, "CertificateProvisioned")
    if certificate.get("status") == "True":
        return "issued"
    message = (certificate.get("message") or condition(mapping, "Ready").get("message")
               or "Google has not started it yet")
    return f"not issued yet. Google says: {message}"


def https_answer(domain: str) -> tuple[str, str]:
    """How https://<domain>/ answers a visitor with no sign-in: ("sign-in", where) when it sends
    the visitor to Google's sign-in, ("open", status) when anything else answers, and
    ("none", why) when nothing does, as before the certificate is on."""
    connection = http.client.HTTPSConnection(domain, timeout=15)
    try:
        connection.request("GET", "/", headers={"User-Agent": "pdt"})
        response = connection.getresponse()
        location = response.getheader("Location") or ""
    except (OSError, http.client.HTTPException) as exc:
        return "none", str(exc) or type(exc).__name__
    finally:
        connection.close()
    if (300 <= response.status < 400
            and urllib.parse.urlsplit(location).hostname == GOOGLE_SIGN_IN):
        return "sign-in", location
    return "open", f"HTTP {response.status}"


def report_live(domain: Domain) -> None:
    """Visit the domain as a stranger would: it must answer, and send the visitor to sign in."""
    with console.waiting(f"checking: {console.value(domain.url)}"):
        kind, detail = https_answer(domain.name)
    if kind == "sign-in":
        console.done(f"{console.value(domain.url)} is live: it sends a visitor who is not "
                     "signed in to Google's sign-in, as Identity-Aware Proxy does.")
    elif kind == "open":
        console.warn(f"{console.value(domain.url)} answered {console.escape(detail)} to a visitor "
                     "who is not signed in, where Identity-Aware Proxy sends them to Google's "
                     "sign-in; check the service's IAP setting in the Cloud console")
    else:
        console.note(f"Google says {console.value(domain.name)} is ready, but "
                     f"{console.value(domain.url)} does not answer yet "
                     f"({console.escape(detail)}); it can take a few more minutes. "
                     f"{domain.again()}")


def wait_for_certificate(domain: Domain) -> None:
    """Ask Google every CERTIFICATE_POLL_SECONDS until the domain serves the app, for up to
    CERTIFICATE_WAIT_SECONDS. Ctrl+C stops the wait and not the deploy, which is done."""
    deadline = time.monotonic() + CERTIFICATE_WAIT_SECONDS
    mapping = None
    try:
        with console.waiting(f"waiting: Google's certificate for {console.value(domain.name)} "
                             "(Ctrl+C stops waiting; the deploy is done)"):
            while time.monotonic() < deadline:
                time.sleep(CERTIFICATE_POLL_SECONDS)
                try:
                    mapping = gc.api_json(mappings_url(domain.project, domain.region, domain.name))
                except gc.ApiReadError:
                    continue
                if mapping_ready(mapping):
                    break
    except KeyboardInterrupt:
        console.say()
        console.note(f"Stopped waiting. Google goes on issuing the certificate. {domain.again()}")
        domain.show_page()
        return
    if mapping_ready(mapping):
        console.done(f"Certificate: issued for {console.value(domain.name)}.")
        report_live(domain)
        return
    console.note(f"Google has not issued the certificate for {console.value(domain.name)} in "
                 f"{console.value(CERTIFICATE_WAIT_SECONDS // 60)} minutes; it can take up to 24 hours. "
                 f"{domain.again()}")
    domain.show_page()


def show_domain(domain: Domain, mapping: dict) -> None:
    """Where the custom domain stands, step by step: Google's DNS records, public DNS, Google's
    certificate, and the live address. An interactive deploy offers to wait for the
    certificate."""
    if mapping_ready(mapping):
        report_live(domain)
        return
    records = mapping_records(mapping)
    if not records:
        console.note(f"Google has not named the DNS records for {console.value(domain.name)} "
                     f"yet. {domain.again()}")
        return
    with console.waiting(f"checking: the public DNS of {console.value(domain.name)}"):
        problems = dns_problems(domain.name, records)
    wanted = ", ".join(f"{record.get('type')} {record.get('rrdata')}" for record in records)
    if problems == []:
        console.done(f"DNS: set up properly. Public DNS sends {console.value(domain.name)} to "
                     f"Google ({console.value(wanted)}).")
        console.say(f"Certificate: {console.escape(certificate_state(mapping))}")
        domain.show_page()
        console.say(f"Google usually issues it within 15 minutes, and at most in 24 hours. Until "
                    f"then the app is at {console.value(domain.service_address)}")
        try:
            wait = domain.interactive and console.confirm(
                "Wait here for Google's certificate?", default=True)
        except EOFError:
            wait = False
        if wait:
            wait_for_certificate(domain)
        else:
            console.note(domain.again())
        return
    if problems is None:
        console.note(f"pdt could not ask public DNS ({console.value(PUBLIC_DNS)}) about "
                     f"{console.value(domain.name)}")
    for problem in problems or []:
        console.warn(f"DNS: {console.escape(problem)}")
    domain.show_page()
    console.heading(f"Add {'this DNS record' if len(records) == 1 else 'these DNS records'} "
                    f"for {console.value(domain.name)} at your DNS host:")
    for record in records:
        console.bullet(f"{console.value(record.get('type') or '')} record, name "
                       f"{console.value(record.get('name') or '@')}, value "
                       f"{console.value(record.get('rrdata') or '')}")
    console.note(f"Once public DNS has the record, Google issues the certificate for "
                 f"{console.value(domain.name)}, usually within 15 minutes and at most in 24 "
                 f"hours. Until then the app is at {console.value(domain.service_address)}. "
                 f"{domain.again()}")


def domain_status(domain: Domain) -> None:
    """show_domain for a deploy that changed nothing, so deploying again checks the domain."""
    try:
        mapping = gc.api_json(mappings_url(domain.project, domain.region, domain.name))
    except gc.ApiReadError:
        return
    if mapping is not None:
        show_domain(domain, mapping)


@dataclass(frozen=True)
class OAuthClient:
    """The deployer's own OAuth client for IAP: id from platform.oauth_client_id (or .env),
    secret from .env."""
    id: str
    secret: str = field(repr=False)

    def fingerprint(self) -> str:
        """What the deploy label holds of the client: its id and a PBKDF2 of its secret, so a
        new secret deploys again, and a label read by anyone shows no guessable secret."""
        return self.id + ":" + hashlib.pbkdf2_hmac(
            "sha256", self.secret.encode(), self.id.encode(), SECRET_HASH_ITERATIONS).hex()[:32]


def save_oauth_secret(secret: str) -> Path:
    """Write PDT_GOOGLE_OAUTH_CLIENT_SECRET to the project's .env (0600) and os.environ."""
    env_file = config.find_project() / ".env"
    private_file(env_file)
    set_key(str(env_file), ENV_OAUTH_CLIENT_SECRET, secret, quote_mode="never")
    os.environ[ENV_OAUTH_CLIENT_SECRET] = secret
    console.done(f"Saved {console.value(ENV_OAUTH_CLIENT_SECRET)} to "
                 f"{console.value(config.shown_path(env_file))}.")
    return env_file


def oauth_client(app: dict | None = None, interactive: bool = False) -> OAuthClient | None:
    """The client named by platform.oauth_client_id (or PDT_GOOGLE_OAUTH_CLIENT_ID) and
    PDT_GOOGLE_OAUTH_CLIENT_SECRET, or None when neither is set. One without the other stops
    the deploy unless interactive supplies the missing secret."""
    client_id = (web_app.oauth_client_id(app) if app is not None
                 else os.environ.get(ENV_OAUTH_CLIENT_ID, "").strip())
    secret = os.environ.get(ENV_OAUTH_CLIENT_SECRET, "").strip()
    if not client_id and not secret:
        return None
    if client_id and not secret:
        if interactive:
            console.note(f"OAuth client {console.value(client_id)} is configured, but "
                         f"{console.value(ENV_OAUTH_CLIENT_SECRET)} is not set in .env.")
            try:
                secret = console.secret(
                    f"Paste {ENV_OAUTH_CLIENT_SECRET} (or press Enter to cancel): ")
            except EOFError:
                secret = ""
            if secret:
                save_oauth_secret(secret)
                return OAuthClient(client_id, secret)
        fail(f"{console.value(ENV_OAUTH_CLIENT_SECRET)} is not set; put the secret for "
             f"{console.value(client_id)} in .env as {console.value(ENV_OAUTH_CLIENT_SECRET)}, "
             f"or remove {console.value('platform.oauth_client_id')} and "
             f"{console.value(ENV_OAUTH_CLIENT_ID)} to use the Google-managed client")
    if secret and not client_id:
        fail(f"{console.value('platform.oauth_client_id')} is not set in "
             f"{console.value(config.PROJECT_FILE)} (and {console.value(ENV_OAUTH_CLIENT_ID)} "
             f"is not set in .env); set one of them alongside "
             f"{console.value(ENV_OAUTH_CLIENT_SECRET)}, or remove "
             f"{console.value(ENV_OAUTH_CLIENT_SECRET)} to use the Google-managed client")
    return OAuthClient(client_id, secret)


def auth_platform_url(project: str, page: str) -> str:
    """A page of Google Auth Platform in the Cloud console for this project."""
    return f"https://console.cloud.google.com/auth/{page}?project={project}"


CLIENT_ID_END = ".apps.googleusercontent.com"


def setup_oauth_client(app: dict, project: str) -> OAuthClient | None:
    """Guide the deployer through creating an External OAuth client once in the Cloud console,
    then save oauth_client_id in pdt.yml and PDT_GOOGLE_OAUTH_CLIENT_SECRET in .env.

    Google makes the client ID only when the client is saved, and the redirect URI that
    Identity-Aware Proxy needs holds that ID, so it is added in a last step. Each URI to paste
    is on a line of its own, with nothing after it, so it copies whole."""
    name = app["name"]
    overview = auth_platform_url(project, "overview")
    console.heading("Set up your own Google OAuth client (once per Google Cloud project)")
    console.say("Google has no API that makes this client, so it takes a few minutes in the "
                "Cloud console. pdt waits here while you do it.")
    console.say()
    console.heading("1. Set up Google Auth Platform")
    console.link("   Open", overview)
    console.bullet(f"If it shows {console.value('Get started')}, click it and fill in an app "
                   "name (visitors see it on Google's sign-in page) and a support email, "
                   f"choose the audience {console.value('External')}, add a contact email, "
                   f"and click {console.value('Create')}.", indent=3)
    console.say()
    console.heading("2. Let accounts from outside the organization sign in")
    console.link("   Open", auth_platform_url(project, "audience"))
    console.bullet(f"The user type must be {console.value('External')}. Under "
                   f"{console.value('Publishing status')}, click {console.value('Publish app')} "
                   "and confirm. While the app is in testing, only the test users it lists "
                   "can sign in.", indent=3)
    console.say()
    console.heading("3. Create the client")
    console.link("   Open", auth_platform_url(project, "clients/create"))
    console.bullet(f"Application type: {console.value('Web application')}", indent=3)
    console.bullet("Name: anything; visitors do not see it", indent=3)
    console.bullet("Authorized JavaScript origins: leave empty", indent=3)
    console.bullet(f"Authorized redirect URIs: click {console.value('Add URI')} and paste this "
                   f"(it signs you in during {console.value(f'pdt run {name}')}):", indent=3)
    console.command(local_signin.redirect_uri(web_app.port(app)), indent=5)
    console.bullet(f"Click {console.value('Create')}.", indent=3)
    console.say()
    try:
        if console.confirm("Open step 1 in your browser now?", default=True):
            webbrowser.open(overview)
        console.say()
        console.heading("4. Copy the client ID and secret from the dialog Google shows")
        while True:
            client_id = console.ask("OAuth client ID").strip()
            if not client_id or client_id.endswith(CLIENT_ID_END):
                break
            console.warn(f"a client ID ends in {console.value(CLIENT_ID_END)}; copy the "
                         f"{console.value('Client ID')}, not the client's name")
        if not client_id:
            return None
        while True:
            secret = console.secret("OAuth client secret: ")
            if not secret:
                return None
            try:
                wrong = google_oauth.secret_error(client_id, secret,
                                                  local_signin.redirect_uri(web_app.port(app)))
            except google_oauth.Unknown:
                wrong = ""  # the deploy checks the client again
            if wrong == "":
                break
            console.warn(f"Google refused that client ID and secret ({console.value(wrong)}); "
                         f"copy the {console.value('Client secret')} of this client again")
        console.say()
        console.heading("5. Add the redirect URI for the deployed app")
        console.link("   Open", auth_platform_url(project, f"clients/{client_id}"))
        console.bullet(f"(or {console.value('Clients')}, then the client's name)", indent=3)
        console.bullet(f"Under {console.value('Authorized redirect URIs')}, click "
                       f"{console.value('Add URI')}, paste this, and click "
                       f"{console.value('Save')}:", indent=3)
        console.command(oauth_redirect(client_id), indent=5)
        wait_for_redirect(client_id, oauth_redirect(client_id))
    except EOFError:
        return None
    save_oauth_secret(secret)
    config.save_platform_key(app, "oauth_client_id", client_id)
    app["platform"]["oauth_client_id"] = client_id
    return OAuthClient(client_id, secret)


def wait_for_redirect(client_id: str, uri: str) -> None:
    """Ask Google, after each Enter, whether the client lists `uri` yet: Google can take a few
    minutes to use a new redirect URI. EOFError ends it, as any prompt does."""
    while True:
        console.read("Press Enter once you have saved it: ")
        try:
            error = google_oauth.redirect_error(client_id, uri)
        except google_oauth.Unknown as e:
            console.note(f"pdt could not ask Google whether the client lists it: "
                         f"{console.escape(str(e))}")
            return
        if error == "":
            console.done("Google lists the redirect URI on the client.")
            return
        console.warn(f"Google does not list it on the client yet ({console.value(error)}); "
                     "after Save, Google can take a few minutes to use it")
        if not console.confirm("Check again?", default=True):
            console.warn(f"until it does, visitors to the deployed app see Google's "
                         f"{console.value('redirect_uri_mismatch')} error; it needs no deploy")
            return


def check_client(app: dict, client: OAuthClient) -> None:
    """Stop the deploy when Google does not know the client or its secret, and warn when the
    client does not list the redirect URIs (IAP's first, then `pdt run`'s)."""
    uris = [oauth_redirect(client.id), local_signin.redirect_uri(web_app.port(app))]
    found, unknown = google_oauth.problems(client.id, client.secret, uris)
    for problem in found:
        if problem.kind != "redirect":
            fail(f"OAuth client: {console.escape(problem.text)}")
        if problem.uri == uris[0]:
            console.warn(f"OAuth client: {console.escape(problem.text)}; until then visitors "
                         f"see Google's {console.value('redirect_uri_mismatch')} error")
        else:
            console.note(f"OAuth client: {console.escape(problem.text)}, to sign in during "
                         f"{console.value('pdt run ' + app['name'])}")
    if unknown:
        console.note(f"pdt could not check the OAuth client with Google: "
                     f"{console.escape(unknown)}")


def oauth_client_steps(project: str) -> str:
    """How a person makes the OAuth client: Google has no API that creates one."""
    return ("to let in accounts from outside the project's organization, make your own OAuth "
            f"client once: (1) in {auth_platform_url(project, 'overview')} set up Google Auth "
            "Platform with the audience External; (2) in "
            f"{auth_platform_url(project, 'audience')} click Publish app; (3) in "
            f"{auth_platform_url(project, 'clients/create')} create a Web application client; "
            "(4) open the client again, add the authorized redirect URI "
            f"{OAUTH_REDIRECT} with the whole client ID in place of <client id>, and save; "
            "(5) put the client ID in pdt.yml as platform.oauth_client_id (or in .env as "
            f"{ENV_OAUTH_CLIENT_ID}) and its secret in .env as {ENV_OAUTH_CLIENT_SECRET}, and "
            "deploy again. Running `pdt deploy` at a terminal walks you through these steps")


def iap_settings_name(project: str, region: str, service: str) -> str:
    return f"projects/{project}/iap_web/cloud_run-{region}/services/{service}"


def current_oauth(project: str, region: str, service: str) -> dict:
    """The service's IAP oauthSettings: clientId and clientSecretSha256 when it signs visitors
    in with a client of its own, else neither; empty when the service does not exist yet."""
    settings = gc.rest_json(
        f"{IAP}/{iap_settings_name(project, region, service)}:iapSettings",
        lambda: gc.describe_json("iap", "settings", "get", "--resource-type=cloud-run",
                                 "--service", service, "--region", region, "--project", project))
    return ((settings or {}).get("accessSettings") or {}).get("oauthSettings") or {}


def oauth_needs_setting(current: dict, client: OAuthClient | None) -> bool:
    """Whether the deploy sets `client` on the service: it is not there yet, or its secret
    changed. With no client of your own, the deploy changes nothing, so a client someone set
    by hand stays."""
    if client is None:
        return False
    if current.get("clientId") != client.id:
        return True
    digest = hashlib.sha256(client.secret.encode()).digest()
    held = current.get("clientSecretSha256") or ""
    return held not in (digest.hex(), base64.b64encode(digest).decode())


def write_oauth(project: str, region: str, service: str, client: OAuthClient) -> None:
    """Set `client` on the service's IAP settings. The secret goes only in the body of one
    request to the IAP API, never in a file or a command line, so on a refusal the deploy stops
    and names the role, with no gcloud retry."""
    name = iap_settings_name(project, region, service)
    try:
        answer = gc.api_json(f"{IAP}/{name}:iapSettings?updateMask={OAUTH_FIELDS}", json.dumps(
            {"name": name, "accessSettings": {"oauthSettings": {
                "clientId": client.id, "clientSecret": client.secret}}}).encode(), "PATCH")
    except gc.ApiReadError as exc:
        if exc.status in (401, 403):
            fail(f"setting OAuth client {console.value(client.id)} on "
                 f"{console.value(service)} was refused; the deployer needs the role "
                 f"{console.value(IAP_SETTINGS_ROLE)} on project {console.value(project)}. "
                 "Run the deploy again once it has it")
        # Google's message never needs the secret; take it out should one ever be echoed.
        said = exc.message.replace(client.secret, "***") if client.secret else exc.message
        fail(f"setting OAuth client {console.value(client.id)} on {console.value(service)} failed "
             f"({console.value(f'HTTP {exc.status}' if exc.status else 'no answer')}"
             f"{': ' + console.escape(said) if said else ''}); check that "
             f"{console.value(ENV_OAUTH_CLIENT_ID)} and {console.value(ENV_OAUTH_CLIENT_SECRET)} "
             f"in .env name a Web application client of project {console.value(project)}, "
             "then run the deploy again")
    if answer is None:
        fail(f"setting OAuth client {console.value(client.id)} on {console.value(service)} "
             "failed: Identity-Aware Proxy does not find the service yet. Run the deploy again")


@dataclass
class Organization:
    """The project's organization, as far as the deployer may read it."""
    primary: str  # "" for a project with no organization
    domains: set[str]  # lower case: the primary domain and every other domain pdt found
    complete: bool  # the Directory API listed every domain of the Workspace account


def organization(project: str) -> Organization | None:
    """The project's organization, or None when the deployer may not read it."""
    def ancestors() -> dict | None:
        found = gc.describe_json("projects", "get-ancestors", project)
        return None if found is None else {"ancestor": [{"resourceId": item} for item in found]}

    ancestry = gc.rest_json(f"{RESOURCE_MANAGER}/projects/{project}:getAncestry", ancestors,
                            data=b"{}")
    if ancestry is None:
        return None
    org = next((item["resourceId"].get("id") for item in ancestry.get("ancestor") or []
                if (item.get("resourceId") or {}).get("type") == "organization"), None)
    if org is None:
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
    users = [user for user in app["auth"].get("allowed_users") or []
             if user.rpartition("@")[2].lower() not in org.domains]
    # A group is a caution, not a stop: a group of another domain may still hold accounts of
    # the organization, and those can sign in.
    groups = [group for group in app["auth"].get("allowed_groups") or []
              if group.rpartition("@")[2].lower() not in org.domains]
    if org.complete:
        return ([f"{other} is not a domain of the project's organization ({org.primary}), so its "
                 f"accounts cannot sign in" for other in others]
                + [f"{user} is not an account of the project's organization ({org.primary}), so "
                   "it cannot sign in" for user in users],
                [f"{group} is not a group of the project's organization ({org.primary}), so its "
                 f"members from outside that organization cannot sign in" for group in groups])
    return [], ([f"{other} is not the organization's primary domain ({org.primary}), and pdt may "
                 f"not list its other domains; if {other} is not one of them, its accounts cannot "
                 "sign in" for other in others]
                + [f"{user} is not in the organization's primary domain ({org.primary}), and pdt "
                   "may not list its other domains; if its domain is not one of them, it cannot "
                   "sign in" for user in users]
                + [f"{group} is not a group of the organization's primary domain ({org.primary}), "
                   "and pdt may not list its other domains; its members from outside the "
                   "organization cannot sign in" for group in groups])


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
                fingerprint: str, sid: str | None, store_url: str | None, bucket: str) -> list[str]:
    """The `gcloud run deploy` arguments for the service and its one container."""
    service = service_name(app["name"])
    port = str(web_app.port(app))
    size = web_app.service(app, "google-cloud")
    args = ["run", "deploy", service, "--region", region, "--project", project,
            "--service-account", sa, "--platform", "managed", "--execution-environment", "gen2",
            "--ingress", "all", "--scaling", "0" if app["pause"] else "auto",
            "--min-instances", str(size.min_instances),
            "--max-instances", str(size.max_instances),
            "--concurrency", str(size.concurrency), "--timeout", str(size.timeout),
            "--labels", f"managed-by=pdt,{BUILD_TAG}={fingerprint}",
            "--no-allow-unauthenticated", "--iap",
            "--image", image, "--port", port, "--cpu", size.size.cpu_text(),
            "--memory", f"{size.size.memory_mib}Mi",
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
    if app["permissions_start"]:
        env.append(("PDT_START_TARGETS", json.dumps(
            gc.start_targets(project, region, app["permissions_start"]), sort_keys=True)))
    if sid:
        env.append(("PDT_ENV_SECRET_RESOURCE", f"projects/{project}/secrets/{sid}"))
    if store_url:
        env.append(("PDT_STORAGE_URL", store_url))
    args += ["--set-env-vars", gc.env_flag(env)]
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

    service = web_app.service(app, "google-cloud")
    vcpu, gib = float(service.size.cpu), service.size.memory_mib / 1024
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
                if service.min_instances:
                    idle = service.min_instances * MONTH_SECONDS * (
                        vcpu * price("Cloud Run", MIN_CPU_SKU, in_currency)
                        + gib * price("Cloud Run", MIN_MEMORY_SKU, in_currency))
            except Exception as exc:  # the billing catalog is a nicety; the deploy goes on
                detail = gc.billing_detail(exc)
                continue
            items = [(f"Cloud Run: {seconds / 60:,.0f} min a month ({source})",
                      seconds * (vcpu * cpu + gib * memory))]
            if service.min_instances:
                items.append((f"{service.min_instances} idle instance(s) kept running", idle))
            items.append((f"Requests: {requests:,.0f} a month (2 million free)",
                          max(0.0, requests - FREE_REQUESTS) * request))
            items.append(("Identity-Aware Proxy", 0.0))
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
    gate = web_app.gate(app, "google-cloud")
    interactive = not plan_only and not assume_yes and gc.can_ask()
    domain = web_app.domain(app)
    client = oauth_client(app, interactive=interactive) if gate else None
    if client:
        check_client(app, client)
    settings = {"project": project, "region": region, "repo": repo}
    if client:
        settings["oauth_client"] = client.fingerprint()
    target = target_labels(app, "linux/amd64", values, settings)
    if skip_unchanged(app, gc.deployed_labels("services", service, region, project), target,
                      plan_only):
        if domain and not plan_only:
            domain_status(Domain(domain, project, region,
                                 service_url(name, project_number(project), region), name,
                                 interactive))
        return 0
    cloud = build_in_cloud(app, "Cloud Build", "linux/amd64")
    apis = (*APIS, *((IAP_API, RESOURCE_MANAGER_API) if gate else ()), *((gc.CLOUD_BUILD_API,) if cloud else ()))
    gc.ensure_apis(project, assume_yes, apis)
    held_oauth = current_oauth(project, region, service) if gate else {}
    kept = "" if client else held_oauth.get("clientId", "")
    if kept:
        console.note(f"{console.value(service)} signs visitors in with OAuth client "
                     f"{console.value(kept)}, which pdt.yml and .env do not name; pdt leaves it "
                     f"in place. Put its id in pdt.yml as "
                     f"{console.value('platform.oauth_client_id')} (or in .env as "
                     f"{console.value(ENV_OAUTH_CLIENT_ID)}) and its secret in .env as "
                     f"{console.value(ENV_OAUTH_CLIENT_SECRET)} so each deploy sets it")
    # With a client of your own, IAP signs in any Google account and IAM alone decides who
    # enters, so the organization does not matter.
    if gate and client is None and not kept:
        if web_app.external_accounts(app):
            if interactive:
                client = setup_oauth_client(app, project)
            if client is None:
                fail(f"web.auth.external_accounts: {console.escape(oauth_client_steps(project))}")
            settings["oauth_client"] = client.fingerprint()
            target = target_labels(app, "linux/amd64", values, settings)
        else:
            stops, cautions = audience_problems(app, organization(project))
            if (stops or cautions) and interactive:
                for problem in stops + cautions:
                    console.warn(f"web.auth: {console.escape(problem)}")
                try:
                    configure = console.confirm("Set up your own OAuth client now?")
                except EOFError:
                    configure = False
                if configure:
                    client = setup_oauth_client(app, project)
                    if client is not None:
                        settings["oauth_client"] = client.fingerprint()
                        target = target_labels(app, "linux/amd64", values, settings)
                if client is None:
                    if stops:
                        fail("web.auth: " + "; ".join(console.escape(problem) for problem in stops)
                             + "; " + console.escape(oauth_client_steps(project)))
                    console.note(console.escape(oauth_client_steps(project)))
            else:
                if stops:
                    fail("web.auth: " + "; ".join(console.escape(problem) for problem in stops)
                         + "; " + console.escape(oauth_client_steps(project)))
                for caution in cautions:
                    console.warn(f"web.auth: {console.escape(caution)}")
                if cautions:
                    console.note(console.escape(oauth_client_steps(project)))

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
        starts_read = gc.submit(pool, gc.held_starts, project, region, sa,
                                bool(app["permissions_start"]))
        usage_read = gc.submit(pool, gc.store_usage, project, name) if store else None
        folder_read = (gc.submit(pool, gc.folder_grant_exists, bucket, name, sa)
                       if not app["storage"] else None)
        other_read = gc.submit(pool, gc.other_profile, app, project, region)
        service_read = gc.submit(pool, gc.run_or_none, "services", service, region, project)
        secret_read = gc.submit(pool, gc.secret_or_none, project, sid)
        value_read = gc.submit(pool, gc.secret_value, project, sid) if values else None
        members_read = (gc.submit(pool, iap_policy_members, project, number, region, service)
                        if gate else None)
        mapping_read = (gc.submit(pool, domain_mapping, project, region, domain)
                        if domain else None)
        maps_read = gc.submit(pool, held_mappings, project, region, service)
        domains_read = (gc.submit(pool, authorized_domains, project, region)
                        if domain else None)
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
        start_jobs, held_start = starts_read()
        require_start_jobs(app, [other for other in app["permissions_start"]
                                 if other not in start_jobs],
                           f"Cloud Run job in {region}", plan_only)
        stale_starts = [other for other in held_start if other not in app["permissions_start"]]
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
        set_oauth = gate and oauth_needs_setting(held_oauth, client)

        add_members, remove_members = iap_changes(members, iap_members(app) if gate else [])
        mapping = mapping_read() if domain else None
        held_maps = maps_read()
        new_mapping = bool(domain) and mapping is None
        owned = True
        if new_mapping:
            owned = verified(domain, domains_read())

    if mapping is not None and (not gc.managed_by_pdt(mapping)
                                or (mapping.get("spec") or {}).get("routeName") != service):
        route = (mapping.get("spec") or {}).get("routeName") or "another service"
        fail(f"web.domain: {console.value(domain)} is already mapped to Cloud Run service "
             f"{console.value(route)} in {console.value(region)}"
             + ("" if gc.managed_by_pdt(mapping) else ", which pdt did not map")
             + "; remove that mapping, or choose another domain")
    if held_maps is None:
        console.note(f"pdt could not read the domain mappings of {console.value(region)}; it "
                     "keeps any it made for this app")
    stale_maps = [mapping_name(item) for item in held_maps or [] if mapping_name(item) != domain]
    app_url = f"https://{domain}/" if domain else url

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
    actions += gc.start_plan_lines(sa, app["permissions_start"], stale_starts)
    if stale_folder:
        actions.append(console.Markup(f"remove {console.value(sa)} write access to "
                                      f"{console.value(f'{bucket}/{name}/')}"))
    size = web_app.service(app, "google-cloud")
    actions.append(console.Markup(
        ("update" if service_exists else "create")
        + f" Cloud Run service {console.value(service)}: {console.value(size.size.describe())}, "
        f"{console.value(str(size.min_instances))} to "
        f"{console.value(str(size.max_instances))} instances, "
        f"{console.value(str(size.concurrency))} requests each, "
        f"{console.value(str(size.timeout))} s timeout, port "
        f"{console.value(str(web_app.port(app)))}, health check on "
        f"{console.value(web_app.health_path(app))}"
        + (" (paused)" if app["pause"] else "")))
    if gate:
        actions.append(console.Markup(f"put {console.value(gate)} in front of {console.value(url)}"))
        if set_oauth:
            actions.append(console.Markup(f"sign visitors in with your OAuth client "
                                          f"{console.value(client.id)}"))
        for member in add_members:
            actions.append(console.Markup(f"allow {console.value(member)} to enter"))
        for member in remove_members:
            actions.append(console.Markup(f"no longer allow {console.value(member)} to enter"))
    if new_mapping:
        actions.append(console.Markup(f"serve the app at {console.value(app_url)} too: map "
                                      f"{console.value(domain)} to {console.value(service)} "
                                      "(Cloud Run domain mapping, a Preview feature, no extra "
                                      "cost)"))
    elif domain:
        actions.append(console.Markup(f"use existing domain mapping {console.value(domain)}"))
    for other in stale_maps:
        actions.append(console.Markup(f"remove domain mapping {console.value(other)}"))
    if not owned:
        if plan_only:
            console.warn(f"web.domain: {console.value(domain)} is not verified for the Google "
                         f"account that deploys; the deploy asks you to verify it first")
        else:
            verify_domain(domain, project, region, interactive)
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
                  *(gc.revoke_store_read(bucket, other, sa) for other in stale_reads),
                  *(gc.grant_start(project, region, other, sa)
                    for other in app["permissions_start"]),
                  *(gc.revoke_start(project, region, other, sa) for other in stale_starts)])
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
    console.step(f"deploying Cloud Run service {console.value(service)}")
    if any(c.get("name") == "storage-sync" for c in containers):
        fail(f"Cloud Run service {console.value(service)} still has the storage sidecar of an "
             f"earlier pdt; run {console.value(f'pdt destroy {name}')}, then deploy again")
    args = deploy_args(app, project, region, sa, pinned, app_url, fingerprint,
                       sid if values else None, store.url if store else None, bucket)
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
        # Your client goes on before the members, because IAP lets in an account from outside
        # the organization only with it.
        if set_oauth:
            console.step(f"signing visitors in with OAuth client {console.value(client.id)}")
            write_oauth(project, region, service, client)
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
    for other in stale_maps:
        delete_mapping(project, region, other)
    if new_mapping:
        mapping = create_mapping(project, region, domain, service)
    gc.record_deploy("services", service, region, project, target)
    console.done(f"Deployed {console.value(name)}: {console.value(app_url)}")
    if domain:
        show_domain(Domain(domain, project, region, url, name, interactive), mapping or {})
    report_url(app_url)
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
        maps = held_mappings(project, region, service)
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
        # The jobs the account may start (permissions.start) go with it.
        revoke_starts = [] if incomplete else gc.held_starts(project, region, sa)[1]
        if unread:
            revoke_folder = revoke_bucket = False
            revoke_secret = []

    if incomplete:
        console.note(f"The list of Cloud Run jobs and services in other regions is incomplete "
                     f"({console.escape(incomplete)}); keeping what apps share across regions")
    if unread:
        console.note(f"Reading who may use {console.value(f'{bucket}/{unread}/')} failed; "
                     f"keeping {console.value(sa)} and its access")
    if revoke_secret is None:
        console.note(f"Reading who may use secret {console.value(sid)} failed; keeping "
                     f"{console.value(sa)} and its access")
    if maps is None:
        console.note(f"pdt could not read the domain mappings of {console.value(region)}; it "
                     "keeps any it made for this app")
    actions = []
    for mapping in maps or []:
        actions.append(console.Markup(f"delete domain mapping {console.value(mapping_name(mapping))}"))
    if revoke_folder or revoke_bucket:
        actions.append(console.Markup(f"remove {console.value(sa)} write access to "
                                      f"{console.value(f'{bucket}/{name}/')}"))
    if revoke_secret:
        actions.append(console.Markup(f"remove {console.value(sa)} access to secret "
                                      f"{console.value(sid)}"))
    for other in revoke_reads:
        actions.append(console.Markup(f"remove {console.value(sa)} read access to "
                                      f"{console.value(f'{bucket}/{other}/')}"))
    actions += gc.start_plan_lines(sa, [], revoke_starts)
    if delete_service:
        actions.append(console.Markup(f"delete Cloud Run service {console.value(service)} and "
                                      "its sign-in bindings"))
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

    for mapping in maps or []:
        delete_mapping(project, region, mapping_name(mapping))
    if revoke_folder or revoke_bucket:
        gc.revoke_store_access(bucket, name, sa, revoke_folder, revoke_bucket)
    gc.write_all([*(gc.revoke_store_read(bucket, other, sa) for other in revoke_reads),
                  *(gc.revoke_start(project, region, other, sa) for other in revoke_starts)])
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


def live_domain_url(project: str, region: str, domain: str) -> str:
    """https://<domain>/ when `domain` serves the app, else ""."""
    if not domain:
        return ""
    try:
        mapping = gc.api_json(mappings_url(project, region, domain))
    except gc.ApiReadError:
        return ""
    return f"https://{domain}/" if mapping_ready(mapping) else ""


def deployed_runs(project: str, region: str, service: str, domain: str = ""
                  ) -> list[runs_cli.Run]:
    """The deployed service as one run: started at its last deploy, running while it is
    ready, at its custom domain once that serves it. [] when nothing is deployed."""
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
    # status.urls holds the hash URL and the deterministic one that deploy prints
    # (https://SERVICE-NUMBER.REGION.run.app); status.url holds only the hash URL.
    urls = (current.get("status") or {}).get("urls") or []
    url = (live_domain_url(project, region, domain)
           or next((url for url in urls if url.endswith(f".{region}.run.app")),
                   (current.get("status") or {}).get("url") or ""))
    return [runs_cli.Run(service, datetime.datetime.fromisoformat(when), None, status,
                         url=f"{url.rstrip('/')}/" if url else "")]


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
    return runs_cli.runs(lambda: deployed_runs(project, region, service, web_app.domain(app)),
                         app["name"], rest,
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
    url = (live_domain_url(project, region, web_app.domain(app))
           or service_url(app["name"], project_number(project), region))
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
