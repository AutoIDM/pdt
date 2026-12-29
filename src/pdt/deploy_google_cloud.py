#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.15"
# dependencies = [
#     "pyyaml",
#     "rich",
#     "python-dotenv",
#     "cryptography",
#     "pyjwt",
#     "certifi",
#     "backoff",
#     "gcsfs",
#     "fsspec",
#     "google-cloud-storage",
#     "google-auth",
#     "google-cloud-logging==3.17.0",
#     "duckdb",
# ]
# ///
"""Deploy an app to Google Cloud as a scheduled Cloud Run job.

Resources per app, created in the configured project/region:
  Cloud Run job          pdt-<app>      (labeled managed-by=pdt, pdt-build=<fingerprint>,
                                         pdt-deploy and pdt-secret=<target hashes>)
  Cloud Scheduler job    pdt-<app>      (triggers the Run job)
  Secret Manager secret  pdt-<app>-env  (all env vars as one json blob)
  Service account        pdt-job-<app>  (the job runs as it; the
                         PDT_CLOUD_RUN_SERVICE_ACCOUNT env var names another)
Shared across apps:
  Artifact Registry repo PDT_ARTIFACT_REGISTRY_REPO env var, default "pdt"
  Storage bucket         pdt-data-<suffix> (kept after destroy; one managed
                         folder per app, each job may list and write only
                         its own, and read the folders its storage.read names)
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
With no gcloud installed and a key file in GOOGLE_APPLICATION_CREDENTIALS,
pdt signs in with that file through google-auth and downloads gcloud only
when a step runs it. A read or a change goes over the Google REST API with
the token pdt holds; on a failure it runs the same command through gcloud,
which waits out an API that was enabled a moment ago and names the problem.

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
import copy
import datetime
import hashlib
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
from pdt import sizes
from pdt import lifecycle
from pdt import regions
from pdt.deploy import DECLINED, confirm, show_plan
from pdt.deploy_common import (
    BUILD_TAG, DEPLOY_TAG, SECRET_TAG, STORE_TAGS, CostEstimate, build_in_cloud, cached_price,
    cancel_registration, convert_from_usd, ensure_image, fail, fetch_json, gather_secrets,
    held_registration, ignore_sigterm, image_action, job_target, keep_paused, keeps_secret,
    make_registration, only_secrets_changed, reads_registration, registration_secrets,
    report_job_page, require_start_jobs, run_build, run_main, run_secrets, secret_contents,
    skip_unchanged, ssh_build_args, stop_on_sigterm, store_cost_label, store_kept_line, store_name,
    store_plan_lines, store_suffix, target_labels, warn_if_locked)
from pdt import runs_cli
from pdt import storage_cli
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
READ_ROLE = "roles/storage.objectViewer"
SECRET_ROLES = ("roles/secretmanager.secretAccessor", "roles/secretmanager.secretVersionManager")
# A label or annotation that Cloud Run or gcloud sets, which a deploy keeps as it is.
SYSTEM_KEY = re.compile(r"[^/]*(googleapis\.com|knative\.dev)/")
JOB_READY_SECONDS = 120
JOB_SA_DISPLAY_NAME = "pdt job runner"
SA_ID_MAX = 30
# pdt 0.1.15 and earlier ran every job as this one account. A deploy moves the job to its
# own account, and deletes this one when no other job runs as it.
SHARED_RUNNER = "pdt-runner"

CLOUD_BUILD_API = "cloudbuild.googleapis.com"
BUILDER = "pdt-builder"
BUILDER_DISPLAY_NAME = "pdt image builder"
WEB_DISPLAY_NAME = "pdt web app"
BUILD_BUCKET_PREFIX = "pdt-build"
BUILD_PUSH_ROLE = "roles/artifactregistry.writer"
# Cloud Build writes the log to a user-created bucket only with Storage Admin:
# https://docs.cloud.google.com/build/docs/securing-builds/store-manage-build-logs
BUILD_BUCKET_ROLE = "roles/storage.admin"
BUILD_LIFECYCLE = {"rule": [{"action": {"type": "Delete"}, "condition": {"age": 1}}]}
# The image repository deletes an image that has no tag once it is 7 days old, and keeps the
# 2 newest of each image whatever their age. Each deploy tags the image it deploys `latest`.
CLEANUP_POLICIES = [
    {"name": "pdt-delete-untagged", "action": {"type": "Delete"},
     "condition": {"tagState": "untagged", "olderThan": "7d"}},
    {"name": "pdt-keep-newest", "action": {"type": "Keep"},
     "mostRecentVersions": {"keepCount": 2}},
]
CLEANUP_LINE = "delete untagged images after 7 days, keep the 2 newest of each image"
# A refusal to let the signed-in account act as a service account.
ACT_AS = re.compile(r"actAs|act as", re.I)
# What the deployer needs to submit a build as the builder, keyed by what the
# refusal names: (marker in the error, role, what to grant it on).
BUILD_SUBMIT_ROLES = (
    (ACT_AS, "roles/iam.serviceAccountUser", "service account"),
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
RUN_API = "https://run.googleapis.com/apis"
ASSUMED_RUN_MINUTES = 5.0
RECENT_RUNS = 3
# Measured in October 2026: Cloud Logging showed a line 27 s after the write.
HOLD = datetime.timedelta(seconds=30)
# The live tail sorts what it holds this long; with its 2 s default, a line came 9 s late.
TAIL_BUFFER = datetime.timedelta(seconds=10)


# A freshly enabled API reports SERVICE_DISABLED for a few minutes, Cloud
# Scheduler reports ABORTED when a job changed a moment ago, and IAM says a
# service account created a moment ago does not exist. When two deploys change one
# IAM policy at the same time, Artifact Registry answers ABORTED and Cloud Storage
# HTTPError 412, and a new read and write succeeds; IAM refuses more service accounts
# than its per-minute quota allows. All of these pass, so every gcloud call waits them out.
TRANSIENT = re.compile(r"SERVICE_DISABLED|ABORTED|Service account \S+ does not exist"
                       r"|HTTPError 412|quota has been reached .* per minute")
# Cloud Scheduler answers NOT_FOUND, and Cloud Run refuses to act as an account it says "may not
# exist", for a service account created a moment ago, so a call that uses an account this deploy
# created waits that out too.
NEW_ACCOUNT_TRANSIENT = re.compile(f"{TRANSIENT.pattern}|NOT_FOUND"
                                   r"|denied on service account \S+ \(or it may not exist\)")
RETRY_WAITS = (10, 20, 40, 60, 60, 60)
POLICY_RETRY_WAITS = (0.5, 1, 2, 4)
POLICY_CONFLICTS = (409, 412)
# gcloud hands out a token that stays valid for 300 s or more
# (_CREDENTIALS_EXPIRY_WINDOW in googlecloudsdk/core/credentials/store.py).
TOKEN_REUSE_SECONDS = 240
ACCESS_TOKEN = ("", 0.0)
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
KEY_CREDENTIALS = None
TOKEN_LOCK = threading.Lock()
GCLOUD_READY = False
# `gcloud ... --set-env-vars` splits on commas unless the value starts with ^<delimiter>^.
ENV_DELIMITER = "|"


def gcloud(*args: str, data: str | None = None, slow: str = "",
           transient: re.Pattern = TRANSIENT) -> subprocess.CompletedProcess:
    stdin = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
    with console.wait_on(console.value("pdt gcloud " + " ".join(args[:4])), "done",
                         slow, result=False) as wait:
        for seconds in (*RETRY_WAITS, None):
            proc = subprocess.run([gcloud_path(), *args], capture_output=True, text=True, **stdin)
            if proc.returncode == 0:
                return proc
            if seconds is None or not transient.search(proc.stderr):
                wait.end = ""
                return proc
            title = re.search(r"serviceTitle: (.+)", proc.stderr)
            what = title.group(1).strip() if title else "Google Cloud"
            wait.now(f"{console.escape(what)} is not ready yet")
            time.sleep(seconds)


def run_quiet(*args: str, data: str | None = None, slow: str = "",
              transient: re.Pattern = TRANSIENT) -> str:
    proc = gcloud(*args, data=data, slow=slow, transient=transient)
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
    fail(f"{console.value(command)} failed")


def list_json(*args: str) -> list:
    return json.loads(run_quiet(*args, "--format=json") or "[]")


class ApiReadError(Exception):
    """A Google API read failed in a way that the same read through gcloud may get past.
    `status` is the HTTP status of the answer, or 0 when no answer came."""

    def __init__(self, url: str, status: int = 0, message: str = ""):
        super().__init__(url)
        self.status = status
        # Google's own words for the failure (error.message of the answer), or "".
        self.message = message


def error_message(exc: urllib.error.HTTPError) -> str:
    """error.message of a Google API error answer, cut to one short line, or ""."""
    try:
        body = json.loads(exc.read() or b"{}")
    except (OSError, ValueError, http.client.HTTPException):
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return " ".join(str(message).split())[:400] if message else ""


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


def api_json(url: str, data: bytes | None = None, method: str | None = None):
    """The answer of the Google API at `url`, read with the token pdt holds, or None when the API
    answers 404. `method` is the HTTP method when it is not GET, or POST with `data`. Raises
    ApiReadError on any other failure. It sends one request and prints nothing, so a read in a
    worker thread is silent; the gcloud fallback waits out a busy API and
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
        request = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {access_token()}", "Content-Type": "application/json"})
        try:
            with API_OPENER.open(request, timeout=30) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as exc:
            answer = (None if exc.code == 404
                      else ApiReadError(url, exc.code, error_message(exc)))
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


def rest_write(url: str, body: dict, fallback: Callable, method: str | None = None):
    """The answer of the Google API to `body` sent to `url`, or, when the API refuses it or does
    not find the resource, `fallback()`: the same change through gcloud, which waits out an API
    that was enabled a moment ago and prints the reason, such as the role the user lacks."""
    try:
        answer = api_json(url, json.dumps(body).encode(), method)
    except ApiReadError:
        answer = None
    if answer is None:
        main_thread_only()
        return fallback()
    return answer


def change_policy(url: str, member: str, roles: tuple[str, ...], add: bool) -> bool:
    """Adds `member` to each of `roles` in the IAM policy of the resource at `url`, or with
    `add` False removes it, and writes the policy only when that changes it. False when the
    resource does not exist. Two apps that deploy at the same time can change one policy, so a
    write that meets a newer policy (409, or 412 from Cloud Storage) reads it again and retries.
    Raises ApiReadError on any other failure."""
    storage = url.startswith(STORAGE_API)
    read_url = (f"{url}/iam?optionsRequestedPolicyVersion=3" if storage
                else f"{url}:getIamPolicy?options.requestedPolicyVersion=3")
    for seconds in (*POLICY_RETRY_WAITS, None):
        policy = api_json(read_url)
        if policy is None:
            return False
        bindings = policy.get("bindings") or []
        changed = False
        for role in roles:
            binding = next((item for item in bindings
                            if item.get("role") == role and not item.get("condition")), None)
            members = (binding or {}).get("members") or []
            if add and member not in members:
                if binding is None:
                    bindings.append({"role": role, "members": [member]})
                else:
                    binding["members"] = [*members, member]
                changed = True
            elif not add and member in members:
                binding["members"] = [item for item in members if item != member]
                changed = True
        if not changed:
            return True
        policy["bindings"] = [item for item in bindings if item.get("members")]
        try:
            if storage:
                written = api_json(f"{url}/iam", json.dumps(policy).encode(), "PUT")
            else:
                written = api_json(f"{url}:setIamPolicy", json.dumps({"policy": policy}).encode())
        except ApiReadError as exc:
            if exc.status not in POLICY_CONFLICTS or seconds is None:
                raise
            time.sleep(seconds)
            continue
        if written is None:
            raise ApiReadError(url, 404)
        return True


def write_all(changes: list[tuple[Callable, Callable]]) -> None:
    """Runs the REST call of each (call, fallback) pair at the same time. A call that fails or
    returns False runs its fallback, the same change through gcloud, in this thread and in list
    order, so its wait lines and errors print in that order."""
    if not changes:
        return
    access_token()
    with ThreadPoolExecutor(READ_THREADS) as pool:
        futures = [pool.submit(call) for call, _ in changes]
        for future, (_, fallback) in zip(futures, changes):
            try:
                done = future.result()
            except (ApiReadError, NeedsMainThread):
                done = False
            if not done:
                fallback()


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


def run_url(kind: str, name: str, region: str, project: str) -> str:
    group = "serving.knative.dev" if kind == "services" else "run.googleapis.com"
    return (f"https://{region}-run.googleapis.com/apis/{group}/v1/namespaces/{project}"
            f"/{kind}/{name}")


def run_or_none(kind: str, name: str, region: str, project: str) -> dict | None:
    """The Cloud Run job or service (`kind` jobs or services) as `gcloud run describe` shows it."""
    return rest_json(run_url(kind, name, region, project),
                     lambda: read_json_or_none("run", kind, "describe", name, "--region", region,
                                               "--project", project))


def run_labels(resource: dict | None) -> dict:
    return ((resource or {}).get("metadata") or {}).get("labels") or {}


def run_job_body(current: dict | None, job: str, project: str, image: str, sa: str,
                 labels: dict[str, str], env_vars: list[tuple[str, str]], sid: str,
                 size: sizes.Size) -> dict | None:
    """The Cloud Run job that `gcloud run jobs deploy` makes from `current` (None for a new job)
    with these flags and the vCPU and memory of `size`, or None when `current` already is that
    job. As with gcloud, the env vars that hold a value, or those from secret `sid`, stay as
    they are when the deploy sets none of that kind, and each label and annotation of Cloud Run
    stays."""
    body = copy.deepcopy(current) if current else {
        "apiVersion": "run.googleapis.com/v1", "kind": "Job",
        "metadata": {"name": job, "namespace": project}}
    body.pop("status", None)
    metadata = body.setdefault("metadata", {})
    metadata.pop("resourceVersion", None)
    template = body.setdefault("spec", {}).setdefault("template", {})
    task = template.setdefault("spec", {}).setdefault("template", {}).setdefault("spec", {})
    if not task.get("containers"):
        task["containers"] = [{}]
    container = task["containers"][0]
    env = container.get("env") or []
    value_env = [item for item in env if "valueFrom" not in item]
    secret_env = [item for item in env if "valueFrom" in item]
    if env_vars:
        value_env = [{"name": key, "value": value} for key, value in env_vars]
    if sid:
        secret_env = [{"name": "PDT_ENV_JSON",
                       "valueFrom": {"secretKeyRef": {"key": "latest", "name": sid}}}]
    found_labels = {key: value for key, value in (metadata.get("labels") or {}).items()
                    if key not in (DEPLOY_TAG, SECRET_TAG)}
    template_labels = (template.get("metadata") or {}).get("labels") or {}
    # As Cloud Run writes a size: vCPU in thousandths ("1000m"), memory in MiB ("512Mi"); so a
    # job already at this size compares equal as text.
    size_limits = {"cpu": f"{int(size.cpu * 1000)}m", "memory": f"{size.memory_mib}Mi"}
    limits = (container.get("resources") or {}).get("limits") or {}
    new_labels = {**{key: value for key, value in found_labels.items() if SYSTEM_KEY.match(key)},
                  **labels}
    new_template_labels = {**{key: value for key, value in template_labels.items()
                              if SYSTEM_KEY.match(key)}, **labels}
    if (current and container.get("image") == image and task.get("serviceAccountName") == sa
            and task.get("maxRetries") == 0 and env == value_env + secret_env
            and found_labels == new_labels and template_labels == new_template_labels
            and size_limits.items() <= limits.items()):
        return None
    container["image"] = image
    container.setdefault("resources", {})["limits"] = {**limits, **size_limits}
    container["env"] = value_env + secret_env
    task["serviceAccountName"] = sa
    task["maxRetries"] = 0
    metadata["labels"] = new_labels
    template.setdefault("metadata", {})["labels"] = new_template_labels
    return body


def wait_for_job(job: str, region: str, project: str, written: dict) -> None:
    """Waits, as `gcloud run jobs deploy` does, until Cloud Run has checked the job it answered
    with `written`, and stops the deploy when Cloud Run says that the job cannot run."""
    generation = (written.get("metadata") or {}).get("generation")
    deadline = time.monotonic() + JOB_READY_SECONDS
    resource = written
    while True:
        status = resource.get("status") or {}
        ready = next((condition for condition in status.get("conditions") or []
                      if condition.get("type") == "Ready"), {})
        if status.get("observedGeneration") == generation and ready.get("status") != "Unknown":
            break
        if time.monotonic() > deadline:
            fail(f"Cloud Run did not finish checking job {console.value(job)} in "
                 f"{console.value(JOB_READY_SECONDS)} s; run the deploy again")
        time.sleep(0.5)
        resource = run_or_none("jobs", job, region, project) or {}
    if ready.get("status") == "False":
        fail(f"Cloud Run cannot run job {console.value(job)}: "
             f"{console.escape(ready.get('message') or ready.get('reason') or '')}; fix the "
             "problem and re-run the deploy")


def scheduler_matches(found: dict | None, schedule: dict) -> bool:
    """Whether the Cloud Scheduler job `found` already starts the Cloud Run job as `schedule`
    says, so the deploy writes nothing to it."""
    if found is None:
        return False
    target = found.get("httpTarget") or {}
    wanted = schedule["httpTarget"]
    return (all(found.get(key) == schedule[key] for key in ("description", "schedule", "timeZone"))
            and target.get("uri") == wanted["uri"]
            and target.get("httpMethod") == wanted["httpMethod"]
            and (target.get("oauthToken") or {}).get("serviceAccountEmail")
            == wanted["oauthToken"]["serviceAccountEmail"])


def deployed_labels(kind: str, name: str, region: str, project: str) -> dict:
    """The labels of the Cloud Run job or service, from one REST read, or {} when it does not
    exist or the read failed. Runs before ensure_apis, so a disabled API is no error here."""
    with console.waiting(f"reading: Cloud Run {console.escape(kind[:-1])} {console.value(name)}"):
        try:
            return run_labels(api_json(run_url(kind, name, region, project)))
        except ApiReadError:
            return {}


def record_deploy(kind: str, name: str, region: str, project: str,
                  target: dict[str, str]) -> None:
    resource = run_or_none(kind, name, region, project)
    if resource is None or not write_deploy_labels(kind, name, resource, region, project,
                                                   target):
        console.warn(f"Writing label {console.value(DEPLOY_TAG)} on Cloud Run "
                     f"{console.escape(kind[:-1])} {console.value(name)} failed, so the next "
                     "deploy deploys every resource again.")


def write_deploy_labels(kind: str, name: str, resource: dict, region: str, project: str,
                        target: dict[str, str]) -> bool:
    """Replace the Cloud Run job or service `resource`, as read, with `target` as its
    DEPLOY_TAG and SECRET_TAG, or with neither when `target` is {}. The spec stays the same,
    so Cloud Run makes no new revision. False when the write failed."""
    labels = {key: label for key, label in run_labels(resource).items()
              if key not in (DEPLOY_TAG, SECRET_TAG)} | target
    body = {**resource, "metadata": {**(resource.get("metadata") or {}), "labels": labels}}
    try:
        api_json(run_url(kind, name, region, project), json.dumps(body).encode(), "PUT")
    except ApiReadError:
        return False
    return True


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
    return config.can_prompt(None)


def gcloud_path() -> str:
    """The Google Cloud CLI, which pdt installs the first time a step needs it."""
    global GCLOUD, GCLOUD_READY
    if not GCLOUD_READY:
        main_thread_only()
        try:
            GCLOUD = gcloud_sdk.ensure_gcloud()
        except gcloud_sdk.GcloudError as e:
            fail(console.escape(str(e)))
        GCLOUD_READY = True
    return GCLOUD


def sign_in_with_key_file() -> bool:
    """Signs in with the key file in GOOGLE_APPLICATION_CREDENTIALS through google-auth, so a
    deploy downloads no Google Cloud CLI until a step runs gcloud; each gcloud command then uses
    the same file. False when no key file is set or the key file gives no token."""
    global KEY_CREDENTIALS
    import google.auth
    import google.auth.exceptions
    import google.auth.transport.requests

    key_file = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if key_file == "" or not Path(key_file).is_file():
        return False
    try:
        credentials, _ = google.auth.load_credentials_from_file(key_file,
                                                                scopes=[CLOUD_PLATFORM_SCOPE])
        credentials.refresh(google.auth.transport.requests.Request())
    except (google.auth.exceptions.GoogleAuthError, OSError, ValueError):
        return False
    console.status(f"Signed in to Google Cloud with {console.value(key_file)}.")
    KEY_CREDENTIALS = credentials
    os.environ["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"] = key_file
    return True


def have_credentials() -> bool:
    global ACCESS_TOKEN
    proc = subprocess.run([GCLOUD, "auth", "print-access-token"],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True)
    token = proc.stdout.strip() if proc.returncode == 0 else ""
    ACCESS_TOKEN = (token, time.monotonic())
    return token != ""


def access_token() -> str:
    global ACCESS_TOKEN
    if KEY_CREDENTIALS is not None:
        import google.auth.transport.requests

        with TOKEN_LOCK:
            if not KEY_CREDENTIALS.valid:
                KEY_CREDENTIALS.refresh(google.auth.transport.requests.Request())
            return KEY_CREDENTIALS.token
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
    """Signs in, and returns the project. With no Google Cloud CLI installed and a key file in
    GOOGLE_APPLICATION_CREDENTIALS, pdt signs in with that file and installs the CLI only when a
    step runs gcloud; a person who signed in with `gcloud auth login` has the CLI installed."""
    if gcloud_sdk.installed() or not sign_in_with_key_file():
        gcloud_path()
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
    gcloud_path()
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


def env_flag(pairs: list[tuple[str, str]]) -> str:
    """One --set-env-vars value whose values may hold commas (a JSON of folder URLs)."""
    return f"^{ENV_DELIMITER}^" + ENV_DELIMITER.join(f"{key}={value}" for key, value in pairs)


def store_condition(bucket: str, app_name: str) -> str:
    expression = f'resource.name.startsWith("projects/_/buckets/{bucket}/objects/{app_name}/")'
    return f"expression={expression},title=pdt-{app_name}"


def deployer_store(project: str, app_name: str) -> Store:
    from google.oauth2.credentials import Credentials

    return Store(store_url(store_bucket(project), app_name), Credentials(access_token()))


def folder_url(bucket: str, app_name: str) -> str:
    return f"{STORAGE_API}/b/{bucket}/managedFolders/{urllib.parse.quote(app_name + '/', safe='')}"


def store_usage(project: str, app_name: str) -> tuple[int, int]:
    """Object count and total bytes under the app folder, as Store.usage counts them, from the
    Cloud Storage object list; 0 and 0 when the bucket does not exist."""
    objects = rest_list(f"{STORAGE_API}/b/{store_bucket(project)}/o?prefix="
                        f"{urllib.parse.quote(app_name + '/', safe='')}"
                        "&fields=items(name,size),nextPageToken", "items", lambda: None)
    if objects is None:
        return deployer_store(project, app_name).usage()
    files = [item for item in objects if not str(item.get("name") or "").endswith("/")]
    return len(files), sum(int(item.get("size") or 0) for item in files)


def folder_policy(bucket: str, app_name: str) -> dict:
    """The IAM policy of the app's managed folder, or {} when pdt cannot read it."""
    return rest_json(f"{folder_url(bucket, app_name)}/iam?optionsRequestedPolicyVersion=3",
                     lambda: describe_json("storage", "managed-folders", "get-iam-policy",
                                           store_url(bucket, app_name))) or {}


def folder_grant_exists(bucket: str, app_name: str, sa: str) -> bool:
    policy = folder_policy(bucket, app_name)
    return any(binding.get("role") == STORE_ROLE
               and f"serviceAccount:{sa}" in (binding.get("members") or [])
               for binding in policy.get("bindings") or [])


def bucket_grant_exists(bucket: str, app_name: str, sa: str) -> bool:
    policy = rest_json(f"{STORAGE_API}/b/{bucket}/iam?optionsRequestedPolicyVersion=3",
                       lambda: describe_json("storage", "buckets", "get-iam-policy",
                                             f"gs://{bucket}")) or {}
    for binding in policy.get("bindings") or []:
        condition = binding.get("condition") or {}
        if (binding.get("role") == STORE_ROLE
                and condition.get("title") == f"pdt-{app_name}"
                and f"serviceAccount:{sa}" in (binding.get("members") or [])):
            return True
    return False


def ensure_folder(folder: str) -> None:
    """Create the managed folder unless it exists. The deploy of another app at the same time,
    as in `pdt deploy --all`, can create it between the read and the create."""
    if describe_json("storage", "managed-folders", "describe", folder) is not None:
        return
    proc = gcloud("storage", "managed-folders", "create", folder)
    if proc.returncode != 0 and "already exists" not in proc.stderr:
        console.say(console.escape(proc.stderr.strip()))
        fail(f"{console.value('pdt gcloud storage managed-folders create')} failed; fix the "
             "problem above and re-run the deploy")


def folder_grant(bucket: str, folder: str, sa: str, role: str) -> tuple[Callable, Callable]:
    """The REST call and the gcloud fallback (for write_all) that give `sa` `role` on the
    managed folder `folder`. The folder must exist to carry a grant, and another app may not
    have deployed yet, so each one creates the folder when it is missing."""
    member = f"serviceAccount:{sa}"

    def call() -> bool:
        if change_policy(folder_url(bucket, folder), member, (role,), True):
            return True
        try:
            api_json(f"{STORAGE_API}/b/{bucket}/managedFolders",
                     json.dumps({"name": f"{folder}/"}).encode())
        except ApiReadError as exc:
            # 409: another deploy created the folder a moment ago.
            if exc.status != 409:
                raise
        return change_policy(folder_url(bucket, folder), member, (role,), True)

    def fallback() -> None:
        url = store_url(bucket, folder)
        ensure_folder(url)
        run_quiet("storage", "managed-folders", "add-iam-policy-binding", url,
                  "--member", member, "--role", role)
    return call, fallback


def grant_store_access(bucket: str, app_name: str, sa: str) -> tuple[Callable, Callable]:
    console.step(f"granting {console.value(sa)} write access to "
                 f"{console.value(f'{bucket}/{app_name}/')}")
    return folder_grant(bucket, app_name, sa, STORE_ROLE)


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


def read_grant_exists(bucket: str, other: str, sa: str) -> bool | None:
    """Whether `sa` holds the read role on the folder of `other`, or None when its policy
    cannot be read for a reason other than a missing folder."""
    try:
        policy = api_json(f"{folder_url(bucket, other)}/iam?optionsRequestedPolicyVersion=3") or {}
    except ApiReadError:
        main_thread_only()
        proc = gcloud("storage", "managed-folders", "get-iam-policy", store_url(bucket, other),
                      "--format=json")
        if proc.returncode != 0:
            if not_found(proc.stderr):
                return False
            console.say(console.escape(proc.stderr.strip()))
            return None
        policy = json.loads(proc.stdout or "null") or {}
    return any(binding.get("role") == READ_ROLE
               and f"serviceAccount:{sa}" in (binding.get("members") or [])
               for binding in policy.get("bindings") or [])


def held_reads(bucket: str, sa: str, own: str) -> tuple[list[str], str]:
    """The app folders of the bucket, other than the app's own, on which `sa` holds the read
    role: what a deploy or a destroy must check, whatever the config says now. Also the folder
    whose policy could not be read, or ""; the list stops there, so it is incomplete. A bucket
    that does not exist holds none."""
    folders = rest_list(f"{STORAGE_API}/b/{bucket}/managedFolders", "items",
                        lambda: list_json("storage", "managed-folders", "list", f"gs://{bucket}/"))
    names = [str(folder.get("name") or "").rstrip("/") for folder in folders]
    others = [other for other in names if other and other != own]
    held = []
    with ThreadPoolExecutor(READ_THREADS) as pool:
        reads = [submit(pool, read_grant_exists, bucket, other, sa) for other in others]
        for other, read in zip(others, reads):
            found = read()
            if found is None:
                return held, other
            if found:
                held.append(other)
    return held, ""


def grant_store_read(bucket: str, other: str, sa: str) -> tuple[Callable, Callable]:
    console.step(f"granting {console.value(sa)} read access to "
                 f"{console.value(f'{bucket}/{other}/')}")
    return folder_grant(bucket, other, sa, READ_ROLE)


def revoke_store_read(bucket: str, other: str, sa: str) -> tuple[Callable, Callable]:
    console.step(f"removing {console.value(sa)} read access to "
                 f"{console.value(f'{bucket}/{other}/')}")
    member = f"serviceAccount:{sa}"
    return (lambda: change_policy(folder_url(bucket, other), member, (READ_ROLE,), False),
            lambda: run_quiet("storage", "managed-folders", "remove-iam-policy-binding",
                              store_url(bucket, other), "--member", member, "--role", READ_ROLE))


# What an app's account holds on each job its `permissions.start` names: the right to run the
# job as it is deployed. Not roles/run.jobsExecutorWithOverrides, which also changes the env vars
# of a run, and so could make the job hand over the secrets it holds.
START_ROLE = "roles/run.invoker"


def start_job_path(project: str, region: str, other: str) -> str:
    return f"projects/{project}/locations/{region}/jobs/pdt-{other}"


def start_targets(project: str, region: str, others: list[str]) -> dict[str, dict]:
    """PDT_START_TARGETS: the Cloud Run job of each app `pdt.utils.jobs.start` may start."""
    return {other: {"provider": "google-cloud", "job": start_job_path(project, region, other)}
            for other in others}


def held_starts(project: str, region: str, app_name: str, sa: str,
                required: bool = True) -> tuple[set[str], list[str]]:
    """The apps of the pdt Cloud Run jobs in `region`, and the other apps whose job `sa`, the
    account of `app_name`, may start (holds START_ROLE on): what a deploy or a destroy must
    check, whatever the config says. The role on its own job is the schedule's, never listed.
    When the app starts no job (`required` false) the reads go through the API only, and a
    failed read gives no jobs: there is nothing to check, and a grant left from before stays
    until a deploy reads it, so a deploy runs no gcloud fallback for a setting it does not use."""
    try:
        listed = regional_run_list(project, region, "jobs", "managed-by=pdt", required)
    except ApiReadError:
        return set(), []
    jobs = [run_job_identity(item)[0] for item in listed]
    jobs = [job for job in jobs if job.startswith("pdt-")]
    deployed = {job.removeprefix("pdt-") for job in jobs}
    if not sa:
        return deployed, []
    member = f"serviceAccount:{sa}"
    held = []

    def policy(job: str):
        url = (f"{run_job_iam(project, region, job)}:getIamPolicy"
               "?options.requestedPolicyVersion=3")
        if required:
            return rest_json(url, lambda: describe_json("run", "jobs", "get-iam-policy", job,
                                                        "--region", region,
                                                        "--project", project))
        try:
            return api_json(url)
        except ApiReadError:
            return None

    with ThreadPoolExecutor(READ_THREADS) as pool:
        reads = [submit(pool, policy, job) for job in jobs]
        for job, read in zip(jobs, reads):
            if job != f"pdt-{app_name}" and any(binding.get("role") == START_ROLE
                   and member in (binding.get("members") or [])
                   for binding in (read() or {}).get("bindings") or []):
                held.append(job.removeprefix("pdt-"))
    return deployed, held


def start_plan_lines(sa: str, starts: list[str], stale: list[str]) -> list:
    return ([console.Markup(f"allow {console.value(sa)} to start Cloud Run job "
                            f"{console.value(f'pdt-{other}')} ({console.value(START_ROLE)})")
             for other in starts]
            + [console.Markup(f"remove {console.value(sa)} access to start Cloud Run job "
                              f"{console.value(f'pdt-{other}')}") for other in stale])


def grant_start(project: str, region: str, other: str, sa: str) -> tuple[Callable, Callable]:
    job = f"pdt-{other}"
    console.step(f"allowing {console.value(sa)} to start Cloud Run job {console.value(job)}")
    member = f"serviceAccount:{sa}"
    return (lambda: change_policy(run_job_iam(project, region, job), member, (START_ROLE,), True),
            lambda: run_quiet("run", "jobs", "add-iam-policy-binding", job, "--region", region,
                              "--project", project, "--member", member, "--role", START_ROLE))


def revoke_start(project: str, region: str, other: str, sa: str) -> tuple[Callable, Callable]:
    job = f"pdt-{other}"
    console.step(f"removing {console.value(sa)} access to start Cloud Run job "
                 f"{console.value(job)}")
    member = f"serviceAccount:{sa}"
    return (lambda: change_policy(run_job_iam(project, region, job), member, (START_ROLE,), False),
            lambda: run_quiet("run", "jobs", "remove-iam-policy-binding", job, "--region",
                              region, "--project", project, "--member", member, "--role",
                              START_ROLE))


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


def scheduler_owned(resource: dict | None, app_name: str, project: str, region: str) -> bool:
    """A scheduler job pdt made: its description says so, or, made before pdt wrote one, it
    has no description and starts this app's Cloud Run job, whatever account it signs as."""
    if resource is None:
        return False
    if resource.get("description") == scheduler_description(app_name):
        return True
    target = resource.get("httpTarget") or {}
    expected_uri = (f"https://{region}-run.googleapis.com/apis/run.googleapis.com"
                    f"/v1/namespaces/{project}/jobs/pdt-{app_name}:run")
    return resource.get("description") in (None, "") and target.get("uri") == expected_uri


def service_account_owned(resource: dict | None) -> bool:
    return resource is not None and resource.get("displayName") == JOB_SA_DISPLAY_NAME


def run_account_owned(resource: dict | None) -> bool:
    """An account pdt made for apps to run as: pdt-runner, a job's pdt-job-<app>, or a web
    app's pdt-web-<app>."""
    return service_account_owned(resource) or (
        resource is not None
        and str(resource.get("displayName") or "").startswith(
            (f"{JOB_SA_DISPLAY_NAME} ", f"{WEB_DISPLAY_NAME} ")))


def job_service_account_id(app_name: str) -> str:
    """pdt-job-<app>; a name past the 30-character limit keeps its first 25 characters and
    ends with a hash of the whole name, so two long names do not meet."""
    account = "pdt-job-" + re.sub(r"[^a-z0-9-]", "-", app_name.lower())
    if len(account) <= SA_ID_MAX:
        return account
    return f"{account[:SA_ID_MAX - 5]}-{hashlib.sha256(app_name.encode()).hexdigest()[:4]}"


def job_service_account(project: str, app_name: str) -> str:
    return f"{job_service_account_id(app_name)}@{project}.iam.gserviceaccount.com"


def job_service_account_owned(resource: dict | None, app_name: str) -> bool:
    return (resource is not None
            and resource.get("displayName") == f"{JOB_SA_DISPLAY_NAME} {app_name}")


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


def secret_value(project: str, sid: str, required: bool = True) -> str | None:
    """The latest value of the secret, or None when it has none or could not be read. In a
    project with `managed_services` a failed read of a `required` value stops the command, so a
    deploy never drops the AutoIDM cloud registration in the secret."""
    describe = read_json_or_none if required and reads_registration() else describe_json
    answer = rest_json(f"{SECRET_API}/projects/{project}/secrets/{sid}/versions/latest:access",
                       lambda: describe("secrets", "versions", "access", "latest",
                                        "--secret", sid, "--project", project))
    if answer is None:
        return None
    # The API answers in standard base64 and gcloud's JSON in URL-safe base64.
    data = answer["payload"]["data"].replace("-", "+").replace("_", "/")
    return base64.b64decode(data).decode()


def build_image(stage: Path, image: str, region: str) -> None:
    # The gcloud credential helper works only with gcloud on the PATH, and
    # pdt's own copy may not be there, so docker logs in with an access
    # token, which is valid for 60 minutes:
    # https://docs.cloud.google.com/artifact-registry/docs/docker/authentication#token
    registry = f"https://{region}-docker.pkg.dev"
    if not google_host(registry):
        fail(f"pdt sends the Google Cloud access token only to Google API hosts, not to "
             f"{console.value(registry)}")
    token = access_token()
    run_build(["docker", "login", "--username", "oauth2accesstoken", "--password-stdin",
               registry], data=token, quiet=True)
    # Cloud Run runs only linux/amd64 images.
    run_build(["docker", "build", "--platform", "linux/amd64", *ssh_build_args(),
               "-t", image, str(stage)])
    run_build(["docker", "push", image])


def pushed_image(image: str, project: str) -> str | None:
    """`image` by the digest the registry holds for its tag, or None when it holds no such tag."""
    path, tag = image.rsplit(":", 1)
    host, image_project, repo, package = path.split("/", 3)
    try:
        found = api_json(f"{ARTIFACT_API}/projects/{image_project}/locations/"
                         f"{host.removesuffix('-docker.pkg.dev')}/repositories/{repo}/packages/"
                         f"{urllib.parse.quote(package, safe='')}/tags/{tag}")
    except ApiReadError:
        described = read_json_or_none("artifacts", "docker", "images", "describe", image,
                                      "--project", project)
        return ((described or {}).get("image_summary") or {}).get("fully_qualified_digest")
    version = (found or {}).get("version")
    return f"{path}@{version.rsplit('/', 1)[-1]}" if version else None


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
        [gcloud_path(), "builds", "submit", str(stage), "--config", str(build_config),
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


def run_job_iam(project: str, region: str, job: str) -> str:
    """The Cloud Run Admin API v2 address of a job, which holds its IAM policy."""
    return f"https://run.googleapis.com/v2/projects/{project}/locations/{region}/jobs/{job}"


def regional_run_list(project: str, region: str, kind: str, selector: str = "",
                      fallback: bool = True) -> list[dict]:
    """Every Cloud Run job, execution, or service (`kind`) in `region`, as `gcloud run ... list
    --format=json` shows them; `selector` is a label selector. With `fallback` false a failed
    API read raises ApiReadError instead of running gcloud."""
    group = "serving.knative.dev" if kind == "services" else "run.googleapis.com"
    url = f"https://{region}-run.googleapis.com/apis/{group}/v1/namespaces/{project}/{kind}"
    items = []
    page = ""
    try:
        while True:
            query = urllib.parse.urlencode({key: value for key, value in
                                            (("labelSelector", selector), ("continue", page))
                                            if value})
            answer = api_json(f"{url}?{query}" if query else url) or {}
            items += answer.get("items") or []
            page = (answer.get("metadata") or {}).get("continue") or ""
            if not page:
                return items
    except ApiReadError:
        if not fallback:
            raise
        main_thread_only()
        if kind == "executions":
            return describe_json("run", "jobs", "executions", "list", "--job",
                                 selector.removeprefix("run.googleapis.com/job="),
                                 "--region", region, "--project", project) or []
        return list_json("run", kind, "list", "--region", region, "--project", project)


def cloud_run_list(project: str, kind: str) -> tuple[list[dict], list[str], str]:
    """Every Cloud Run job, job execution, or service (`kind` "jobs", "executions", or
    "services") in the project, in every region; the regions that did not answer; and the error
    that stopped the list, or "". The REST call names the regions that did not answer;
    `gcloud run ... list` only warns."""
    group = "serving.knative.dev" if kind == "services" else "run.googleapis.com"
    token = access_token()
    items = []
    unreachable = []
    page = ""
    while True:
        query = f"?{urllib.parse.urlencode({'continue': page})}" if page else ""
        req = urllib.request.Request(f"{RUN_API}/{group}/v1/namespaces/{project}/{kind}{query}",
                                     headers={"Authorization": f"Bearer {token}"})
        try:
            data = fetch_json(req, timeout=60) or {}
        except Exception as exc:
            return items, unreachable, f"the list of Cloud Run {kind} failed: {exc}"
        items.extend(data.get("items") or [])
        unreachable.extend(data.get("unreachable") or [])
        page = (data.get("metadata") or {}).get("continue") or ""
        if not page:
            return items, unreachable, ""


def remaining_deploys(project: str, kind: str, resource: str, region: str
                      ) -> tuple[list[dict], list[dict], str]:
    """The Cloud Run jobs and the services in the project, in every region, other than the
    `kind` ("jobs" or "services") `resource` in `region`, and why the two lists are incomplete,
    or "" when they are complete.

    The all-regions list can leave out a job or service that the list of `region` shows, so
    those in `region` come from that list, and no answer from `region` in the all-regions list
    leaves the two lists complete."""
    jobs, job_regions, job_error = cloud_run_list(project, "jobs")
    services, service_regions, service_error = cloud_run_list(project, "services")
    regions = sorted(set(job_regions + service_regions) - {region})
    reasons = [f"no answer from {', '.join(regions)}"] if regions else []
    reasons += [error for error in (job_error, service_error) if error]
    jobs = regional_run_list(project, region, "jobs") + other_region_items(jobs, region)
    services = regional_run_list(project, region, "services") + other_region_items(services, region)
    if kind == "jobs":
        jobs = [item for item in jobs if run_job_identity(item) != (resource, region)]
    else:
        services = [item for item in services if run_job_identity(item) != (resource, region)]
    return jobs, services, "; ".join(reasons)


def other_region_items(items: list, region: str) -> list:
    """The Cloud Run jobs or services of an all-regions list that are not in `region`."""
    return [item for item in items if run_job_identity(item)[1] != region]


def run_spec(item: dict) -> dict:
    """The container spec of a Cloud Run service, or the task spec of a job."""
    spec = ((item.get("spec") or {}).get("template") or {}).get("spec") or {}
    if "template" in spec:
        spec = (spec.get("template") or {}).get("spec") or {}
    return spec


def run_account(item: dict) -> str:
    """The service account a Cloud Run job or service runs as."""
    return run_spec(item).get("serviceAccountName") or ""


def deploy_uses(items: list[dict]) -> tuple[set[str], set[tuple[str, str]]]:
    """The accounts that `items` (Cloud Run jobs and services) run as, and the (account, folder)
    pairs of the storage they use: each one's own folder and each folder it mounts."""
    accounts = set()
    pairs = set()
    for item in items:
        account = run_account(item)
        accounts.add(account)
        pairs.add((account, run_job_identity(item)[0].removeprefix("pdt-")))
        for volume in run_spec(item).get("volumes") or []:
            attributes = (volume.get("csi") or {}).get("volumeAttributes") or {}
            for option in re.split(r"[,;]", str(attributes.get("mountOptions") or "")):
                if option.startswith("only-dir="):
                    pairs.add((account, option.removeprefix("only-dir=")))
    return accounts, pairs


def runs_hold(project: str, account: str) -> str:
    """Why `account` keeps its access: the list of runs of every job in the project, in every
    region, is incomplete, or a run as `account` has not ended. "" when neither holds. A run
    keeps the account it started with, whatever its job runs as now."""
    executions, unanswered, error = cloud_run_list(project, "executions")
    reasons = ([f"no answer from {', '.join(sorted(set(unanswered)))}"] if unanswered
               else []) + ([error] if error else [])
    if reasons:
        return (f"The list of Cloud Run job runs in the project is incomplete "
                f"({console.escape('; '.join(reasons))}); keeping {console.value(account)} "
                "and its access")
    if any(run_account(execution) == account
           and not (execution.get("status") or {}).get("completionTime")
           for execution in executions):
        return (f"A run as {console.value(account)} has not ended; {console.value(account)} "
                "keeps its access until the next deploy or destroy after the run ends")
    return ""


def secret_roles(project: str, sid: str, sa: str) -> list[str] | None:
    """The roles `sa` holds on secret `sid`, or None when the policy cannot be read."""
    try:
        policy = api_json(f"{SECRET_API}/projects/{project}/secrets/{sid}:getIamPolicy"
                          "?options.requestedPolicyVersion=3") or {}
    except ApiReadError:
        main_thread_only()
        proc = gcloud("secrets", "get-iam-policy", sid, "--project", project, "--format=json")
        if proc.returncode != 0:
            if not_found(proc.stderr):
                return []
            console.say(console.escape(proc.stderr.strip()))
            return None
        policy = json.loads(proc.stdout or "null") or {}
    return [binding.get("role") for binding in policy.get("bindings") or []
            if f"serviceAccount:{sa}" in (binding.get("members") or [])]


# CLEANUP_POLICIES as `gcloud artifacts repositories describe` shows them.
CLEANUP_POLICIES_SET = {
    "pdt-delete-untagged": {"action": "DELETE",
                            "condition": {"olderThan": "604800s", "tagState": "UNTAGGED"}},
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
    write_all([
        (lambda: change_policy(f"{ARTIFACT_API}/projects/{project}/locations/{region}"
                               f"/repositories/{repo}", member, (BUILD_PUSH_ROLE,), True),
         lambda: run_quiet("artifacts", "repositories", "add-iam-policy-binding", repo,
                           "--location", region, "--project", project,
                           "--member", member, "--role", BUILD_PUSH_ROLE)),
        (lambda: change_policy(f"{STORAGE_API}/b/{bucket}", member, (BUILD_BUCKET_ROLE,), True),
         lambda: run_quiet("storage", "buckets", "add-iam-policy-binding", f"gs://{bucket}",
                           "--member", member, "--role", BUILD_BUCKET_ROLE))])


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
    """The mean length of the RECENT_RUNS newest runs that ended. `gcloud run jobs executions
    list` sorts the same way: runs that have not started first, then the newest start."""
    execs = sorted(regional_run_list(project, region, "executions", f"run.googleapis.com/job={job}"),
                   key=lambda item: ((item.get("status") or {}).get("startTime") is None,
                                     (item.get("status") or {}).get("startTime")
                                     or (item.get("metadata") or {}).get("creationTimestamp", "")),
                   reverse=True)[:RECENT_RUNS]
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


def cost_estimate(project: str, region: str, cron: str, job: str, size: sizes.Size,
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
        services = ["Cloud Run", "Cloud Scheduler", *(["Secret Manager"] if num_secrets else []),
                    *(["Cloud Storage"] if store_usage is not None else [])]

        def price(service: str, description: str, prefer: str = "") -> tuple[float, str]:
            def read() -> list:
                if not ids:
                    ids.update((s.get("displayName"), s.get("serviceId"))
                               for s in billing_list("services", "services", project))
                    found = [name for name in services if name in ids]
                    access_token()
                    with ThreadPoolExecutor(READ_THREADS) as pool:
                        skus.update(zip(found, pool.map(
                            lambda name: billing_list(f"services/{ids[name]}/skus", "skus",
                                                      project, currency), found)))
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
        run_cost = runs * seconds * (float(size.cpu) * cpu_price
                                     + size.memory_mib / 1024 * mem_price)
        sched_price, sched_unit = price("Cloud Scheduler", "Job")
        sched_cost = sched_price * per_month(sched_unit)
        items = [
            (f"Cloud Run job: ~{runs:.0f} runs x {basis} "
             f"x {size.describe()}", run_cost),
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
            in_usd = cost_estimate(project, region, cron, job, size, job_exists, num_secrets,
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
                return cost_estimate(project, region, cron, job, size,
                                     job_exists, num_secrets, assume_yes,
                                     billing_confirmed,
                                     attempt + 1, store_usage, currency, billing_wait)
        fail(f"could not calculate the required monthly cost estimate: "
             f"{console.escape(detail or str(exc))}")
    converted = "" if currency == "USD" else ", converted from USD by Google Cloud"
    return CostEstimate(items, f"{region} list prices{converted}, before free tiers",
                        "excludes Artifact Registry storage", currency)


def secret_grant(project: str, sid: str, sa: str, roles: tuple[str, ...],
                 add: bool) -> tuple[Callable, Callable]:
    """The REST call and the gcloud fallback (for write_all) that add `sa` to `roles` on secret
    `sid`, or with `add` False remove it."""
    member = f"serviceAccount:{sa}"

    def fallback() -> None:
        for role in roles:
            run_quiet("secrets", "add-iam-policy-binding" if add else "remove-iam-policy-binding",
                      sid, "--project", project, "--member", member, "--role", role)
    return (lambda: change_policy(f"{SECRET_API}/projects/{project}/secrets/{sid}", member, roles,
                                  add), fallback)


def add_secret_version(project: str, sid: str, payload: str) -> None:
    rest_write(f"{SECRET_API}/projects/{project}/secrets/{sid}:addVersion",
               {"payload": {"data": base64.b64encode(payload.encode()).decode()}},
               lambda: run_quiet("secrets", "versions", "add", sid, "--project", project,
                                 "--data-file", "-", data=payload))


def destroy_old_secret_versions(project: str, sid: str) -> None:
    """The job reads `latest`, and every older version is billed, so none is kept."""
    try:
        listed = api_json(f"{SECRET_API}/projects/{project}/secrets/{sid}/versions"
                          "?pageSize=100") or {}
        versions = sorted((version for version in listed.get("versions") or []
                           if version.get("state") != "DESTROYED"),
                          key=lambda version: version.get("createTime", ""), reverse=True)
        for version in versions[1:]:
            api_json(f"{SECRET_API}/{version['name']}:destroy", b"{}")
        return
    except ApiReadError:
        main_thread_only()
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
        add_secret_version(project, sid, json.dumps(values, sort_keys=True))
        destroy_old_secret_versions(project, sid)

    return run_secrets(action, app, current, write, assume_yes, name)


def deploy_secret(name: str, values: dict[str, str], region: str, project: str,
                  target: dict[str, str], assume_yes: bool, plan_only: bool) -> int:
    """The deploy of a job whose env values are its one change: a new version of its secret,
    which the job reads at the start of each run."""
    sid = secret_id(name)
    actions = [console.Markup(f"update secret {console.value(sid)} "
                              f"({secret_contents(values)}, as one json blob)")]
    if plan_only:
        return show_plan(actions)
    if not confirm(actions, assume_yes):
        console.warn("Aborted; nothing was changed.")
        return DECLINED
    console.step(f"updating secret {console.value(sid)}")
    add_secret_version(project, sid, json.dumps(values, sort_keys=True))
    destroy_old_secret_versions(project, sid)
    record_deploy("jobs", f"pdt-{name}", region, project, target)
    console.done(f"Deployed {console.value(name)}.")
    return 0


def deploy(app: dict, assume_yes: bool, plan_only: bool = False) -> int:
    name = app["name"]
    project, region = project_region(app)
    console.status("Checking your Google Cloud sign-in...")
    project = preflight(app, project, assume_yes)
    values = gather_secrets(app)
    job = f"pdt-{name}"
    report_job_page(f"https://console.cloud.google.com/run/jobs/details/{region}/{job}"
                    f"?project={project}")
    repo = os.environ.get("PDT_ARTIFACT_REGISTRY_REPO", "").strip() or "pdt"
    override = os.environ.get("PDT_CLOUD_RUN_SERVICE_ACCOUNT", "").strip()
    place = {"project": project, "region": region, "repo": repo, "service_account": override}
    deployed = deployed_labels("jobs", job, region, project)
    target = job_target(app, "linux/amd64", values, place, deployed)
    if skip_unchanged(app, deployed, target, plan_only):
        return 0
    if only_secrets_changed(deployed, target) and not reads_registration():
        return deploy_secret(name, values, region, project, target, assume_yes, plan_only)
    cloud = build_in_cloud(app, "Cloud Build", "linux/amd64")
    # A plan cannot read the project, or price it, before these APIs are on, so a plan enables
    # them the way --yes does. Enabling an API costs nothing.
    billing_confirmed = ensure_apis(project, assume_yes,
                                    (*APIS, CLOUD_BUILD_API) if cloud else APIS)

    cron = config.cron_expression(app["schedule"])
    timezone = app["timezone"]
    size = sizes.size(app, "google-cloud")
    image = f"{region}-docker.pkg.dev/{project}/{repo}/{name}:latest"
    sa = override or job_service_account(project, name)
    runner = f"{SHARED_RUNNER}@{project}.iam.gserviceaccount.com"
    bucket = store_bucket(project)
    store = app["storage"]
    needs_bucket = bool(store or app["storage_read"])

    builder = builder_email(project)
    builds = build_bucket(project)
    sid = secret_id(name)
    console.status(f"Checking current state in project {console.value(project)} "
                   f"({console.value(region)})...")
    with console.waiting("reading: resources"), ThreadPoolExecutor(READ_THREADS) as pool:
        repository_read = submit(pool, repository_or_none, project, region, repo)
        usage_read = submit(pool, store_usage, project, name) if store else None
        held_read = submit(pool, held_reads, bucket, sa, name) if not override else None
        starts_read = submit(pool, held_starts, project, region, name, "" if override else sa,
                             bool(app.get("permissions_start", [])))
        accounts_read = submit(pool, service_accounts, project)
        builds_read = submit(pool, bucket_or_none, builds) if cloud else None
        bucket_read = submit(pool, bucket_or_none, bucket)
        other_read = submit(pool, other_profile, app, project, region)
        job_read = submit(pool, run_or_none, "jobs", job, region, project)
        scheduler_read = submit(
            pool, rest_json, f"{SCHEDULER_API}/projects/{project}/locations/{region}/jobs/{job}",
            lambda: read_json_or_none("scheduler", "jobs", "describe", job,
                                      "--location", region, "--project", project))
        secret_read = submit(pool, secret_or_none, project, sid)
        value_read = (submit(pool, secret_value, project, sid)
                      if (values or reads_registration()) and not keeps_secret() else None)
        repository = repository_read()
        require_managed(repository, f"Artifact Registry repository {console.value(repo)}")
        repo_exists = repository is not None
        accounts = accounts_read()
        service_account = next((item for item in accounts if item.get("email") == sa), None)
        if (service_account is not None and not override
                and not job_service_account_owned(service_account, name)):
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
        described = bucket_read()
        if needs_bucket:
            described = owned_bucket(project, bucket, described)
            require_managed(described, f"bucket {console.value(bucket)}")
            bucket_exists = described is not None
        # With storage off, the bucket may still hold grants an earlier deploy made.
        bucket_present = described is not None
        usage = (usage_read() if bucket_exists else (0, 0)) if store else None
        refuse_profile_change(app, other_read(), "deploy")
        run_job = job_read()
        require_managed(run_job, f"Cloud Run job {console.value(job)}")
        job_exists = run_job is not None
        deployed = (((run_job or {}).get("metadata") or {}).get("labels") or {}).get(BUILD_TAG)
        leave_runner = job_exists and run_account(run_job) == runner != sa
        scheduler = scheduler_read()
        if scheduler is not None and not scheduler_owned(scheduler, name, project, region):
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
        # Every deploy removes what pdt-runner holds for this app and no remaining deploy that
        # runs as it uses, so a deploy that stopped halfway finishes the clean-up next time.
        runner_folder = runner_bucket = delete_runner = False
        runner_secret_roles, runner_job_roles = [], []
        runner_kept = ""
        runner_account = next((item for item in accounts if item.get("email") == runner), None)
        if runner != sa and service_account_owned(runner_account):
            deploys_read = submit(pool, remaining_deploys, project, "jobs", job, region)
            runner_roles_read = (submit(pool, secret_roles, project, sid, runner)
                                 if secret is not None else None)
            folder_read = (submit(pool, folder_grant_exists, bucket, name, runner)
                           if bucket_present else None)
            bucket_grant_read = (submit(pool, bucket_grant_exists, bucket, name, runner)
                                 if bucket_present else None)
            job_policy_read = (submit(pool, rest_json, f"{run_job_iam(project, region, job)}"
                                      ":getIamPolicy?options.requestedPolicyVersion=3",
                                      lambda: describe_json("run", "jobs", "get-iam-policy", job,
                                                            "--region", region, "--project",
                                                            project))
                               if job_exists else None)
            other_jobs, other_services, incomplete = deploys_read()
            same_app = {run_account(item) for item in [*other_jobs, *other_services]
                        if run_job_identity(item)[0] == job}
            held = None
            if not incomplete:
                held = (runner_roles_read()
                        if secret is not None and runner not in same_app else [])
            if incomplete:
                runner_kept = (f"The list of Cloud Run jobs and services in other regions is "
                               f"incomplete ({console.escape(incomplete)}); keeping "
                               f"{console.value(runner)} and its access")
            elif held is None:
                runner_kept = (f"Reading who may use secret {console.value(sid)} failed; "
                               f"keeping {console.value(runner)} and its access")
            else:
                used, pairs = deploy_uses([*other_jobs, *other_services])
                if bucket_present and (runner, name) not in pairs:
                    runner_folder = folder_read()
                    runner_bucket = bucket_grant_read()
                runner_secret_roles = held
                if job_exists:
                    policy = job_policy_read() or {}
                    runner_job_roles = [binding.get("role")
                                        for binding in policy.get("bindings") or []
                                        if f"serviceAccount:{runner}" in
                                        (binding.get("members") or [])]
                delete_runner = runner not in used and not any(
                    item.get("email") == grant_email(GRANT_NAME, project)
                    for item in accounts)
        runner_cleanup = bool(runner_folder or runner_bucket or runner_secret_roles
                              or runner_job_roles or delete_runner)
        held, unread = held_read() if bucket_present and not override else ([], "")
        if unread:
            fail(f"reading who may use {console.value(f'{bucket}/{unread}/')} failed; fix the "
                 "problem above and re-run the deploy")
        stale_reads = [other for other in held if other not in app["storage_read"]]
        start_jobs, held_start = starts_read()
        require_start_jobs(app, [other for other in app.get("permissions_start", [])
                                 if other not in start_jobs],
                           f"Cloud Run job in {region}", plan_only)
        stale_starts = [other for other in held_start if other not in app.get("permissions_start", [])]

    if runner_kept:
        console.note(runner_kept)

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
    if needs_bucket:
        lines = store_plan_lines(f"bucket {console.value(bucket)}", bucket_exists, sa, name)
        actions += lines if store else lines[:1]
    actions += [console.Markup(f"grant {console.value(sa)} read access to "
                               f"{console.value(f'{other}/')} in bucket {console.value(bucket)}")
                for other in app["storage_read"]]
    actions += [console.Markup(f"remove {console.value(sa)} read access to "
                               f"{console.value(f'{bucket}/{other}/')}")
                for other in stale_reads]
    actions += start_plan_lines(sa, app.get("permissions_start", []), stale_starts)
    actions.append(console.Markup(("update" if job_exists else "create")
                                  + f" Cloud Run job {console.value(job)} "
                                  f"({console.value(size.describe())})"
                                  + (f", which runs as {console.value(runner)} now, to run as "
                                     f"{console.value(sa)}" if leave_runner else "")))
    actions.append(console.Markup(("update" if sched_exists else "create")
                                  + f' Cloud Scheduler job {console.value(job)}: '
                                  f'"{console.value(cron)}" ({console.value(timezone)})'
                                  + (" (paused)" if app["pause"] else "")))
    later = f"after the update, if no run as {console.value(runner)} is in progress"
    if runner_folder or runner_bucket:
        actions.append(console.Markup(f"remove {console.value(runner)} write access to "
                                      f"{console.value(f'{bucket}/{name}/')} ({later})"))
    if runner_secret_roles:
        actions.append(console.Markup(f"remove {console.value(runner)} access to secret "
                                      f"{console.value(sid)} ({later})"))
    if runner_job_roles:
        actions.append(console.Markup(f"remove {console.value(runner)} access to Cloud Run job "
                                      f"{console.value(job)} ({later})"))
    if delete_runner:
        actions.append(console.Markup(f"delete service account {console.value(runner)} "
                                      f"(no other apps use it; {later})"))
    cost = cost_estimate(project, region, cron, job, size, job_exists,
                         1 if values else 0, assume_yes, billing_confirmed,
                         store_usage=usage, currency=regions.local_currency())

    if plan_only:
        return show_plan(actions, cost)
    if not confirm(actions, assume_yes, cost):
        console.warn("Aborted; nothing was changed.")
        return DECLINED

    if DEPLOY_TAG in run_labels(run_job) and not write_deploy_labels("jobs", job, run_job,
                                                                    region, project, {}):
        fail(f"removing label {console.value(DEPLOY_TAG)} from Cloud Run job "
             f"{console.value(job)} failed; nothing was changed. Run the deploy again.")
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
        if override:
            fail(f"CLOUD_RUN_SERVICE_ACCOUNT {console.value(sa)} does not exist in project "
                 f"{console.value(project)}")
        console.step(f"creating service account {console.value(sa)}")
        rest_write(f"{IAM_API}/projects/{project}/serviceAccounts",
                   {"accountId": job_service_account_id(name),
                    "serviceAccount": {"displayName": f"{JOB_SA_DISPLAY_NAME} {name}",
                                       "description": "Managed by PDT"}},
                   lambda: run_quiet("iam", "service-accounts", "create",
                                     job_service_account_id(name), "--project", project,
                                     "--display-name", f"{JOB_SA_DISPLAY_NAME} {name}",
                                     "--description", "Managed by PDT"))
    if needs_bucket and not bucket_exists:
        console.step(f"creating bucket {console.value(bucket)}")
        run_quiet("storage", "buckets", "create", f"gs://{bucket}",
                  "--location", region, "--project", project,
                  "--uniform-bucket-level-access", "--public-access-prevention")
        run_quiet("storage", "buckets", "update", f"gs://{bucket}", "--update-labels",
                  ",".join(f"{key}={value}" for key, value in STORE_TAGS.items()))
    write_all([*((grant_store_access(bucket, name, sa),) if store else ()),
               *(grant_store_read(bucket, other, sa) for other in app["storage_read"]),
               *(revoke_store_read(bucket, other, sa) for other in stale_reads),
               *(grant_start(project, region, other, sa) for other in app.get("permissions_start", [])),
               *(revoke_start(project, region, other, sa) for other in stale_starts)])
    values = make_registration(values, {"provider": "google-cloud", "project": project,
                                        "region": region})
    payload = json.dumps(values, sort_keys=True)
    if values:
        if secret_state == "create":
            console.step(f"creating secret {console.value(sid)}")
            rest_write(f"{SECRET_API}/projects/{project}/secrets?secretId={sid}",
                       {"replication": {"automatic": {}}, "labels": {"managed-by": "pdt"}},
                       lambda: run_quiet("secrets", "create", sid, "--project", project,
                                         "--replication-policy", "automatic",
                                         "--labels", "managed-by=pdt"))
            add_secret_version(project, sid, payload)
        elif secret_state == "update":
            console.step(f"updating secret {console.value(sid)}")
            add_secret_version(project, sid, payload)
            destroy_old_secret_versions(project, sid)
    if values:
        write_all([secret_grant(project, sid, sa, SECRET_ROLES, True)])
    env_vars = []
    if values or kept_secret:
        env_vars.append(("PDT_ENV_SECRET_RESOURCE", f"projects/{project}/secrets/{sid}"))
    if store:
        env_vars.append(("PDT_STORAGE_URL", store_url(bucket, name)))
    if app["storage_read"]:
        env_vars.append(("PDT_STORAGE_READ_URLS", json.dumps(
            {other: store_url(bucket, other) for other in app["storage_read"]}, sort_keys=True)))
    if app.get("permissions_start", []):
        env_vars.append(("PDT_START_TARGETS", json.dumps(
            start_targets(project, region, app.get("permissions_start", [])), sort_keys=True)))
    labels = {"managed-by": "pdt", BUILD_TAG: fingerprint}
    body = run_job_body(run_job, job, project, pinned, sa, labels, env_vars,
                        sid if values or kept_secret else "", size)

    def deploy_through_gcloud() -> None:
        args = ["run", "jobs", "deploy", job, "--image", pinned, "--region", region,
                "--project", project, "--service-account", sa, "--max-retries", "0",
                "--cpu", size.cpu_text(), "--memory", f"{size.memory_mib}Mi",
                "--labels", ",".join(f"{key}={value}" for key, value in labels.items())]
        if values or kept_secret:
            args += ["--set-secrets", f"PDT_ENV_JSON={sid}:latest"]
        if env_vars:
            args += ["--set-env-vars", env_flag(env_vars)]
        proc = gcloud(*args, slow=f"deploying: Cloud Run job {console.value(job)}",
                      transient=TRANSIENT if sa_exists else NEW_ACCOUNT_TRANSIENT)
        if proc.returncode != 0:
            console.say(console.escape(proc.stderr.strip()))
            if "PERMISSION_DENIED" in proc.stderr and ACT_AS.search(proc.stderr):
                fail(f"Cloud Run refused to run {console.value(job)} as {console.value(sa)} for "
                     f"your Google account; add the role "
                     f"{console.value('roles/iam.serviceAccountUser')} for your account on "
                     f"service account {console.value(sa)}")
            fail(f"{console.value('pdt gcloud ' + ' '.join(args[:4]))} failed; fix the problem "
                 "above and re-run the deploy")

    if body is None:
        console.done(f"Cloud Run job {console.value(job)} is unchanged; skipped the update.")
    else:
        console.step(f"deploying Cloud Run job {console.value(job)}")
        url = run_url("jobs", job, region, project)
        with console.waiting(f"deploying: Cloud Run job {console.value(job)}"):
            written = rest_write(url if job_exists else url.rsplit("/", 1)[0], body,
                                 deploy_through_gcloud, "PUT" if job_exists else None)
            if isinstance(written, dict):
                wait_for_job(job, region, project, written)
    uri = (f"https://{region}-run.googleapis.com/apis/run.googleapis.com"
           f"/v1/namespaces/{project}/jobs/{job}:run")
    schedule = {"description": scheduler_description(name), "schedule": cron,
                "timeZone": timezone, "httpTarget": {"uri": uri, "httpMethod": "POST",
                                                     "oauthToken": {"serviceAccountEmail": sa}}}
    changes = [(lambda: change_policy(run_job_iam(project, region, job), f"serviceAccount:{sa}",
                                      ("roles/run.invoker",), True),
                lambda: run_quiet("run", "jobs", "add-iam-policy-binding", job, "--region",
                                  region, "--project", project, "--member",
                                  f"serviceAccount:{sa}", "--role", "roles/run.invoker"))]
    if scheduler_matches(scheduler, schedule):
        console.done(f"Cloud Scheduler job {console.value(job)} is unchanged; skipped the "
                     "update.")
    else:
        console.step(f'scheduling {console.value(job)}: "{console.value(cron)}" '
                     f'({console.value(timezone)})')
        jobs_url = f"{SCHEDULER_API}/projects/{project}/locations/{region}/jobs"
        changes.append((
            (lambda: api_json(f"{jobs_url}/{job}?updateMask=description,schedule,timeZone,"
                              "httpTarget", json.dumps(schedule).encode(), "PATCH"))
            if sched_exists else
            (lambda: api_json(jobs_url, json.dumps(
                {"name": f"projects/{project}/locations/{region}/jobs/{job}",
                 **schedule}).encode())),
            lambda: run_quiet("scheduler", "jobs", "update" if sched_exists else "create",
                              "http", job, "--location", region, "--project", project,
                              "--description", scheduler_description(name),
                              "--schedule", cron, "--time-zone", timezone,
                              "--uri", uri, "--http-method", "POST",
                              "--oauth-service-account-email", sa,
                              transient=TRANSIENT if sa_exists else NEW_ACCOUNT_TRANSIENT)))
    write_all(changes)
    if ((scheduler or {}).get("state") == "PAUSED") != app["pause"]:
        set_scheduler_paused(project, region, job, app["pause"])
    if runner_cleanup:
        held_by_runs = runs_hold(project, runner)
        if held_by_runs:
            console.note(held_by_runs)
            runner_folder = runner_bucket = delete_runner = False
            runner_secret_roles, runner_job_roles = [], []
    if runner_folder or runner_bucket:
        revoke_store_access(bucket, name, runner, runner_folder, runner_bucket)
    removals = []
    if runner_secret_roles:
        console.step(f"removing {console.value(runner)} access to secret {console.value(sid)}")
        removals.append(secret_grant(project, sid, runner, tuple(runner_secret_roles), False))
    if runner_job_roles:
        console.step(f"removing {console.value(runner)} access to Cloud Run job "
                     f"{console.value(job)}")

        def remove_job_roles_through_gcloud() -> None:
            for role in runner_job_roles:
                run_quiet("run", "jobs", "remove-iam-policy-binding", job, "--region", region,
                          "--project", project, "--member", f"serviceAccount:{runner}",
                          "--role", role)

        removals.append((lambda: change_policy(run_job_iam(project, region, job),
                                               f"serviceAccount:{runner}",
                                               tuple(runner_job_roles), False),
                         remove_job_roles_through_gcloud))
    write_all(removals)
    if delete_runner:
        console.step(f"deleting service account {console.value(runner)}")
        run_quiet("iam", "service-accounts", "delete", runner, "--project", project, "--quiet")
    record_deploy("jobs", job, region, project,
                  target_labels(app, "linux/amd64", values, place))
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
    own = job_service_account(project, name)
    default_sa = f"{SHARED_RUNNER}@{project}.iam.gserviceaccount.com"

    console.status(f"Checking current state in project {console.value(project)} "
                   f"({console.value(region)})...")
    with console.waiting("reading: resources"):
        run_job = read_json_or_none(
            "run", "jobs", "describe", job,
            "--region", region, "--project", project)
        sa = ((run_account(run_job) if run_job else "")
              or os.environ.get("PDT_CLOUD_RUN_SERVICE_ACCOUNT", "").strip() or own)
        scheduler = read_json_or_none(
            "scheduler", "jobs", "describe", job,
            "--location", region, "--project", project)
        delete_scheduler = scheduler_owned(scheduler, name, project, region)
        if scheduler is not None and not delete_scheduler:
            console.note(f"Cloud Scheduler job {console.value(job)} is not managed by PDT; keeping it")
        refuse_profile_change(app, other_profile(app, project, region), "destroy")
        delete_job = managed_by_pdt(run_job)
        if run_job is not None and not delete_job:
            console.note(f"Cloud Run job {console.value(job)} is not managed by PDT; keeping it")
        sid = secret_id(name)
        secret = read_json_or_none("secrets", "describe", sid, "--project", project)
        secret_owned = managed_by_pdt(secret)
        if secret is not None and not secret_owned:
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
        other_project_jobs, other_services, incomplete = remaining_deploys(project, "jobs", job,
                                                                           region)
        other_jobs = [
            run_job_identity(item)[0]
            for item in other_project_jobs
            if managed_by_pdt(item) and run_job_identity(item)[0]
        ]
        services = [item for item in other_services if managed_by_pdt(item)]
        # The secret, the accounts, and the storage grants are the project's: each stays while
        # a remaining job or service, of any app in any region, runs as the account it serves.
        accounts, pairs = deploy_uses([*other_project_jobs, *other_services])
        same_app = [item for item in [*other_project_jobs, *services]
                    if managed_by_pdt(item) and run_job_identity(item)[0] == job]
        delete_secret = secret_owned and not same_app and not incomplete
        revoke_secret = ([] if delete_secret or not secret_owned or incomplete
                         or sa in {run_account(item) for item in same_app}
                         else secret_roles(project, sid, sa))
        secret_unread = revoke_secret is None
        # The account the job runs as, its pdt-job-<app> account, and pdt-runner, by email:
        # each goes when pdt made it and no remaining deploy runs as it.
        run_accounts = {email: service_account_or_none(project, email)
                        for email in dict.fromkeys((sa, own, default_sa))}
        bucket = store_bucket(project)
        store = deployer_store(project, name) if app["storage"] else None
        found_bucket = pdt_bucket(project, bucket) if store is not None else read_json_or_none(
            "storage", "buckets", "describe", f"gs://{bucket}")
        bucket_present = found_bucket is not None
        store_present = store is not None and bucket_present
        keep_grant = incomplete or secret_unread or (sa, name) in pairs
        revoke_folder = bucket_present and not keep_grant and folder_grant_exists(bucket, name, sa)
        revoke_bucket = bucket_present and not keep_grant and bucket_grant_exists(bucket, name, sa)
        revoke_grant = revoke_folder or revoke_bucket
        unmanaged_app_resource = ((scheduler is not None and not delete_scheduler)
                                  or (run_job is not None and not delete_job))
        delete_repo = (repository_owned and not other_regional_jobs and not other_images
                       and not unmanaged_app_resource)
        delete_image = bool(app_images) and not delete_repo
        granted = service_account_or_none(project, grant_email(GRANT_NAME, project)) is not None
        delete_accounts = [email for email, found in run_accounts.items()
                           if run_account_owned(found) and email not in accounts
                           and not unmanaged_app_resource and not incomplete
                           and not secret_unread
                           and not (granted and email == default_sa)]
        # The read grants go with each account destroy deletes, on every folder, this app's own
        # too (another app may have run as this account and read it); an account that stays,
        # such as a shared one or the one a job of this app in another region runs as, keeps them.
        # An account whose read grants cannot all be read stays, with what it holds.
        revoke_reads = []
        unread_reads = []
        for email in (list(delete_accounts) if bucket_present else []):
            held, unread = held_reads(bucket, email, "")
            if unread:
                unread_reads.append((email, unread))
                delete_accounts.remove(email)
            else:
                revoke_reads += [(email, other) for other in held]
        # The same for the jobs each such account may start (permissions.start).
        revoke_starts = [(email, other) for email in delete_accounts
                         for other in held_starts(project, region, name, email)[1]]
        if sa in {email for email, _ in unread_reads}:
            revoke_grant = revoke_folder = revoke_bucket = False
            revoke_secret = []
        builder = builder_email(project)
        builder_account = service_account_or_none(project, builder)
        builds = build_bucket(project)
        builds_bucket = pdt_bucket(project, builds)
        # A web app is a Cloud Run service; it shares the builder and the build bucket.
        last_app = (not other_project_jobs and not services
                    and not unmanaged_app_resource and not incomplete)
        delete_builder = last_app and builder_owned(builder_account) and not granted
        delete_builds = last_app and managed_by_pdt(builds_bucket)

    if incomplete:
        console.note(f"The list of Cloud Run jobs and services in other regions is incomplete "
                     f"({console.escape(incomplete)}); keeping what apps share across regions")
    if revoke_secret is None:
        console.note(f"Reading who may use secret {console.value(sid)} failed; keeping "
                     f"{console.value(sa)} and its access")
    for email, unread in unread_reads:
        console.note(f"Reading who may use {console.value(f'{bucket}/{unread}/')} failed; "
                     f"keeping {console.value(email)} and its access")
    actions = []
    if revoke_grant:
        actions.append(console.Markup(f"remove {console.value(sa)} write access to "
                                      f"{console.value(f'{bucket}/{name}/')}"))
    if revoke_secret:
        actions.append(console.Markup(f"remove {console.value(sa)} access to secret "
                                      f"{console.value(sid)}"))
    for email, other in revoke_reads:
        actions.append(console.Markup(f"remove {console.value(email)} read access to "
                                      f"{console.value(f'{bucket}/{other}/')}"))
    for email, other in revoke_starts:
        actions.append(console.Markup(f"remove {console.value(email)} access to start Cloud Run "
                                      f"job {console.value(f'pdt-{other}')}"))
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
    for email in delete_accounts:
        actions.append(console.Markup(
            f"delete service account {console.value(email)} (no other apps use it"
            + (f"; if no run as {console.value(email)} is in progress)" if email == default_sa
               else ")")))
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
    for email, found in run_accounts.items():
        if found is not None and email not in delete_accounts:
            kept.append(f"service account {console.value(email)}")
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
    if revoke_grant and store is not None:
        warn_if_locked(store, name)
    if not confirm(actions, assume_yes):
        console.warn("Aborted; nothing was changed.")
        return DECLINED

    if default_sa in delete_accounts or (sa == default_sa and (revoke_grant or revoke_secret)):
        held_by_runs = runs_hold(project, default_sa)
        if held_by_runs:
            console.note(held_by_runs)
            delete_accounts = [email for email in delete_accounts if email != default_sa]
            revoke_reads = [(email, other) for email, other in revoke_reads
                            if email != default_sa]
            revoke_starts = [(email, other) for email, other in revoke_starts
                             if email != default_sa]
            if sa == default_sa:
                revoke_grant = revoke_folder = revoke_bucket = False
                revoke_secret = []
    if revoke_grant:
        revoke_store_access(bucket, name, sa, revoke_folder, revoke_bucket)
    if revoke_secret:
        console.step(f"removing {console.value(sa)} access to secret {console.value(sid)}")
        for role in revoke_secret:
            run_quiet("secrets", "remove-iam-policy-binding", sid, "--project", project,
                      "--member", f"serviceAccount:{sa}", "--role", role)
    write_all([*(revoke_store_read(bucket, other, email) for email, other in revoke_reads),
               *(revoke_start(project, region, other, email) for email, other in revoke_starts)])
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
        registration = held_registration(lambda: secret_value(project, sid, required=False))
        console.step(f"deleting secret {console.value(sid)}")
        run_quiet("secrets", "delete", sid, "--project", project, "--quiet")
        cancel_registration(name, "google-cloud", registration)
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
    for email in delete_accounts:
        console.step(f"deleting service account {console.value(email)}")
        run_quiet("iam", "service-accounts", "delete", email,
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
    executions = read_json_or_none("run", "jobs", "executions", "list", "--job", job,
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


def history(app: dict, assume_yes: bool) -> runs_cli.RunHistory:
    project, region = project_region(app)
    project = preflight(app, project, assume_yes)
    job = f"pdt-{app['name']}"
    return runs_cli.RunHistory(
        lambda: list_runs(project, region, job),
        lambda run, since: read_lines(project, run.id, since),
        deployed=lambda: run_or_none("jobs", job, region, project) is not None,
        page=lambda: f"https://console.cloud.google.com/run/jobs/details/{region}/{job}"
                     f"/executions?project={project}",
        store="Cloud Logging", delay=runs_cli.LOG_DELAY, hold=HOLD,
        stream=lambda run, follow: stream_lines(project, run, follow),
        place=runs_cli.LogPlace(
            "Cloud Logging", f"project {project}, by execution name", "Execution",
            lambda runs: [run.id for run in runs],
            lambda: job_logs_url(project, region, job),
            lambda execution: "https://console.cloud.google.com/logs/query;query="
            f"{urllib.parse.quote(execution_filter(execution), safe='')}"
            f"?project={project}"))


def runs(app: dict, rest: list[str], assume_yes: bool) -> int:
    return runs_cli.runs(history(app, assume_yes), app["name"], rest)


def logs(app: dict, rest: list[str], assume_yes: bool,
         new: Callable[[runs_cli.Run], bool] | None = None) -> int:
    return runs_cli.logs(history(app, assume_yes), app["name"], rest, new=new)


def pause(app: dict, paused: bool, assume_yes: bool) -> int:
    project, region = project_region(app)
    project = preflight(app, project, assume_yes)
    job = f"pdt-{app['name']}"
    set_scheduler_paused(project, region, job, paused)
    console.done(f"{'Paused' if paused else 'Unpaused'} {console.value(app['name'])}: "
                 f"Cloud Scheduler job {console.value(job)} is "
                 f"{'PAUSED' if paused else 'ENABLED'}.")
    return 0


def deployed(app: dict, assume_yes: bool) -> int:
    project, region = project_region(app)
    project = preflight(app, project, assume_yes)
    found = read_json_or_none("run", "jobs", "describe", f"pdt-{app['name']}", "--region", region,
                              "--project", project)
    console.data(json.dumps(found is not None))
    return 0


MR_ENV_NAMES = ("PDT_RUN_ID", "PDT_APP_ARGS")
# `gcloud topic escaping`: a value may hold a comma, and PDT_APP_ARGS holds no control character.
MR_ENV_DELIMITER = "\x1f"


def mr_job_args(run_job: dict, iid: str) -> tuple[str, list[str], list[str], dict[str, str]]:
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
    limits = (container.get("resources") or {}).get("limits") or {}
    return spec.get("serviceAccountName") or "", values, secrets, limits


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
    account, values, secrets, limits = mr_job_args(run_job, iid)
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
                "--set-env-vars", f"^{MR_ENV_DELIMITER}^" + MR_ENV_DELIMITER.join(values)]
        for key in ("cpu", "memory"):
            if key in limits:
                args += [f"--{key}", limits[key]]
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
                                 "pause", "unpause", "start", "deployed", "kill", "mr-run"))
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
    if args.command == "deployed":
        return deployed(app, args.yes)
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
