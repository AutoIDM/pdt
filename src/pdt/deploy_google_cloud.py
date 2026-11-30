#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.15"
# dependencies = [
#     "pyyaml",
#     "rich",
#     "python-dotenv",
#     "backoff",
#     "gcsfs",
#     "fsspec",
#     "google-cloud-storage",
#     "google-auth",
#     "google-cloud-logging==3.17.0",
#     "duckdb",
#     "cryptography",
#     "pyjwt",
# ]
# ///
"""Deploy an app to Google Cloud as a scheduled Cloud Run job.

Resources per app, created in the configured project/region:
  Cloud Run job          pdt-<app>      (labeled managed-by=pdt)
  Cloud Scheduler job    pdt-<app>      (triggers the Run job)
  Secret Manager secret  pdt-<app>-env  (all env vars as one json blob)
Shared across apps:
  Artifact Registry repo PDT_ARTIFACT_REGISTRY_REPO env var, default "pdt"
  Service account        PDT_CLOUD_RUN_SERVICE_ACCOUNT env var, default
                         pdt-runner@<project> (created if missing)
  Storage bucket         pdt-data-<suffix> (kept after destroy; one managed
                         folder per app, the runner may list and write only
                         its own)
Shared across apps, created only by a deploy that builds in the cloud:
  Service account        pdt-builder@<project>, the identity of each Cloud
                         Build build (Artifact Registry writer on the repo,
                         Storage Admin on the build bucket only)
  Storage bucket         pdt-build-<suffix> (labeled managed-by=pdt; holds the
                         uploaded build context and the build log, deletes
                         objects after 1 day, no soft delete)
  Both go with the last app in the project.

If gcloud is not installed, pdt/gcloud_sdk.py downloads a
pinned copy to the pdt data folder and every call here uses that copy.

Deploy reconciles: it creates what is missing and updates what changed,
so it is safe to re-run after a failure. Secrets and the image build
context are prepared by pdt/deploy_common.py. Docker on this computer
builds the image and pushes it to Artifact Registry; when
deploy_common.build_in_cloud chooses the cloud, Cloud Build in the
deploy region builds the same staged context with the same
`docker build --platform linux/amd64` and pushes it. Cloud Run runs only
linux/amd64 and Cloud Build machines are amd64, so both places build the
same image with no emulation.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import http.client
import importlib.util
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from typing import Callable, Iterator

if "pdt" not in sys.modules:
    _package = Path(__file__).resolve().parent
    _spec = importlib.util.spec_from_file_location("pdt", _package / "__init__.py",
                                                   submodule_search_locations=[str(_package)])
    sys.modules["pdt"] = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(sys.modules["pdt"])
# gRPC logs an info line on every gcloud subprocess once the store has been
# used, and no child of this script uses gRPC.
os.environ.setdefault("GRPC_ENABLE_FORK_SUPPORT", "0")
from pdt import config
from pdt import console
from pdt import gcloud_sdk
from pdt import lifecycle
from pdt import regions
from pdt.deploy import DECLINED, confirm, show_plan
from pdt.deploy_common import (
    BUILD_TAG, STORE_TAGS, CostEstimate, build_in_cloud, cached_price, convert_from_usd,
    ensure_image, fail, fetch_json, gather_secrets, ignore_sigterm, image_action, keep_paused, keeps_secret, make_registration,
    reads_registration, registration_secrets, revoke_registration, run_build, run_main, run_secrets, secret_contents, ssh_build_args, stop_on_sigterm,
    store_cost_label, store_kept_line, store_name, store_plan_lines, store_suffix, warn_if_locked)
from pdt import runs_cli
from pdt import storage_cli
from pdt.utils import email_auth
from pdt.utils.storage import Store

GCLOUD = "gcloud"

# The format Google enforces for a new project id.
PROJECT_ID = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
# The form of every Google Cloud region name (us-central1, northamerica-northeast2). The region
# is part of host names that pdt sends the access token to.
REGION_NAME = re.compile(r"[a-z]+-[a-z]+[0-9]+")
# The only hosts pdt sends the access token to: the Google APIs and the regional image registry.
GOOGLE_HOST = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.googleapis\.com|[a-z0-9-]+-docker\.pkg\.dev")

APIS = (
    "artifactregistry.googleapis.com",
    "cloudbilling.googleapis.com",
    "cloudscheduler.googleapis.com",
    "iam.googleapis.com",
    "logging.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "storage.googleapis.com",
)
DESTROY_APIS = (
    "artifactregistry.googleapis.com",
    "cloudscheduler.googleapis.com",
    "iam.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "storage.googleapis.com",
)
STORE_ROLE = "roles/storage.objectUser"

CLOUD_BUILD_API = "cloudbuild.googleapis.com"
BUILDER = "pdt-builder"
BUILDER_DISPLAY_NAME = "pdt image builder"
BUILD_BUCKET_PREFIX = "pdt-build"
BUILD_PUSH_ROLE = "roles/artifactregistry.writer"
# Cloud Build writes the log to a user-created bucket only with Storage Admin:
# https://docs.cloud.google.com/build/docs/securing-builds/store-manage-build-logs
BUILD_BUCKET_ROLE = "roles/storage.admin"
BUILD_LIFECYCLE = {"rule": [{"action": {"type": "Delete"}, "condition": {"age": 1}}]}
# The image repository deletes an image that has no tag once it is 30 days old, and keeps the
# 2 newest of each image whatever their age. Each deploy tags the image it deploys `latest`.
CLEANUP_POLICIES = [
    {"name": "pdt-delete-untagged", "action": {"type": "Delete"},
     "condition": {"tagState": "untagged", "olderThan": "30d"}},
    {"name": "pdt-keep-newest", "action": {"type": "Keep"},
     "mostRecentVersions": {"keepCount": 2}},
]
CLEANUP_LINE = "delete untagged images after 30 days, keep the 2 newest of each image"
# What the deployer needs to submit a build as the builder, keyed by what the
# refusal names: (marker in the error, role, what to grant it on).
BUILD_SUBMIT_ROLES = (
    (re.compile(r"actAs|act as", re.I), "roles/iam.serviceAccountUser", "service account"),
    (re.compile(r"cloudbuild\.builds\.create", re.I), "roles/cloudbuild.builds.editor",
     "project"),
)

BILLING_API = "https://cloudbilling.googleapis.com/v1"
ARTIFACT_API = "https://artifactregistry.googleapis.com/v1"
IAM_API = "https://iam.googleapis.com/v1"
SCHEDULER_API = "https://cloudscheduler.googleapis.com/v1"
SECRET_API = "https://secretmanager.googleapis.com/v1"
SERVICE_USAGE_API = "https://serviceusage.googleapis.com/v1"
STORAGE_API = "https://storage.googleapis.com/storage/v1"
READ_THREADS = 12
# Cloud Run job defaults; the deploy below does not override them.
JOB_VCPU = 1.0
JOB_MEMORY_GIB = 0.5
ASSUMED_RUN_MINUTES = 5.0
RECENT_RUNS = 3
# Measured in October 2026: Cloud Logging showed a line 27 s after the write.
HOLD = datetime.timedelta(seconds=30)
# The live tail sorts what it holds this long; with its 2 s default, a line came 9 s late.
TAIL_BUFFER = datetime.timedelta(seconds=10)


# A freshly enabled API reports SERVICE_DISABLED for a few minutes, Cloud
# Scheduler reports ABORTED when a job changed a moment ago, and IAM says a
# service account created a moment ago does not exist. All three pass, so every
# gcloud call waits them out.
TRANSIENT = re.compile(r"SERVICE_DISABLED|ABORTED|Service account \S+ does not exist")
RETRY_WAITS = (10, 20, 40, 60, 60, 60)
# gcloud hands out a token that stays valid for 300 s or more
# (_CREDENTIALS_EXPIRY_WINDOW in googlecloudsdk/core/credentials/store.py).
TOKEN_REUSE_SECONDS = 240
ACCESS_TOKEN = ("", 0.0)


def gcloud(*args: str, data: str | None = None, slow: str = "") -> subprocess.CompletedProcess:
    stdin = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
    with console.wait_on(console.value("pdt gcloud " + " ".join(args[:4])), "done",
                         slow, result=False) as wait:
        for seconds in (*RETRY_WAITS, None):
            proc = subprocess.run([GCLOUD, *args], capture_output=True, text=True, **stdin)
            if proc.returncode == 0:
                return proc
            if seconds is None or not TRANSIENT.search(proc.stderr):
                wait.end = ""
                return proc
            title = re.search(r"serviceTitle: (.+)", proc.stderr)
            what = title.group(1).strip() if title else "Google Cloud"
            wait.now(f"{console.escape(what)} is not ready yet")
            time.sleep(seconds)


def run_quiet(*args: str, data: str | None = None, slow: str = "") -> str:
    proc = gcloud(*args, data=data, slow=slow)
    if proc.returncode == 0:
        return proc.stdout
    console.say(console.escape(proc.stderr.strip()))
    command = "pdt gcloud " + " ".join(args[:4])
    fail(f"{console.value(command)} failed; fix the problem above and re-run the deploy")


def describe_json(*args: str):
    proc = gcloud(*args, "--format=json")
    if proc.returncode != 0:
        return None
    return json.loads(proc.stdout or "null")


def not_found(detail: str) -> bool:
    # Cloud Run says "Cannot find job [x]"; the other services say "not found".
    lowered = detail.lower()
    return any(marker in lowered for marker in ("not found", "not_found", "cannot find"))


def read_json_or_none(*args: str):
    proc = gcloud(*args, "--format=json")
    if proc.returncode == 0:
        return json.loads(proc.stdout or "null")
    detail = proc.stderr.strip()
    if not_found(detail):
        return None
    if detail:
        console.say(console.escape(detail))
    command = "pdt gcloud " + " ".join(args[:4])
    fail(f"{console.value(command)} failed while checking resource ownership")


def list_json(*args: str) -> list:
    return json.loads(run_quiet(*args, "--format=json") or "[]")


class ApiReadError(Exception):
    """A Google API read failed in a way that the same read through gcloud may get past."""


class NeedsMainThread(Exception):
    """A read in a worker thread must print or run gcloud, so the main thread runs it again."""


def main_thread_only() -> None:
    if threading.current_thread() is not threading.main_thread():
        raise NeedsMainThread


# The answers that the Google API reads of one submitted read got, by URL and body, in the
# thread that runs that read.
READS = threading.local()


def submit(pool: ThreadPoolExecutor, read: Callable, *args) -> Callable:
    """Starts `read(*args)` in `pool`; the returned function gives its result. A read that must
    print or run gcloud runs again in the thread that asks for the result, with the API answers
    that its first run got: it sends no request twice, it runs the gcloud fallback of the read
    that failed, and its wait lines and errors come in the order the caller checks the results.
    A read submitted inside a submitted read shares its answers."""
    answers = getattr(READS, "answers", None)
    if answers is None:
        answers = {}

    def run():
        previous = getattr(READS, "answers", None)
        READS.answers = answers
        try:
            return read(*args)
        finally:
            READS.answers = previous

    future = pool.submit(run)

    def result():
        try:
            return future.result()
        except NeedsMainThread:
            return run()
    return result


def google_host(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" and GOOGLE_HOST.fullmatch(parts.hostname or "") is not None


class GoogleRedirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to a Google API host, because the request carries the token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not google_host(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


API_OPENER = urllib.request.build_opener(GoogleRedirects)


def api_json(url: str, data: bytes | None = None):
    """The answer of the Google API at `url`, read with the token pdt holds, or None when the API
    answers 404. Raises ApiReadError on any other failure. It sends one request and prints
    nothing, so a read in a worker thread is silent; the gcloud fallback waits out a busy API and
    names the problem. Inside a submitted read it keeps each answer, so a run again of that read
    sends no request twice."""
    if not google_host(url):
        main_thread_only()
        fail(f"pdt sends the Google Cloud access token only to Google API hosts, not to "
             f"{console.value(url)}")
    answers = getattr(READS, "answers", None)
    if answers is not None and (url, data) in answers:
        answer = answers[(url, data)]
    else:
        request = urllib.request.Request(url, data=data, headers={
            "Authorization": f"Bearer {access_token()}", "Content-Type": "application/json"})
        try:
            with API_OPENER.open(request, timeout=30) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as exc:
            answer = None if exc.code == 404 else ApiReadError(url)
        except (OSError, http.client.HTTPException, ValueError):
            answer = ApiReadError(url)
        if answers is not None:
            answers[(url, data)] = answer
    if isinstance(answer, ApiReadError):
        raise answer
    return answer


def rest_json(url: str, fallback: Callable, data: bytes | None = None):
    """api_json, but on a failure it returns `fallback()`, the same read through gcloud, which
    waits out an API that was enabled a moment ago and names the problem."""
    try:
        return api_json(url, data)
    except ApiReadError:
        main_thread_only()
        return fallback()


def rest_list(url: str, key: str, fallback: Callable) -> list:
    """Every item under `key` on every page of the Google API list at `url`, or [] when the API
    answers 404. On a failure it returns `fallback()`, the whole list through gcloud, in place of
    the pages read so far."""
    items = []
    page = ""
    separator = "&" if "?" in url else "?"
    try:
        while True:
            answer = api_json(f"{url}{separator}pageToken={page}")
            if answer is None:
                return []
            items += answer.get(key) or []
            page = answer.get("nextPageToken")
            if not page:
                return items
    except ApiReadError:
        main_thread_only()
        return fallback()


def service_accounts(project: str) -> list:
    # describe answers PERMISSION_DENIED, not NOT_FOUND, for an account that
    # does not exist, so a first deploy would stop here. list does not.
    return rest_list(f"{IAM_API}/projects/{project}/serviceAccounts?pageSize=100", "accounts",
                     lambda: list_json("iam", "service-accounts", "list", "--project", project))


def service_account_or_none(project: str, email: str) -> dict | None:
    return next((account for account in service_accounts(project)
                 if account.get("email") == email), None)


def run_or_none(kind: str, name: str, region: str, project: str) -> dict | None:
    """The Cloud Run job or service (`kind` jobs or services) as `gcloud run describe` shows it."""
    group = "serving.knative.dev" if kind == "services" else "run.googleapis.com"
    return rest_json(f"https://{region}-run.googleapis.com/apis/{group}/v1/namespaces/{project}"
                     f"/{kind}/{name}",
                     lambda: read_json_or_none("run", kind, "describe", name, "--region", region,
                                               "--project", project))


def repository_or_none(project: str, region: str, repo: str) -> dict | None:
    return rest_json(f"{ARTIFACT_API}/projects/{project}/locations/{region}/repositories/{repo}",
                     lambda: read_json_or_none("artifacts", "repositories", "describe", repo,
                                               "--location", region, "--project", project))


def bucket_or_none(bucket: str) -> dict | None:
    return rest_json(f"{STORAGE_API}/b/{bucket}",
                     lambda: read_json_or_none("storage", "buckets", "describe", f"gs://{bucket}",
                                              "--raw"))


def secret_or_none(project: str, sid: str) -> dict | None:
    return rest_json(f"{SECRET_API}/projects/{project}/secrets/{sid}",
                     lambda: read_json_or_none("secrets", "describe", sid, "--project", project))


def managed_by_pdt(resource: dict | None) -> bool:
    if resource is None:
        return False
    labels = resource.get("labels") or (resource.get("metadata") or {}).get("labels") or {}
    return labels.get("managed-by") == "pdt"


def require_managed(resource: dict | None, label: str) -> None:
    if resource is not None and not managed_by_pdt(resource):
        fail(f"{label} exists but is not managed by PDT")


def pdt_bucket(project: str, bucket: str) -> dict | None:
    return owned_bucket(project, bucket, read_json_or_none("storage", "buckets", "describe",
                                                           f"gs://{bucket}", "--raw"))


def owned_bucket(project: str, bucket: str, described: dict | None) -> dict | None:
    """The bucket, or None when it does not exist. Bucket names are global, so another project
    can hold one of pdt's name and label; pdt refuses it."""
    if described is None:
        return None
    number = run_quiet("projects", "describe", project, "--format=value(projectNumber)")
    if str(described.get("projectNumber")) != number.strip():
        fail(f"bucket {console.value(bucket)} exists, but project {console.value(project)} "
             "does not own it, so pdt does not use it.")
    return described


def can_ask() -> bool:
    return email_auth.can_prompt(None)


def have_credentials() -> bool:
    global ACCESS_TOKEN
    proc = subprocess.run([GCLOUD, "auth", "print-access-token"],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True)
    token = proc.stdout.strip() if proc.returncode == 0 else ""
    ACCESS_TOKEN = (token, time.monotonic())
    return token != ""


def access_token() -> str:
    global ACCESS_TOKEN
    token, read_at = ACCESS_TOKEN
    if token == "" or time.monotonic() - read_at >= TOKEN_REUSE_SECONDS:
        main_thread_only()
        token = run_quiet("auth", "print-access-token").strip()
        ACCESS_TOKEN = (token, time.monotonic())
    return token


def login_with_key_file() -> bool:
    key_file = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if key_file == "" or not Path(key_file).is_file():
        return False
    console.status(f"Signing in to Google Cloud with {console.value(key_file)}...")
    subprocess.run([GCLOUD, "--quiet", "auth", "login", "--cred-file", key_file],
                   stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return have_credentials()


def ensure_credentials() -> None:
    with console.waiting("checking: Google Cloud sign-in"):
        signed_in = have_credentials()
    if signed_in:
        return
    if config.unsaved() is None and login_with_key_file():
        return
    if not can_ask():
        fail(f"no Google Cloud sign-in on this computer; set "
             f"{console.value('GOOGLE_APPLICATION_CREDENTIALS')} to a service account key file, "
             f"or run {console.value(f'{GCLOUD} auth login')}")
    console.warn("gcloud has no active Google account yet.")
    try:
        answer = console.confirm("Log in now (opens a browser)?")
    except EOFError:
        answer = False
    if not answer:
        fail(f"log in first: {console.value(f'{GCLOUD} auth login')}")
    login = subprocess.run([GCLOUD, "auth", "login"])
    if login.returncode != 0:
        fail(f"{console.value('gcloud auth login')} failed")


def preflight(app: dict, project: str, assume_yes: bool) -> str:
    global GCLOUD
    try:
        GCLOUD = gcloud_sdk.ensure_gcloud()
    except gcloud_sdk.GcloudError as e:
        fail(console.escape(str(e)))
    ensure_credentials()
    if project in ("", "my-project"):
        project = choose_project(app, project)
    return project


def choose_project(app: dict, requested: str) -> str:
    if not can_ask():
        fail(f"no Google Cloud project to deploy to; set {console.value('platform.project')} in "
             f"{console.value('pdt.yml')}, or set the {console.value('PDT_GOOGLE_CLOUD_PROJECT')} "
             "environment variable")
    available = [line.split("\t") for line in
                 run_quiet("projects", "list", "--format=value(projectId,name)").splitlines()
                 if line.strip()]
    if requested:
        console.warn(f"platform.project {console.value(repr(requested))} is not a real Google "
                     "Cloud project id.")
    menu = bool(available) and console.can_menu()
    if available:
        console.heading("Your Google Cloud projects:")
        if not menu:
            for index, entry in enumerate(available, 1):
                console.choice(index, entry[0], entry[-1])
        choices = f"1-{len(available)}, or type a new project id to create it"
    else:
        console.note("Your Google account has no Google Cloud project yet.")
        choices = "type a new project id to create it"
    numbered = True
    try:
        if menu:
            answer = str(console.choose_one(
                [entry[0] for entry in available] + ["Another project, or a new project"],
                details=[entry[-1] for entry in available] + [""]) + 1)
            if answer == str(len(available) + 1):
                numbered = False
                answer = console.read(
                    "Type the id of the project, or a new project id to create it: ")
        else:
            answer = console.read(f"Deploy to which one? [{choices}] ")
    except EOFError:
        answer = ""
    ids = [entry[0] for entry in available]
    if numbered and answer.isdigit() and 1 <= int(answer) <= len(ids):
        project = ids[int(answer) - 1]
    elif answer in ids:
        project = answer
    elif answer == "":
        fail("no Google Cloud project selected")
    else:
        if not PROJECT_ID.fullmatch(answer):
            fail(f"{console.value(answer)} is not a valid Google Cloud project id: use 6 to 30 "
                 "lowercase "
                 "letters, digits, and hyphens, starting with a letter")
        if not console.confirm(f"Create Google Cloud project {answer}?"):
            fail("no Google Cloud project selected")
        create_project(answer)
        project = answer
    config.save_platform_key(app, "project", project)
    return project


def create_project(project: str) -> None:
    console.step(f"creating project {console.value(project)}")
    run_quiet("projects", "create", project, "--name", project,
              slow=f"creating: project {console.value(project)}")
    accounts = list_json("billing", "accounts", "list", "--filter=open=true")
    if not accounts:
        fail(f"project {console.value(project)} was created but your account has no open "
             "billing account "
             "to attach; add one at https://console.cloud.google.com/billing "
             "and run the deploy again")
    account = accounts[0]
    if len(accounts) > 1:
        try:
            if console.can_menu():
                console.heading("Which billing account should pay for this project?")
                answer = str(console.choose_one(
                    [entry["displayName"] for entry in accounts],
                    details=[entry["name"].removeprefix("billingAccounts/")
                             for entry in accounts]) + 1)
            else:
                console.heading("Your open billing accounts:")
                for index, entry in enumerate(accounts, 1):
                    console.choice(index, entry["displayName"],
                                   entry["name"].removeprefix("billingAccounts/"))
                answer = console.read(f"Which billing account should pay for this project? "
                                      f"[1-{len(accounts)}] ")
        except EOFError:
            answer = ""
        if not (answer.isdigit() and 1 <= int(answer) <= len(accounts)):
            fail(f"project {console.value(project)} was created but no billing account was "
                 "chosen; "
                 "run the deploy again and pick one from the list")
        account = accounts[int(answer) - 1]
    account_id = account["name"].removeprefix("billingAccounts/")
    run_quiet("billing", "projects", "link", project, "--billing-account", account_id,
              slow=f"linking: billing account {console.value(account_id)}")
    console.done(f"Linked billing account {console.value(account['displayName'])} to "
                 f"{console.value(project)}.")


def relogin(assume_yes: bool) -> int:
    global GCLOUD
    try:
        GCLOUD = gcloud_sdk.ensure_gcloud()
    except gcloud_sdk.GcloudError as e:
        fail(console.escape(str(e)))
    console.status("Revoking the cached Google Cloud logins on this computer...")
    subprocess.run([GCLOUD, "auth", "revoke", "--all"], stdin=subprocess.DEVNULL,
                   capture_output=True, text=True)
    if subprocess.run([GCLOUD, "auth", "login"]).returncode != 0:
        fail(f"{console.value('pdt gcloud auth login')} failed")
    account = subprocess.run(
        [GCLOUD, "auth", "list", "--filter=status:ACTIVE", "--format=value(account)"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout.strip()
    console.done(f"Signed in as {console.value(account)}")
    return 0


def ensure_apis(project: str, assume_yes: bool,
                required: tuple[str, ...] = APIS) -> bool:
    with console.waiting("reading: enabled Google Cloud APIs"):
        services = rest_list(
            f"{SERVICE_USAGE_API}/projects/{project}/services?filter=state:ENABLED&pageSize=200",
            "services", lambda: [{"config": {"name": name}} for name in run_quiet(
                "services", "list", "--enabled", "--project", project,
                "--format=value(config.name)").splitlines()])
    enabled = {(service.get("config") or {}).get("name") for service in services}
    missing = [api for api in required if api not in enabled]
    if not missing:
        return False
    actions = [console.Markup(f"enable {console.value(api)} in project {console.value(project)}")
               for api in missing]
    if not confirm(actions, assume_yes):
        console.warn("Aborted; nothing was changed.")
        raise SystemExit(DECLINED)
    console.step("enabling required Google Cloud APIs")
    run_quiet("services", "enable", *missing, "--project", project,
              slow=f"enabling: {', '.join(console.value(api) for api in missing)}")
    return "cloudbilling.googleapis.com" in missing


def project_region(app: dict) -> tuple[str, str]:
    project = str(app["platform"].get("project")
                  or os.environ.get("PDT_GOOGLE_CLOUD_PROJECT") or "")
    region = str(app["platform"].get("region")
                 or os.environ.get("PDT_GOOGLE_CLOUD_REGION") or "us-central1")
    if not REGION_NAME.fullmatch(region) and app["platform"].get("region"):
        fail(f"{console.value(region)} is not a Google Cloud region name, such as "
             f"{console.value('us-central1')}; change {console.value('platform.region')} in the "
             f"project's {console.value(config.PROJECT_FILE)} or the app's "
             f"{console.value(config.APP_FILE)}")
    if not REGION_NAME.fullmatch(region):
        fail(f"{console.value(region)} is not a Google Cloud region name, such as "
             f"{console.value('us-central1')}; change {console.value('PDT_GOOGLE_CLOUD_REGION')}")
    return project, region


def secret_id(app_name: str) -> str:
    return f"pdt-{app_name}-env"


def store_bucket(project: str) -> str:
    return store_name(project)


def build_bucket(project: str) -> str:
    return f"{BUILD_BUCKET_PREFIX}-{store_suffix(project)}"


def builder_email(project: str) -> str:
    return f"{BUILDER}@{project}.iam.gserviceaccount.com"


def store_url(bucket: str, app_name: str) -> str:
    return f"gs://{bucket}/{app_name}/"


def store_condition(bucket: str, app_name: str) -> str:
    expression = f'resource.name.startsWith("projects/_/buckets/{bucket}/objects/{app_name}/")'
    return f"expression={expression},title=pdt-{app_name}"


def deployer_store(project: str, app_name: str) -> Store:
    from google.oauth2.credentials import Credentials

    token = run_quiet("auth", "print-access-token").strip()
    return Store(store_url(store_bucket(project), app_name), Credentials(token))


def folder_policy(bucket: str, app_name: str) -> dict:
    """The IAM policy of the app's managed folder, or {} when pdt cannot read it."""
    return rest_json(f"{STORAGE_API}/b/{bucket}/managedFolders/"
                     f"{urllib.parse.quote(app_name + '/', safe='')}/iam"
                     "?optionsRequestedPolicyVersion=3",
                     lambda: describe_json("storage", "managed-folders", "get-iam-policy",
                                           store_url(bucket, app_name))) or {}


def folder_grant_exists(bucket: str, app_name: str, sa: str) -> bool:
    policy = folder_policy(bucket, app_name)
    return any(binding.get("role") == STORE_ROLE
               and f"serviceAccount:{sa}" in (binding.get("members") or [])
               for binding in policy.get("bindings") or [])


def bucket_grant_exists(bucket: str, app_name: str, sa: str) -> bool:
    policy = describe_json("storage", "buckets", "get-iam-policy", f"gs://{bucket}") or {}
    for binding in policy.get("bindings") or []:
        condition = binding.get("condition") or {}
        if (binding.get("role") == STORE_ROLE
                and condition.get("title") == f"pdt-{app_name}"
                and f"serviceAccount:{sa}" in (binding.get("members") or [])):
            return True
    return False


def grant_store_access(bucket: str, app_name: str, sa: str) -> None:
    folder = store_url(bucket, app_name)
    console.step(f"granting {console.value(sa)} write access to "
                 f"{console.value(f'{bucket}/{app_name}/')}")
    if describe_json("storage", "managed-folders", "describe", folder) is None:
        run_quiet("storage", "managed-folders", "create", folder)
    run_quiet("storage", "managed-folders", "add-iam-policy-binding", folder,
              "--member", f"serviceAccount:{sa}", "--role", STORE_ROLE)


def revoke_store_access(bucket: str, app_name: str, sa: str,
                        folder: bool, bucket_binding: bool) -> None:
    # The managed folder stays: it holds the app's data in the kept bucket,
    # and gcloud refuses to delete a managed folder that is not empty.
    console.step(f"removing {console.value(sa)} write access to "
                 f"{console.value(f'{bucket}/{app_name}/')}")
    member = ("--member", f"serviceAccount:{sa}", "--role", STORE_ROLE)
    if folder:
        run_quiet("storage", "managed-folders", "remove-iam-policy-binding",
                  store_url(bucket, app_name), *member)
    if bucket_binding:
        run_quiet("storage", "buckets", "remove-iam-policy-binding", f"gs://{bucket}",
                  *member, "--condition", store_condition(bucket, app_name))


def scheduler_description(app_name: str) -> str:
    return f"Managed by PDT app {app_name}"


def scheduler_state(project: str, region: str, job: str) -> str | None:
    """ENABLED or PAUSED, or None when the Cloud Scheduler job does not exist."""
    resource = read_json_or_none("scheduler", "jobs", "describe", job,
                                 "--location", region, "--project", project)
    return None if resource is None else resource.get("state")


def set_scheduler_paused(project: str, region: str, job: str, paused: bool) -> None:
    state = scheduler_state(project, region, job)
    if state is None:
        fail(f"Cloud Scheduler job {console.value(job)} does not exist; run "
             f"{console.value('pdt deploy ' + job.removeprefix('pdt-'))} first")
    if (state == "PAUSED") == paused:
        return
    run_quiet("scheduler", "jobs", "pause" if paused else "resume", job,
              "--location", region, "--project", project)


def job_logs_url(project: str, region: str, job: str) -> str:
    # The Logs tab on the Cloud Run job page: every execution's output, newest first.
    return (f"https://console.cloud.google.com/run/jobs/details/{region}/{job}"
            f"/logs?project={project}")


def scheduler_owned(resource: dict | None, app_name: str, project: str,
                    region: str, service_account: str) -> bool:
    if resource is None:
        return False
    if resource.get("description") == scheduler_description(app_name):
        return True
    target = resource.get("httpTarget") or {}
    token = target.get("oauthToken") or {}
    expected_uri = (f"https://{region}-run.googleapis.com/apis/run.googleapis.com"
                    f"/v1/namespaces/{project}/jobs/pdt-{app_name}:run")
    return (resource.get("description") in (None, "")
            and target.get("uri") == expected_uri
            and token.get("serviceAccountEmail") == service_account)


def service_account_owned(resource: dict | None) -> bool:
    return resource is not None and resource.get("displayName") == "pdt job runner"


def builder_owned(resource: dict | None) -> bool:
    return resource is not None and resource.get("displayName") == BUILDER_DISPLAY_NAME


def image_name(image: dict) -> str:
    value = str(image.get("package") or image.get("name") or "").rstrip("/")
    return value.rsplit("/", 1)[-1]


def run_job_identity(run_job: dict) -> tuple[str, str]:
    metadata = run_job.get("metadata") or {}
    value = str(run_job.get("name") or metadata.get("name") or "")
    labels = run_job.get("labels") or metadata.get("labels") or {}
    region = str(labels.get("cloud.googleapis.com/location") or "")
    parts = value.split("/")
    if "locations" in parts:
        index = parts.index("locations")
        if index + 1 < len(parts):
            region = parts[index + 1]
    return value.rstrip("/").rsplit("/", 1)[-1], region


def secret_value(project: str, sid: str) -> str | None:
    def gcloud_read():
        proc = gcloud("secrets", "versions", "access", "latest",
                      "--secret", sid, "--project", project, "--format=json")
        if proc.returncode == 0:
            return json.loads(proc.stdout or "null")
        if not_found(proc.stderr):
            return None
        console.say(console.escape(proc.stderr.strip()))
        fail(f"pdt could not read Secret Manager secret {console.value(sid)}. The current login "
             f"needs {console.value('secretmanager.versions.access')} on it, for example through "
             f"the role {console.value('roles/secretmanager.secretAccessor')}.")
    answer = rest_json(f"{SECRET_API}/projects/{project}/secrets/{sid}/versions/latest:access",
                       gcloud_read)
    if answer is None:
        return None
    # The API answers in standard base64 and gcloud's JSON in URL-safe base64.
    data = answer["payload"]["data"].replace("-", "+").replace("_", "/")
    return base64.b64decode(data).decode()


def revoke_app_registration(project: str, sid: str) -> None:
    """Revoke the AutoIDM cloud registration that the app's secret holds, before destroy deletes
    the secret. A failed read warns and does not stop the destroy."""
    try:
        answer = api_json(f"{SECRET_API}/projects/{project}/secrets/{sid}/versions/latest:access")
    except ApiReadError:
        console.warn(f"pdt could not read Secret Manager secret {console.value(sid)}, so AutoIDM "
                     "keeps its cloud registration")
        return
    if answer is not None:
        revoke_registration(base64.b64decode(answer["payload"]["data"]).decode())


def build_image(stage: Path, image: str, region: str) -> None:
    # The gcloud credential helper works only with gcloud on the PATH, and
    # pdt's own copy may not be there, so docker logs in with an access
    # token, which is valid for 60 minutes:
    # https://docs.cloud.google.com/artifact-registry/docs/docker/authentication#token
    registry = f"https://{region}-docker.pkg.dev"
    if not google_host(registry):
        fail(f"pdt sends the Google Cloud access token only to Google API hosts, not to "
             f"{console.value(registry)}")
    token = run_quiet("auth", "print-access-token").strip()
    run_build(["docker", "login", "--username", "oauth2accesstoken", "--password-stdin",
               registry], data=token, quiet=True)
    # Cloud Run runs only linux/amd64 images.
    run_build(["docker", "build", "--platform", "linux/amd64", *ssh_build_args(),
               "-t", image, str(stage)])
    run_build(["docker", "push", image])


def pushed_image(image: str, project: str) -> str | None:
    """`image` by the digest the registry holds for its tag, or None when it holds no such tag."""
    described = read_json_or_none("artifacts", "docker", "images", "describe", image,
                                  "--project", project)
    return ((described or {}).get("image_summary") or {}).get("fully_qualified_digest")


def cloud_build_config(image: str, bucket: str) -> dict:
    """The same docker build as on this computer, run by Cloud Build on the staged context.

    A build with a user-specified service account must name a logs bucket or log only to
    Cloud Logging, and `gcloud builds submit` streams the log only from Cloud Storage:
    https://docs.cloud.google.com/build/docs/securing-builds/configure-user-specified-service-accounts
    """
    return {
        "steps": [{"name": "gcr.io/cloud-builders/docker",
                   "env": ["DOCKER_BUILDKIT=1"],
                   "args": ["build", "--platform", "linux/amd64", "-t", image, "."]}],
        "images": [image],
        "logsBucket": f"gs://{bucket}/logs",
        "options": {"logging": "GCS_ONLY"},
    }


def missing_submit_roles(stderr: str) -> list[tuple[str, str]]:
    """The roles the deployer lacks to submit the build, from gcloud's refusal.

    A refusal that names neither permission gets both roles.
    """
    if "PERMISSION_DENIED" not in stderr:
        return []
    found = [(role, kind) for marker, role, kind in BUILD_SUBMIT_ROLES if marker.search(stderr)]
    return found or [(role, kind) for _, role, kind in BUILD_SUBMIT_ROLES]


def cloud_build_image(stage: Path, image: str, project: str, region: str,
                      builder: str, bucket: str) -> None:
    # With no .gitignore or .git at the top of the upload, gcloud already uploads
    # every file; this file makes that so whatever gcloud's default becomes.
    (stage / ".gcloudignore").write_text("/.gcloudignore\n/cloudbuild.json\n")
    build_config = stage / "cloudbuild.json"
    build_config.write_text(json.dumps(cloud_build_config(image, bucket)))
    proc = subprocess.run(
        [GCLOUD, "builds", "submit", str(stage), "--config", str(build_config),
         "--region", region, "--project", project,
         "--service-account", f"projects/{project}/serviceAccounts/{builder}",
         "--gcs-source-staging-dir", f"gs://{bucket}/source"],
        stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if proc.returncode == 0:
        return
    console.say(console.escape(proc.stderr.strip()))
    roles = missing_submit_roles(proc.stderr)
    if roles:
        fail("Cloud Build refused the build for your Google account; "
             + "; ".join(f"add the role {console.value(role)} for your account on "
                         f"{console.escape(kind)} "
                         f"{console.value(builder if kind == 'service account' else project)}"
                         for role, kind in roles)
             + ", then run the deploy again")
    fail(f"the Cloud Build build of {console.value(image)} failed; fix the problem above "
         "and run the deploy again")


def other_profile(app: dict, project: str, region: str) -> str:
    """The other profile's resource that pdt deployed for this app, or "": a job's Cloud Run job
    when the app is now a web app, or a web app's Cloud Run service when it is now a job."""
    kind = "jobs" if app.get("app_profile", "job") == "web" else "services"
    found = run_or_none(kind, f"pdt-{app['name']}", region, project)
    return kind[:-1] if managed_by_pdt(found) else ""


def refuse_profile_change(app: dict, found: str, command: str) -> None:
    """Stop when `found`, what other_profile found, says the app is deployed under its other
    profile: neither profile's deploy or destroy removes the other's resources."""
    if found:
        profile = app.get("app_profile", "job")
        other = "job" if profile == "web" else "web"
        fail(f"Cloud Run {console.escape(found)} {console.value(f'pdt-{app['name']}')} is still deployed from "
             f"when {console.value(app['name'])} was a {console.value(other)} "
             f"app; set app_profile: {console.value(other)} and run {console.value(f'pdt destroy {app['name']}')}"
             f", then set app_profile: {console.value(profile)} and run "
             f"{console.value(f'pdt {command} {app['name']}')} again")


UNREACHABLE_REGIONS = re.compile(r"Cloud Run regions did not respond: ([^.]+)\.")


def all_regions_run_list(kind: str, project: str, region: str) -> tuple[list, bool]:
    """The Cloud Run jobs or services in regions other than `region`, and whether any other
    region did not respond.

    `gcloud run <kind> list --project` exits 0 and writes a warning to stderr when a region
    does not respond, so the second value is True whenever another region was omitted.
    """
    proc = gcloud("run", kind, "list", "--project", project, "--format=json")
    if proc.returncode != 0:
        console.say(console.escape(proc.stderr.strip()))
        command = f"pdt gcloud run {kind} list"
        fail(f"{console.value(command)} failed; fix the problem above and re-run the deploy")
    items = other_region_items(json.loads(proc.stdout or "[]"), region)
    stderr = proc.stderr or ""
    match = UNREACHABLE_REGIONS.search(stderr)
    if match:
        unreachable = {name.strip() for name in match.group(1).split(",") if name.strip()}
        return items, bool(unreachable - {region})
    return items, "List results may be incomplete" in stderr


def pdt_services(project: str, region: str) -> tuple[list[str], bool]:
    """The Cloud Run services pdt made in the project, in every region, and whether any other
    region did not respond.

    The all-regions list can leave out a service that the list of `region` shows, so the
    services in `region` come from that list.
    """
    other_items, incomplete = all_regions_run_list("services", project, region)
    items = list_json("run", "services", "list", "--region", region, "--project", project) + other_items
    return [((item.get("metadata") or {}).get("name") or "")
            for item in items if managed_by_pdt(item)], incomplete


def other_region_items(items: list, region: str) -> list:
    """The Cloud Run jobs or services of an all-regions list that are not in `region`."""
    return [item for item in items if run_job_identity(item)[1] != region]


# CLEANUP_POLICIES as `gcloud artifacts repositories describe` shows them.
CLEANUP_POLICIES_SET = {
    "pdt-delete-untagged": {"action": "DELETE",
                            "condition": {"olderThan": "2592000s", "tagState": "UNTAGGED"}},
    "pdt-keep-newest": {"action": "KEEP", "mostRecentVersions": {"keepCount": 2}},
}


def cleanup_policies_set(repository: dict | None) -> bool:
    """Whether the repository has exactly CLEANUP_POLICIES, in force and not a dry run."""
    current = {name: {key: value for key, value in policy.items() if key != "id"}
               for name, policy in ((repository or {}).get("cleanupPolicies") or {}).items()}
    return current == CLEANUP_POLICIES_SET and not (repository or {}).get("cleanupPolicyDryRun")


def set_cleanup_policies(project: str, region: str, repo: str) -> None:
    console.step(f"setting the clean-up policy of Artifact Registry repo {console.value(repo)}")
    with tempfile.TemporaryDirectory(prefix="pdt-") as folder:
        policy = Path(folder, "cleanup.json")
        policy.write_text(json.dumps(CLEANUP_POLICIES))
        run_quiet("artifacts", "repositories", "set-cleanup-policies", repo,
                  "--location", region, "--project", project, "--policy", str(policy),
                  "--no-dry-run")


def ensure_builder(project: str, region: str, repo: str, builder: str, bucket: str,
                   builder_exists: bool, bucket_exists: bool) -> None:
    if not builder_exists:
        console.step(f"creating service account {console.value(builder)}")
        run_quiet("iam", "service-accounts", "create", BUILDER,
                  "--project", project, "--display-name", BUILDER_DISPLAY_NAME,
                  "--description", "Managed by PDT")
    if not bucket_exists:
        console.step(f"creating bucket {console.value(bucket)}")
        with tempfile.TemporaryDirectory(prefix="pdt-") as folder:
            lifecycle = Path(folder, "lifecycle.json")
            lifecycle.write_text(json.dumps(BUILD_LIFECYCLE))
            run_quiet("storage", "buckets", "create", f"gs://{bucket}",
                      "--location", region, "--project", project,
                      "--uniform-bucket-level-access", "--public-access-prevention",
                      "--soft-delete-duration", "0", "--lifecycle-file", str(lifecycle))
        run_quiet("storage", "buckets", "update", f"gs://{bucket}",
                  "--update-labels", "managed-by=pdt")
    member = f"serviceAccount:{builder}"
    run_quiet("artifacts", "repositories", "add-iam-policy-binding", repo,
              "--location", region, "--project", project,
              "--member", member, "--role", BUILD_PUSH_ROLE)
    run_quiet("storage", "buckets", "add-iam-policy-binding", f"gs://{bucket}",
              "--member", member, "--role", BUILD_BUCKET_ROLE)


def billing_list(path: str, key: str, project: str, currency: str = "") -> list:
    token = access_token()
    items = []
    page_token = ""
    while True:
        query = {"pageSize": "5000"}
        if currency:
            query["currencyCode"] = currency
        if page_token:
            query["pageToken"] = page_token
        req = urllib.request.Request(
            f"{BILLING_API}/{path}?{urllib.parse.urlencode(query)}",
            headers={"Authorization": f"Bearer {token}",
                     "X-Goog-User-Project": project})
        data = fetch_json(req, timeout=60, open_url=API_OPENER.open)
        items.extend(data.get(key) or [])
        page_token = data.get("nextPageToken") or ""
        if not page_token:
            return items


def sku_price(skus: list, region: str, description: str,
              prefer: str = "") -> tuple[float, str]:
    matches = []
    for sku in skus:
        if (sku.get("category") or {}).get("usageType") != "OnDemand":
            continue
        regions = sku.get("serviceRegions") or []
        if region not in regions and "global" not in regions:
            continue
        # startswith, not substring: "Jobs CPU" must not match "Delayed Jobs CPU"
        if sku.get("description", "").lower().startswith(description.lower()):
            matches.append(sku)
    if not matches:
        raise LookupError(f"no {description!r} SKU priced for region {region}")
    preferred = [s for s in matches
                 if prefer and prefer.lower() in s["description"].lower()]
    sku = (preferred or matches)[0]
    expr = sku["pricingInfo"][0]["pricingExpression"]
    rate = expr["tieredRates"][-1]["unitPrice"]
    price = int(rate.get("units") or 0) + int(rate.get("nanos") or 0) / 1e9
    return price, expr.get("usageUnit", "")


def per_month(usage_unit: str) -> float:
    # "count" is the Cloud Scheduler job-day SKU, priced at 1/31 of the monthly rate
    factors = {"mo": 1.0, "d": 30.44, "h": 730.0, "count": 31.0}
    if usage_unit not in factors:
        raise LookupError(f"unexpected pricing unit {usage_unit!r}")
    return factors[usage_unit]


def average_run_seconds(job: str, region: str, project: str) -> float | None:
    execs = describe_json("run", "jobs", "executions", "list", "--job", job,
                          "--region", region, "--project", project,
                          "--limit", str(RECENT_RUNS)) or []
    durations = []
    for execution in execs:
        status = execution.get("status") or {}
        start = status.get("startTime")
        end = status.get("completionTime")
        if start and end:
            begun = datetime.datetime.fromisoformat(start)
            done = datetime.datetime.fromisoformat(end)
            durations.append((done - begun).total_seconds())
    if not durations:
        return None
    return sum(durations) / len(durations)


def billing_detail(exc: Exception) -> str:
    # fetch_json wraps an HTTP error response in an API error; the body
    # still names the reason ("Cloud Billing API has not been used...").
    response = getattr(exc, "response", None) or exc
    if isinstance(response, urllib.error.HTTPError):
        try:
            return json.loads(response.read()).get("error", {}).get("message", "")
        except (ValueError, OSError):
            return ""
    return ""


def cost_estimate(project: str, region: str, cron: str, job: str,
                        job_exists: bool, num_secrets: int,
                        assume_yes: bool, billing_confirmed: bool = False,
                        attempt: int = 0, store_usage: tuple[int, int] | None = None,
                        currency: str = "USD",
                        billing_wait: console.WaitOn | None = None) -> CostEstimate:
    try:
        runs = config.runs_per_month(cron)
        seconds = None
        if job_exists:
            with console.waiting(f"reading: past runs of Cloud Run job {console.value(job)}"):
                seconds = average_run_seconds(job, region, project)
        if seconds is None:
            seconds = ASSUMED_RUN_MINUTES * 60
            basis = f"{ASSUMED_RUN_MINUTES:g} min assumed"
        else:
            basis = f"{seconds / 60:.1f} min avg of recent runs"
        ids = {}
        skus = {}

        def price(service: str, description: str, prefer: str = "") -> tuple[float, str]:
            def read() -> list:
                if not ids:
                    ids.update((s.get("displayName"), s.get("serviceId"))
                               for s in billing_list("services", "services", project))
                if service not in skus:
                    skus[service] = billing_list(f"services/{ids[service]}/skus", "skus", project,
                                                 currency)
                return list(sku_price(skus[service], region, description, prefer))

            amount, unit = cached_price("google-cloud", region, currency,
                                        f"{service}: {description} ({prefer})", read,
                                        "reading: prices from the Cloud Billing catalog")
            return amount, unit

        cpu_price, _ = price("Cloud Run", "Jobs CPU")
        mem_price, _ = price("Cloud Run", "Jobs Memory")
        run_cost = runs * seconds * (JOB_VCPU * cpu_price + JOB_MEMORY_GIB * mem_price)
        sched_price, sched_unit = price("Cloud Scheduler", "Job")
        sched_cost = sched_price * per_month(sched_unit)
        items = [
            (f"Cloud Run job: ~{runs:.0f} runs x {basis} "
             f"x {JOB_VCPU:g} vCPU / {JOB_MEMORY_GIB:g} GiB", run_cost),
            ("Cloud Scheduler job", sched_cost),
        ]
        if num_secrets:
            secret_price, secret_unit = price("Secret Manager", "Secret version", prefer="storage")
            secret_cost = num_secrets * secret_price * per_month(secret_unit)
            items.append((f"Secret Manager: {num_secrets} secret version", secret_cost))
        if store_usage is not None:
            storage_price, _ = price("Cloud Storage", "Standard Storage")
            count, size = store_usage
            items.append((store_cost_label(count, size), size / 1024 ** 3 * storage_price))
    except Exception as exc:
        detail = billing_detail(exc)
        disabled = "has not been used" in detail or "SERVICE_DISABLED" in detail
        if not disabled and currency != "USD":
            in_usd = cost_estimate(project, region, cron, job, job_exists, num_secrets,
                                   assume_yes, billing_confirmed, attempt, store_usage, "USD")
            items, shown, converted = convert_from_usd(in_usd.items, currency)
            return CostEstimate(items, f"{region} list prices{converted}, before free tiers",
                                in_usd.excludes, shown)
        if disabled and not billing_confirmed:
            actions = [console.Markup(f"enable the Cloud Billing API in project "
                                      f"{console.value(project)} to calculate the required "
                                      "cost estimate")]
            if not confirm(actions, assume_yes):
                console.warn("Aborted; nothing was changed.")
                raise SystemExit(DECLINED)
            console.step("enabling the Cloud Billing API")
            run_quiet("services", "enable", "cloudbilling.googleapis.com",
                      "--project", project,
                      slow=f"enabling: {console.value('cloudbilling.googleapis.com')}")
            billing_confirmed = True
        waits = (10, 20, 40, 60)
        if disabled and attempt < len(waits):
            wait = waits[attempt]
            with (nullcontext(billing_wait) if billing_wait
                  else console.wait_on("Cloud Billing API", "ready", result=False)
                  ) as billing_wait:
                billing_wait.now("not ready yet")
                time.sleep(wait)
                return cost_estimate(project, region, cron, job,
                                     job_exists, num_secrets, assume_yes,
                                     billing_confirmed,
                                     attempt + 1, store_usage, currency, billing_wait)
        fail(f"could not calculate the required monthly cost estimate: "
             f"{console.escape(detail or str(exc))}")
    converted = "" if currency == "USD" else ", converted from USD by Google Cloud"
    return CostEstimate(items, f"{region} list prices{converted}, before free tiers",
                        "excludes Artifact Registry storage", currency)


def destroy_old_secret_versions(project: str, sid: str) -> None:
    """The job reads `latest`, and every older version is billed, so none is kept."""
    versions = read_json_or_none(
        "secrets", "versions", "list", sid, "--project", project,
        "--filter", "state!=DESTROYED", "--sort-by", "~createTime") or []
    for version in versions[1:]:
        run_quiet("secrets", "versions", "destroy", version["name"].rsplit("/", 1)[1],
                  "--secret", sid, "--project", project, "--quiet")


def secrets(app: dict, action: str, assume_yes: bool, name: str | None = None) -> int:
    project, _region = project_region(app)
    console.status("Checking your Google Cloud sign-in...")
    project = preflight(app, project, assume_yes)
    sid = secret_id(app["name"])
    with console.waiting("reading: resources"):
        secret = read_json_or_none("secrets", "describe", sid, "--project", project)
        require_managed(secret, f"Secret Manager secret {console.value(sid)}")
        current = secret_value(project, sid) if secret else None

    def write(values: dict[str, str]) -> None:
        console.step(f"updating secret {console.value(sid)}")
        run_quiet("secrets", "versions", "add", sid, "--project", project,
                  "--data-file", "-", data=json.dumps(values, sort_keys=True))
        destroy_old_secret_versions(project, sid)

    return run_secrets(action, app, current, write, assume_yes, name)


def deploy(app: dict, assume_yes: bool, plan_only: bool = False) -> int:
    cloud = build_in_cloud(app, "Cloud Build", "linux/amd64")
    name = app["name"]
    project, region = project_region(app)
    console.status("Checking your Google Cloud sign-in...")
    project = preflight(app, project, assume_yes)
    # A plan cannot read the project, or price it, before these APIs are on, so a plan enables
    # them the way --yes does. Enabling an API costs nothing.
    billing_confirmed = ensure_apis(project, assume_yes,
                                    (*APIS, CLOUD_BUILD_API) if cloud else APIS)

    cron = config.cron_expression(app["schedule"])
    timezone = app["timezone"]
    values = gather_secrets(app)
    job = f"pdt-{name}"
    repo = os.environ.get("PDT_ARTIFACT_REGISTRY_REPO", "").strip() or "pdt"
    image = f"{region}-docker.pkg.dev/{project}/{repo}/{name}:latest"
    sa = os.environ.get("PDT_CLOUD_RUN_SERVICE_ACCOUNT", "").strip() \
        or f"pdt-runner@{project}.iam.gserviceaccount.com"
    bucket = store_bucket(project)
    store = deployer_store(project, name) if app["storage"] else None

    builder = builder_email(project)
    builds = build_bucket(project)
    sid = secret_id(name)
    console.status(f"Checking current state in project {console.value(project)} "
                   f"({console.value(region)})...")
    with console.waiting("reading: resources"), ThreadPoolExecutor(READ_THREADS) as pool:
        repository_read = submit(pool, repository_or_none, project, region, repo)
        accounts_read = submit(pool, service_accounts, project)
        builds_read = submit(pool, bucket_or_none, builds) if cloud else None
        bucket_read = submit(pool, bucket_or_none, bucket) if store else None
        other_read = submit(pool, other_profile, app, project, region)
        job_read = submit(pool, run_or_none, "jobs", job, region, project)
        scheduler_read = submit(
            pool, rest_json, f"{SCHEDULER_API}/projects/{project}/locations/{region}/jobs/{job}",
            lambda: read_json_or_none("scheduler", "jobs", "describe", job,
                                      "--location", region, "--project", project))
        secret_read = submit(pool, secret_or_none, project, sid)
        value_read = None if keeps_secret() else submit(pool, secret_value, project, sid)
        repository = repository_read()
        require_managed(repository, f"Artifact Registry repository {console.value(repo)}")
        repo_exists = repository is not None
        accounts = accounts_read()
        service_account = next((item for item in accounts if item.get("email") == sa), None)
        default_sa = f"pdt-runner@{project}.iam.gserviceaccount.com"
        if (service_account is not None and sa == default_sa
                and not service_account_owned(service_account)):
            fail(f"service account {console.value(sa)} exists but is not managed by PDT")
        sa_exists = service_account is not None
        builder_exists = builds_exists = False
        if cloud:
            builder_account = next((item for item in accounts if item.get("email") == builder),
                                   None)
            if builder_account is not None and not builder_owned(builder_account):
                fail(f"service account {console.value(builder)} exists but is not managed by PDT")
            builder_exists = builder_account is not None
            described = owned_bucket(project, builds, builds_read())
            require_managed(described, f"bucket {console.value(builds)}")
            builds_exists = described is not None
        bucket_exists = False
        if store:
            described = owned_bucket(project, bucket, bucket_read())
            require_managed(described, f"bucket {console.value(bucket)}")
            bucket_exists = described is not None
        usage = (store.usage() if bucket_exists else (0, 0)) if store else None
        refuse_profile_change(app, other_read(), "deploy")
        run_job = job_read()
        require_managed(run_job, f"Cloud Run job {console.value(job)}")
        job_exists = run_job is not None
        deployed = (((run_job or {}).get("metadata") or {}).get("labels") or {}).get(BUILD_TAG)
        scheduler = scheduler_read()
        if scheduler is not None and not scheduler_owned(scheduler, name, project, region, sa):
            fail(f"Cloud Scheduler job {console.value(job)} exists but is not managed by PDT")
        sched_exists = scheduler is not None
        keep_paused(app, sched_exists, lambda: scheduler.get("state") == "PAUSED")
        secret = secret_read()
        require_managed(secret, f"Secret Manager secret {console.value(sid)}")
        current = value_read() if secret and value_read else None
        kept_secret = keeps_secret() and secret is not None
        values.update(registration_secrets(current))
        payload = json.dumps(values, sort_keys=True)
        secret_state = None
        if values:
            if secret is None:
                secret_state = "create"
            else:
                secret_state = "unchanged" if current == payload else "update"

    actions = [console.Markup(("use existing" if repo_exists else "create")
                              + f" Artifact Registry repo {console.value(repo)}")]
    set_cleanup = not cleanup_policies_set(repository)
    if set_cleanup:
        actions.append(console.Markup(f"set the clean-up policy of {console.value(repo)}: "
                                      f"{console.escape(CLEANUP_LINE)}"))
    if cloud:
        actions.append(console.Markup(("use existing" if builder_exists else "create")
                                      + f" service account {console.value(builder)} for "
                                      "Cloud Build"))
        actions.append(console.Markup(("use existing" if builds_exists else "create")
                                      + f" bucket {console.value(builds)} for the Cloud Build "
                                      "upload and log (objects deleted after 1 day)"))
        actions.append(console.Markup(f"allow {console.value(builder)} to push to "
                                      f"{console.value(repo)} and use bucket "
                                      f"{console.value(builds)}"))
    actions.append(image_action(app, console.Markup(
        f"build and push image {console.value(image)}"), "Cloud Build" if cloud else ""))
    if secret_state:
        actions.append(console.Markup(f"{secret_state} secret {console.value(sid)} "
                                      f"({secret_contents(values)}, as one json blob)"))
    if kept_secret:
        actions.append(console.Markup(f"keep secret {console.value(sid)} as it is"))
    if values:
        actions.append(console.Markup(f"allow {console.value(job)} to update its own secret "
                                      f"{console.value(sid)}"))
    actions.append(console.Markup(("use existing" if sa_exists else "create")
                                  + f" service account {console.value(sa)}"))
    if store:
        actions += store_plan_lines(f"bucket {console.value(bucket)}", bucket_exists, sa, name)
    actions.append(console.Markup(("update" if job_exists else "create")
                                  + f" Cloud Run job {console.value(job)}"))
    actions.append(console.Markup(("update" if sched_exists else "create")
                                  + f' Cloud Scheduler job {console.value(job)}: '
                                  f'"{console.value(cron)}" ({console.value(timezone)})'
                                  + (" (paused)" if app["pause"] else "")))
    cost = cost_estimate(project, region, cron, job, job_exists,
                         1 if values else 0, assume_yes, billing_confirmed,
                         store_usage=usage, currency=regions.local_currency())

    if plan_only:
        return show_plan(actions, cost)
    if not confirm(actions, assume_yes, cost):
        console.warn("Aborted; nothing was changed.")
        return DECLINED

    if not repo_exists:
        console.step(f"creating Artifact Registry repo {console.value(repo)}")
        run_quiet("artifacts", "repositories", "create", repo,
                  "--repository-format", "docker", "--location", region,
                  "--project", project, "--labels", "managed-by=pdt",
                  slow=f"creating: Artifact Registry repository {console.value(repo)}")
    if set_cleanup:
        set_cleanup_policies(project, region, repo)
    template = ((run_job or {}).get("spec", {}).get("template", {}).get("spec", {})
                .get("template", {}).get("spec", {}))
    pinned = (template.get("containers") or [{}])[0].get("image")

    def build(stage: Path) -> None:
        nonlocal pinned
        if cloud:
            ensure_builder(project, region, repo, builder, builds, builder_exists, builds_exists)
            cloud_build_image(stage, image, project, region, builder, builds)
        else:
            build_image(stage, image, region)
        pinned = pushed_image(image, project)
        if pinned is None:
            fail(f"Artifact Registry holds no image {console.value(image)} after the build")

    fingerprint = ensure_image(app, image, "linux/amd64", "Cloud Build" if cloud else "",
                               deployed, lambda: pushed_image(image, project) == pinned, build)
    if not sa_exists:
        if not sa.startswith("pdt-runner@"):
            fail(f"CLOUD_RUN_SERVICE_ACCOUNT {console.value(sa)} does not exist in project "
                 f"{console.value(project)}")
        console.step(f"creating service account {console.value(sa)}")
        run_quiet("iam", "service-accounts", "create", "pdt-runner",
                  "--project", project, "--display-name", "pdt job runner",
                  "--description", "Managed by PDT")
    if store:
        if not bucket_exists:
            console.step(f"creating bucket {console.value(bucket)}")
            run_quiet("storage", "buckets", "create", f"gs://{bucket}",
                      "--location", region, "--project", project,
                      "--uniform-bucket-level-access", "--public-access-prevention")
            run_quiet("storage", "buckets", "update", f"gs://{bucket}", "--update-labels",
                      ",".join(f"{key}={value}" for key, value in STORE_TAGS.items()))
        grant_store_access(bucket, name, sa)
    values = make_registration(values, {"provider": "google-cloud", "project": project,
                                        "region": region})
    payload = json.dumps(values, sort_keys=True)
    if secret_state:
        if secret_state == "create":
            console.step(f"creating secret {console.value(sid)}")
            run_quiet("secrets", "create", sid, "--project", project,
                      "--replication-policy", "automatic",
                      "--labels", "managed-by=pdt",
                      "--data-file", "-", data=payload)
        elif secret_state == "update":
            console.step(f"updating secret {console.value(sid)}")
            run_quiet("secrets", "versions", "add", sid, "--project", project,
                      "--data-file", "-", data=payload)
            destroy_old_secret_versions(project, sid)
    if values:
        run_quiet("secrets", "add-iam-policy-binding", sid, "--project", project,
                  "--member", f"serviceAccount:{sa}",
                  "--role", "roles/secretmanager.secretAccessor")
        run_quiet("secrets", "add-iam-policy-binding", sid, "--project", project,
                  "--member", f"serviceAccount:{sa}",
                  "--role", "roles/secretmanager.secretVersionManager")
    console.step(f"deploying Cloud Run job {console.value(job)}")
    args = ["run", "jobs", "deploy", job, "--image", pinned, "--region", region,
            "--project", project, "--service-account", sa, "--max-retries", "0",
            "--labels", f"managed-by=pdt,{BUILD_TAG}={fingerprint}"]
    if values or kept_secret:
        args += ["--set-secrets", f"PDT_ENV_JSON={sid}:latest"]
    env_vars = []
    if values or kept_secret:
        env_vars.append(f"PDT_ENV_SECRET_RESOURCE=projects/{project}/secrets/{sid}")
    if store:
        env_vars.append(f"PDT_STORAGE_URL={store.url}")
    if env_vars:
        args += ["--set-env-vars", ",".join(env_vars)]
    run_quiet(*args, slow=f"deploying: Cloud Run job {console.value(job)}")
    run_quiet("run", "jobs", "add-iam-policy-binding", job, "--region", region,
              "--project", project, "--member", f"serviceAccount:{sa}",
              "--role", "roles/run.invoker")
    console.step(f'scheduling {console.value(job)}: "{console.value(cron)}" '
                 f'({console.value(timezone)})')
    uri = (f"https://{region}-run.googleapis.com/apis/run.googleapis.com"
           f"/v1/namespaces/{project}/jobs/{job}:run")
    verb = "update" if sched_exists else "create"
    run_quiet("scheduler", "jobs", verb, "http", job,
              "--location", region, "--project", project,
              "--description", scheduler_description(name),
              "--schedule", cron, "--time-zone", timezone,
              "--uri", uri, "--http-method", "POST",
              "--oauth-service-account-email", sa)
    set_scheduler_paused(project, region, job, app["pause"])
    console.done(f"Deployed {console.value(name)}.")
    return 0


def destroy(app: dict, assume_yes: bool) -> int:
    name = app["name"]
    project, region = project_region(app)
    console.status("Checking your Google Cloud sign-in...")
    project = preflight(app, project, assume_yes)
    ensure_apis(project, assume_yes, DESTROY_APIS)
    job = f"pdt-{name}"
    repo = os.environ.get("PDT_ARTIFACT_REGISTRY_REPO", "").strip() or "pdt"
    image = f"{region}-docker.pkg.dev/{project}/{repo}/{name}"
    sa = os.environ.get("PDT_CLOUD_RUN_SERVICE_ACCOUNT", "").strip() \
        or f"pdt-runner@{project}.iam.gserviceaccount.com"
    default_sa = f"pdt-runner@{project}.iam.gserviceaccount.com"

    console.status(f"Checking current state in project {console.value(project)} "
                   f"({console.value(region)})...")
    with console.waiting("reading: resources"):
        scheduler = read_json_or_none(
            "scheduler", "jobs", "describe", job,
            "--location", region, "--project", project)
        delete_scheduler = scheduler_owned(scheduler, name, project, region, sa)
        if scheduler is not None and not delete_scheduler:
            console.note(f"Cloud Scheduler job {console.value(job)} is not managed by PDT; keeping it")
        refuse_profile_change(app, other_profile(app, project, region), "destroy")
        run_job = read_json_or_none(
            "run", "jobs", "describe", job,
            "--region", region, "--project", project)
        delete_job = managed_by_pdt(run_job)
        if run_job is not None and not delete_job:
            console.note(f"Cloud Run job {console.value(job)} is not managed by PDT; keeping it")
        sid = secret_id(name)
        secret = read_json_or_none("secrets", "describe", sid, "--project", project)
        delete_secret = managed_by_pdt(secret)
        if secret is not None and not delete_secret:
            console.note(f"Secret Manager secret {console.value(sid)} is not managed by PDT; "
                         "keeping it")
        repository = read_json_or_none(
            "artifacts", "repositories", "describe", repo,
            "--location", region, "--project", project)
        repository_owned = managed_by_pdt(repository)
        if repository is not None and not repository_owned:
            console.note(f"Artifact Registry repository {console.value(repo)} is not managed by PDT; "
                         "keeping it")
        images = []
        if repository_owned:
            images = list_json("artifacts", "docker", "images", "list",
                               f"{region}-docker.pkg.dev/{project}/{repo}",
                               "--include-tags", "--project", project)
        app_images = [item for item in images if image_name(item) == name]
        other_images = [item for item in images if image_name(item) != name]
        regional_jobs = list_json("run", "jobs", "list", "--region", region,
                                  "--project", project)
        other_regional_jobs = [
            item for item in regional_jobs if run_job_identity(item)[0] != job
        ]
        # The all-regions list can leave out a job that the regional list shows, so the jobs
        # in this region come from the regional list.
        other_region_jobs, jobs_incomplete = all_regions_run_list("jobs", project, region)
        other_project_jobs = other_regional_jobs + other_region_jobs
        other_jobs = [
            run_job_identity(item)[0]
            for item in other_project_jobs
            if managed_by_pdt(item) and run_job_identity(item)[0]
        ]
        service_account = service_account_or_none(project, sa)
        bucket = store_bucket(project)
        store = deployer_store(project, name) if app["storage"] else None
        store_present = store is not None and pdt_bucket(project, bucket) is not None
        revoke_folder = store_present and folder_grant_exists(bucket, name, sa)
        revoke_bucket = store_present and bucket_grant_exists(bucket, name, sa)
        revoke_grant = revoke_folder or revoke_bucket
        unmanaged_app_resource = ((scheduler is not None and not delete_scheduler)
                                  or (run_job is not None and not delete_job))
        delete_repo = (repository_owned and not other_regional_jobs and not other_images
                       and not unmanaged_app_resource)
        delete_image = bool(app_images) and not delete_repo
        granted = service_account_or_none(project, grant_email(GRANT_NAME, project)) is not None
        delete_sa = (sa == default_sa and service_account_owned(service_account)
                     and not other_project_jobs and not jobs_incomplete
                     and not unmanaged_app_resource and not granted)
        builder = builder_email(project)
        builder_account = service_account_or_none(project, builder)
        builds = build_bucket(project)
        builds_bucket = pdt_bucket(project, builds)
        # A web app is a Cloud Run service; it shares the builder and the build bucket.
        services, services_incomplete = pdt_services(project, region)
        if jobs_incomplete or services_incomplete:
            console.note("Some Cloud Run regions did not respond; keeping shared project resources")
        last_app = (not other_project_jobs and not services
                    and not jobs_incomplete and not services_incomplete
                    and not unmanaged_app_resource)
        delete_builder = last_app and builder_owned(builder_account) and not granted
        delete_builds = last_app and managed_by_pdt(builds_bucket)

    actions = []
    if revoke_grant:
        actions.append(console.Markup(f"remove {console.value(sa)} write access to "
                                      f"{console.value(f'{bucket}/{name}/')}"))
    if delete_scheduler:
        actions.append(console.Markup(f"delete Cloud Scheduler job {console.value(job)}"))
    if delete_job:
        actions.append(console.Markup(f"delete Cloud Run job {console.value(job)}"))
    if delete_secret:
        actions.append(console.Markup(f"delete secret {console.value(sid)}"))
    if delete_image:
        actions.append(console.Markup(f"delete Artifact Registry image {console.value(image)}"))
    if delete_repo:
        actions.append(console.Markup(f"delete Artifact Registry repository {console.value(repo)} "
                                      "(no other apps use it)"))
    if delete_sa:
        actions.append(console.Markup(f"delete service account {console.value(sa)} "
                                      "(no other apps use it)"))
    if delete_builder:
        actions.append(console.Markup(f"delete service account {console.value(builder)} "
                                      "(no other apps use it)"))
    if delete_builds:
        actions.append(console.Markup(f"delete bucket {console.value(builds)} and its objects "
                                      "(no other apps use it)"))
    kept = []
    if scheduler is not None and not delete_scheduler:
        kept.append(f"Cloud Scheduler job {console.value(job)}")
    if run_job is not None and not delete_job:
        kept.append(f"Cloud Run job {console.value(job)}")
    if secret is not None and not delete_secret:
        kept.append(f"Secret Manager secret {console.value(sid)}")
    if repository is not None and not delete_repo:
        kept.append(f"Artifact Registry repository {console.value(repo)}")
    if service_account is not None and not delete_sa:
        kept.append(f"service account {console.value(sa)}")
    if builder_account is not None and not delete_builder:
        kept.append(f"service account {console.value(builder)}")
    if builds_bucket is not None and not delete_builds:
        kept.append(f"bucket {console.value(builds)}")
    if store_present:
        kept.append(store_kept_line(f"bucket {console.value(bucket)}", store.usage()[0], name))
    for item in other_project_jobs:
        if managed_by_pdt(item):
            continue
        item_name, item_region = run_job_identity(item)
        if not item_name:
            continue
        label = f"Cloud Run job {console.value(item_name)}"
        if item_region:
            label += f" ({console.value(item_region)})"
        kept.append(label)
    if not actions:
        console.done(f"Nothing to remove for {console.value(name)} in project "
                     f"{console.value(project)}.")
        remaining = sorted(set(other_jobs))
        if remaining:
            console.note(f"PDT apps still deployed: "
                         f"{', '.join(console.value(app) for app in remaining)}.")
        if kept:
            console.heading("Still present:")
            for resource in kept:
                console.bullet(resource)
        return 0
    if revoke_grant:
        warn_if_locked(store, name)
    if not confirm(actions, assume_yes):
        console.warn("Aborted; nothing was changed.")
        return DECLINED

    if revoke_grant:
        revoke_store_access(bucket, name, sa, revoke_folder, revoke_bucket)
    if delete_scheduler:
        console.step(f"deleting Cloud Scheduler job {console.value(job)}")
        run_quiet("scheduler", "jobs", "delete", job,
                  "--location", region, "--project", project, "--quiet")
    if delete_job:
        console.step(f"deleting Cloud Run job {console.value(job)}")
        run_quiet("run", "jobs", "delete", job,
                  "--region", region, "--project", project, "--quiet",
                  slow=f"deleting: Cloud Run job {console.value(job)}")
    if delete_secret:
        if reads_registration():
            revoke_app_registration(project, sid)
        console.step(f"deleting secret {console.value(sid)}")
        run_quiet("secrets", "delete", sid, "--project", project, "--quiet")
    if delete_image:
        console.step(f"deleting Artifact Registry image {console.value(image)}")
        run_quiet("artifacts", "docker", "images", "delete", image,
                  "--delete-tags", "--project", project, "--quiet",
                  slow=f"deleting: Artifact Registry image {console.value(image)}")
    if delete_repo:
        console.step(f"deleting Artifact Registry repository {console.value(repo)}")
        run_quiet("artifacts", "repositories", "delete", repo,
                  "--location", region, "--project", project, "--quiet",
                  slow=f"deleting: Artifact Registry repository {console.value(repo)}")
    if delete_sa:
        console.step(f"deleting service account {console.value(sa)}")
        run_quiet("iam", "service-accounts", "delete", sa,
                  "--project", project, "--quiet")
    if delete_builder:
        console.step(f"deleting service account {console.value(builder)}")
        run_quiet("iam", "service-accounts", "delete", builder,
                  "--project", project, "--quiet")
    if delete_builds:
        console.step(f"deleting bucket {console.value(builds)}")
        run_quiet("storage", "rm", "--recursive", f"gs://{builds}/", "--project", project,
                  slow=f"deleting: bucket {console.value(builds)}")
    console.done(f"Removed {console.value(name)} from project {console.value(project)}.")
    remaining = sorted(set(other_jobs))
    if remaining:
        console.note(f"PDT apps still deployed: "
                     f"{', '.join(console.value(app) for app in remaining)}.")
    if kept:
        console.heading("Still present:")
        for resource in kept:
            console.bullet(resource)
    elif not remaining:
        console.done("Nothing remains.")
    return 0


def storage(app: dict, rest: list[str], assume_yes: bool) -> int:
    project, region = project_region(app)
    project = preflight(app, project, assume_yes)
    pdt_bucket(project, store_bucket(project))
    return storage_cli.run(deployer_store(project, app["name"]), app, rest, assume_yes,
                           f"https://console.cloud.google.com/storage/browser/"
                           f"{store_bucket(project)}/{app['name']}?project={project}",
                           list_runs=lambda: list_runs(project, region, f"pdt-{app['name']}"))


def execution_run(execution: dict) -> runs_cli.Run:
    metadata = execution.get("metadata") or {}
    execution_id = str(execution.get("name") or metadata.get("name") or "").rsplit("/", 1)[-1]
    status = execution.get("status") or {}
    started = datetime.datetime.fromisoformat(status.get("startTime") or metadata["creationTimestamp"])
    completion = status.get("completionTime")
    if not completion:
        return runs_cli.Run(execution_id, started, None, "running")
    ended = datetime.datetime.fromisoformat(completion)
    completed = next((c for c in status.get("conditions") or [] if c.get("type") == "Completed"), None)
    status_text = "succeeded" if (completed or {}).get("status") == "True" else "failed"
    return runs_cli.Run(execution_id, started, ended, status_text)


def list_runs(project: str, region: str, job: str) -> list[runs_cli.Run]:
    executions = describe_json("run", "jobs", "executions", "list", "--job", job,
                               "--region", region, "--project", project)
    if not executions:
        return []
    found = [execution_run(execution) for execution in executions]
    found.sort(key=lambda run: run.started, reverse=True)
    codes = exit_codes(project, job, len(found))
    for run in found:
        run.exit_code = codes.get(run.id)
    return found


def exit_codes(project: str, job: str, count: int) -> dict[str, int]:
    entries = describe_json(
        "logging", "read",
        f'resource.type="cloud_run_job" AND resource.labels.job_name="{job}" AND '
        f'textPayload:"{runs_cli.EXIT_MARKER}"',
        "--project", project, "--limit", str(max(count, 1))) or []
    codes = {}
    for entry in entries:
        execution_id = (entry.get("labels") or {}).get("run.googleapis.com/execution_name")
        code = runs_cli.exit_code([runs_cli.parse_line(entry.get("textPayload") or "", None)])
        if execution_id and code is not None:
            codes[execution_id] = code
    return codes


def execution_filter(execution_id: str) -> str:
    """The two logs leave out Cloud Run's own entries, such as its audit entry."""
    return (f'resource.type="cloud_run_job" AND '
            f'labels."run.googleapis.com/execution_name"="{execution_id}" AND '
            f'(log_id("run.googleapis.com/stdout") OR log_id("run.googleapis.com/stderr"))')


def entry_line(entry: dict) -> runs_cli.Line:
    time = datetime.datetime.fromisoformat(entry["timestamp"]) if entry.get("timestamp") else None
    payload = entry.get("jsonPayload")
    if payload is not None and "message" in payload:
        # A tail entry gives a json number as a float: 3.0 where the store gives 3.
        payload = {key: int(value) if isinstance(value, float) and value.is_integer() else value
                   for key, value in payload.items()}
        # Cloud Logging moves a json line's severity out of the payload into the entry.
        return runs_cli.json_line({**payload, "severity": entry.get("severity", "")}, time)
    return runs_cli.parse_line(entry.get("textPayload") or json.dumps(payload), time)


def read_lines(project: str, execution_id: str,
               since: datetime.datetime | None = None) -> list[runs_cli.Line]:
    """Every line the execution's container wrote from `since` on. With no --limit,
    gcloud reads every page. A read that fails warns, so it does not look like a log with no lines."""
    after = "" if since is None else f' AND timestamp>="{since.isoformat()}"'
    proc = gcloud("logging", "read", execution_filter(execution_id) + after,
                  "--project", project, "--order", "asc", "--format=json")
    if proc.returncode != 0:
        console.warn_once("Cloud Logging did not return the lines of "
                          f"{console.value(execution_id)}: {console.escape(proc.stderr.strip())}")
        return []
    entries = json.loads(proc.stdout or "null")
    if not entries:
        return []
    return [entry_line(entry) for entry in entries]


def tail_entries(project: str, log_filter: str, stop: threading.Event) -> Iterator[dict]:
    """Opens a Cloud Logging tail at once, until `stop`; its entries end after
    runs_cli.STREAM_QUIET quiet seconds."""
    from google.api_core.exceptions import GoogleAPICallError
    from google.cloud.logging_v2.services.logging_service_v2 import LoggingServiceV2Client
    from google.cloud.logging_v2.types import LogEntry, TailLogEntriesRequest
    from google.oauth2.credentials import Credentials
    from google.protobuf import json_format

    token = gcloud("auth", "print-access-token")
    if token.returncode != 0:
        raise runs_cli.StreamError(token.stderr.strip() or "gcloud gave no access token")
    client = LoggingServiceV2Client(credentials=Credentials(token.stdout.strip()))
    found = queue.Queue()

    def requests():
        yield TailLogEntriesRequest(resource_names=[f"projects/{project}"], filter=log_filter,
                                    buffer_window=TAIL_BUFFER)
        # The server ends the tail once the requests end.
        stop.wait()

    def receive():
        try:
            for response in client.tail_log_entries(requests()):
                for entry in response.entries:
                    found.put(json_format.MessageToDict(LogEntry.pb(entry)))
        except GoogleAPICallError as exc:
            found.put(runs_cli.StreamError(exc.message))
        finally:
            found.put(None)

    # The call waits for the first entry, so it runs beside the store reads.
    threading.Thread(target=receive, daemon=True).start()

    def entries():
        while True:
            try:
                item = found.get(timeout=runs_cli.STREAM_QUIET)
            except queue.Empty:
                return
            if item is None:
                return
            if isinstance(item, runs_cli.StreamError):
                raise item
            yield item
    return entries()


def stream_lines(project: str, run: runs_cli.Run, follow: bool) -> Iterator[runs_cli.Line]:
    """With `follow`, the store's lines and then each line of a live tail."""
    if not follow:
        yield from read_lines(project, run.id)
        return
    stop = threading.Event()
    tail = tail_entries(project, execution_filter(run.id), stop)
    try:
        yield from runs_cli.store_and_tail(lambda since: read_lines(project, run.id, since),
                                           (entry_line(entry) for entry in tail), HOLD)
    finally:
        stop.set()


def runs(app: dict, rest: list[str], assume_yes: bool) -> int:
    project, region = project_region(app)
    project = preflight(app, project, assume_yes)
    job = f"pdt-{app['name']}"
    return runs_cli.runs(lambda: list_runs(project, region, job), app["name"], rest,
                         page=f"https://console.cloud.google.com/run/jobs/details/{region}/{job}"
                              f"/executions?project={project}")


def logs(app: dict, rest: list[str], assume_yes: bool,
         new: Callable[[runs_cli.Run], bool] | None = None) -> int:
    project, region = project_region(app)
    project = preflight(app, project, assume_yes)
    job = f"pdt-{app['name']}"
    return runs_cli.logs(lambda: list_runs(project, region, job),
                         lambda run, since: read_lines(project, run.id, since), app["name"], rest,
                         store="Cloud Logging", delay=runs_cli.LOG_DELAY, hold=HOLD,
                         stream=lambda run, follow: stream_lines(project, run, follow), new=new,
                         place=runs_cli.LogPlace(
                             "Cloud Logging", f"project {project}, by execution name", "Execution",
                             lambda runs: [run.id for run in runs],
                             lambda: job_logs_url(project, region, job),
                             lambda execution: "https://console.cloud.google.com/logs/query;query="
                             f"{urllib.parse.quote(execution_filter(execution), safe='')}"
                             f"?project={project}"))


def pause(app: dict, paused: bool, assume_yes: bool) -> int:
    project, region = project_region(app)
    project = preflight(app, project, assume_yes)
    job = f"pdt-{app['name']}"
    set_scheduler_paused(project, region, job, paused)
    console.done(f"{'Paused' if paused else 'Unpaused'} {console.value(app['name'])}: "
                 f"Cloud Scheduler job {console.value(job)} is "
                 f"{'PAUSED' if paused else 'ENABLED'}.")
    return 0


MR_ENV_NAMES = ("PDT_RUN_ID", "PDT_APP_ARGS")
# `gcloud topic escaping`: a value may hold a comma, and PDT_APP_ARGS holds no control character.
ENV_DELIMITER = "\x1f"


def mr_job_args(run_job: dict, iid: str) -> tuple[str, list[str], list[str]]:
    spec = (run_job.get("spec", {}).get("template", {}).get("spec", {})
            .get("template", {}).get("spec", {}))
    container = (spec.get("containers") or [{}])[0]
    skipped = (lifecycle.TRIGGER_ENV, lifecycle.MR_IID_ENV, *MR_ENV_NAMES)
    values, secrets = [], []
    for var in container.get("env") or []:
        if var.get("name") in skipped:
            continue
        reference = (var.get("valueFrom") or {}).get("secretKeyRef")
        if reference:
            secrets.append(f"{var['name']}={reference['name']}:{reference.get('key') or 'latest'}")
        else:
            values.append(f"{var['name']}={var.get('value', '')}")
    values += [f"{lifecycle.TRIGGER_ENV}={lifecycle.MR_TRIGGER}", f"{lifecycle.MR_IID_ENV}={iid}"]
    values += [f"{name}={os.environ[name]}" for name in MR_ENV_NAMES if os.environ.get(name)]
    return spec.get("serviceAccountName") or "", values, secrets


def mr_run(app: dict, assume_yes: bool, iid: str) -> int:
    stop_on_sigterm()
    name = app["name"]
    project, region = project_region(app)
    project = preflight(app, project, assume_yes)
    job = f"pdt-{name}"
    mr_job = f"{job}-mr{iid}"
    run_job = read_json_or_none("run", "jobs", "describe", job, "--region", region,
                                "--project", project)
    if run_job is None:
        fail(f"{console.value(name)} has no Cloud Run job {console.value(job)}; deploy it first.")
    account, values, secrets = mr_job_args(run_job, iid)
    repo = os.environ.get("PDT_ARTIFACT_REGISTRY_REPO", "").strip() or "pdt"
    image = f"{region}-docker.pkg.dev/{project}/{repo}/{name}-mr{iid}:latest"
    cloud = build_in_cloud(app, "Cloud Build", "linux/amd64")

    def build(stage: Path) -> None:
        if cloud:
            builder, builds = builder_email(project), build_bucket(project)
            ensure_builder(project, region, repo, builder, builds,
                           service_account_or_none(project, builder) is not None,
                           pdt_bucket(project, builds) is not None)
            cloud_build_image(stage, image, project, region, builder, builds)
        else:
            build_image(stage, image, region)

    created = finished = False
    try:
        ensure_image(app, image, "linux/amd64", "Cloud Build" if cloud else "", None,
                     lambda: False, build)
        args = ["run", "jobs", "create", mr_job, "--image", image, "--region", region,
                "--project", project, "--max-retries", "0", "--labels", "managed-by=pdt",
                "--set-env-vars", f"^{ENV_DELIMITER}^" + ENV_DELIMITER.join(values)]
        if account:
            args += ["--service-account", account]
        if secrets:
            args += ["--set-secrets", ",".join(secrets)]
        run_quiet(*args, slow=f"creating: Cloud Run job {console.value(mr_job)}")
        created = True
        output = run_quiet("run", "jobs", "execute", mr_job, "--region", region, "--project",
                           project, "--wait", "--format=json",
                           slow=f"running: Cloud Run job {console.value(mr_job)}")
        finished = True
        try:
            execution = execution_run(json.loads(output or "null") or {})
        except (ValueError, KeyError):
            fail(f"Cloud Run gave no execution of {console.value(mr_job)}.")
        for line in read_lines(project, execution.id):
            runs_cli.print_line(line)
        return 0 if execution.status == "succeeded" else 1
    finally:
        ignore_sigterm()
        if created and not finished:
            for run in list_runs(project, region, mr_job):
                if run.status == "running":
                    run_quiet("run", "jobs", "executions", "cancel", run.id, "--region", region,
                              "--project", project, "--quiet")
        if created:
            run_quiet("run", "jobs", "delete", mr_job, "--region", region, "--project", project,
                      "--quiet")
        run_quiet("artifacts", "docker", "images", "delete", image, "--project", project,
                  "--delete-tags", "--quiet")
        console.done(f"Deleted Cloud Run job {console.value(mr_job)} and image "
                     f"{console.value(image)}.")


def kill(app: dict, assume_yes: bool) -> int:
    project, region = project_region(app)
    project = preflight(app, project, assume_yes)
    job = f"pdt-{app['name']}"
    running = [run for run in list_runs(project, region, job) if run.status == "running"]
    for run in running:
        run_quiet("run", "jobs", "executions", "cancel", run.id, "--region", region,
                  "--project", project, "--quiet",
                  slow=f"stopping: Cloud Run execution {console.value(run.id)}")
        console.done(f"Stopped execution {console.value(run.id)} of {console.value(app['name'])}.")
    if not running:
        console.say(f"No execution of {console.value(app['name'])} runs.")
    return 0


def start(app: dict, assume_yes: bool, follow: bool = False) -> int:
    project, region = project_region(app)
    project = preflight(app, project, assume_yes)
    job = f"pdt-{app['name']}"
    output = run_quiet("run", "jobs", "execute", job, "--region", region,
                       "--project", project, "--async", "--format=json",
                       f"--update-env-vars={lifecycle.TRIGGER_ENV}=manual",
                       slow=f"starting: Cloud Run job {console.value(job)}")
    try:
        execution = json.loads(output or "null")
    except ValueError:
        execution = None
    name = ((execution or {}).get("metadata") or {}).get("name")
    console.done(f"Started {console.value(app['name'])}: Cloud Run execution "
                 f"{console.value(name)}." if name
                 else f"Started {console.value(app['name'])}.")
    if not follow:
        return 0
    return logs(app, ["--follow"], assume_yes, new=lambda run: run.id == name)


GRANT_NAME = "pdt-autoidm"
# Cloud Run, Artifact Registry, Cloud Build, and Cloud Scheduler do not support resource
# attributes in IAM conditions (docs.cloud.google.com/iam/docs/conditions-resource-attributes),
# so these roles hold for the whole project. A build can act only as pdt-builder or pdt-runner,
# the two accounts the grant gets roles/iam.serviceAccountUser on, except in a project whose
# first build ran before Cloud Build changed its default account: there a build that names no
# account runs as the legacy Cloud Build account, and only an organization policy stops that.
GRANT_ROLES = ("roles/run.admin", "roles/cloudscheduler.admin", "roles/artifactregistry.admin",
               "roles/secretmanager.viewer", "roles/cloudbuild.builds.editor",
               "roles/iam.serviceAccountViewer", "roles/serviceusage.serviceUsageConsumer",
               "roles/logging.viewer", "projects/PROJECT_ID/roles/pdtAutoidmSecretCreate")
# IAM checks a secret create on the project, so a condition on the secret name cannot limit it.
# The unconditional role holds only that one permission, and it reads no secret.
GRANT_CUSTOM_ROLES = {
    "pdtAutoidmSecretCreate": ("secretmanager.secrets.create",),
    "pdtAutoidmSecretPolicy": ("secretmanager.secrets.getIamPolicy",
                               "secretmanager.secrets.setIamPolicy"),
}
GRANT_RUNNER = "pdt-runner"
# Each role with the condition that limits it to pdt's own resources. PROJECT_NUMBER stands for
# the project number, which a secret's resource name holds, and PROJECT_ID for the project ID.
GRANT_CONDITIONAL_ROLES = (
    ("roles/storage.admin", "pdt buckets",
     'resource.name.startsWith("projects/_/buckets/pdt-")'),
    ("roles/secretmanager.secretAccessor", "pdt secrets",
     'resource.name.startsWith("projects/PROJECT_NUMBER/secrets/pdt-")'),
    ("roles/secretmanager.editor", "pdt secrets",
     'resource.name.startsWith("projects/PROJECT_NUMBER/secrets/pdt-")'),
    ("projects/PROJECT_ID/roles/pdtAutoidmSecretPolicy", "pdt secrets",
     'resource.name.startsWith("projects/PROJECT_NUMBER/secrets/pdt-")'),
)


def grant_email(name: str, project: str) -> str:
    return f"{name}@{project}.iam.gserviceaccount.com"


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "gcloud":
        try:
            binary = gcloud_sdk.ensure_gcloud()
        except gcloud_sdk.GcloudError as e:
            fail(console.escape(str(e)))
        return subprocess.run([binary, *sys.argv[2:]]).returncode
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",
                        choices=("deploy", "destroy", "login", "storage", "secrets", "runs", "logs",
                                 "pause", "unpause", "start", "kill", "mr-run"))
    parser.add_argument("app")
    parser.add_argument("rest", nargs="*")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--plan", action="store_true")
    args = parser.parse_intermixed_args()
    try:
        app = config.merged_app(args.app)
    except config.ConfigError as exc:
        fail(console.escape(str(exc)))
    config.load_env(app["dir"])
    if args.command == "login":
        return relogin(args.yes)
    if args.command == "storage":
        return storage(app, args.rest, args.yes)
    if app["app_profile"] == "web":
        from pdt import deploy_google_cloud_web as web_module
        return web_module.command(app, args.command, args.rest, args.yes, args.plan)
    if args.command == "runs":
        return runs(app, args.rest, args.yes)
    if args.command == "logs":
        return logs(app, args.rest, args.yes)
    if args.command in ("pause", "unpause"):
        return pause(app, args.command == "pause", args.yes)
    if args.command == "start":
        return start(app, args.yes, "--follow" in args.rest)
    if args.command == "kill":
        return kill(app, args.yes)
    if args.command == "mr-run":
        return mr_run(app, args.yes, args.rest[0])
    if args.command == "secrets":
        return secrets(app, args.rest[0], args.yes, *args.rest[1:])
    if args.command == "deploy":
        return deploy(app, args.yes, args.plan)
    return destroy(app, args.yes)


if __name__ == "__main__":
    console.json_output()
    run_main(main)
