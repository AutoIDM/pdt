"""Start a run of another job of the project.

Used as a library (`from pdt.utils import jobs`).

An app may start a run of each job its pdt.yml names under `permissions: start:`:

    permissions:
      start: [vicinity-warehouse]

    from pdt.utils import jobs
    run_id = jobs.start("vicinity-warehouse")

`start` returns at once with the id of the new run, the id `pdt runs` and
`pdt logs --id` show; it does not wait for the run to end. The run counts as
a manual run, as one that `pdt run <app> --deployed` starts.

A deployed app starts the deployed job as itself: `pdt deploy` gives the app's
own identity the right to start each named job, and nothing more, and names
each job in PDT_START_TARGETS. On Google Cloud that is the role
`roles/run.jobsExecutorWithOverrides` on the Cloud Run job; on Azure the role
Container Apps Jobs Operator on the Container Apps Job; on AWS `batch:SubmitJob`
on the job's definition and queue.

On this computer, `pdt run <app>` names each job as a run on this computer, so
`start` runs `pdt run <job>` here, in the background, in the same terminal. It
writes the same local storage folder that `storage: read:` reads under
`pdt run`, so a web app that reads a job's files shows what that run wrote.

A PowerShell app, or any program in the app's container, does the same with
`pdt run <job> --deployed`, which prints the run id.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

# JSON {app name: target} of the jobs this app may start (`permissions.start` in its config).
# A deploy and `pdt run` set it; `start(app)` reads it. A target is a map whose `provider` key
# says how to start it: google-cloud, azure, aws, or local (`pdt run` on this computer).
START_TARGETS_ENV = "PDT_START_TARGETS"
GOOGLE_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
GOOGLE_RUN_API = "https://run.googleapis.com/v2"
AZURE_MANAGEMENT = "https://management.azure.com"
HTTP_SECONDS = 60
# Env vars `pdt run` sets for the run of one app; a run that app starts on this computer gets
# its own, so none of them pass to it.
RUN_ENV = ("PDT_START_TARGETS", "PDT_STORAGE_READ_URLS", "PDT_STORAGE_URL", "PDT_RUN_ID",
           "PDT_TRIGGER", "PDT_PORT", "PDT_URL", "PDT_HOST", "PDT_STORAGE_READ_DIR",
           "PDT_CONFIG_JSON", "PDT_OUTPUT_DIR", "PDT_STATE_DIR")


class StartError(RuntimeError):
    """The run could not be started; the message says why and what to change."""


def targets() -> dict[str, dict]:
    """The jobs this app may start, by app name, as PDT_START_TARGETS names them."""
    try:
        found = json.loads(os.environ.get(START_TARGETS_ENV, "").strip() or "{}")
    except ValueError as exc:
        raise StartError(f"{START_TARGETS_ENV} is not valid JSON; deploy the app again") from exc
    return found if isinstance(found, dict) else {}


def _this_app() -> str:
    from pdt import config
    return config.running_app_dir().name


def start(app_name: str) -> str:
    """Start a run of the job `app_name` and return the new run's id. Raises StartError when
    this app may not start it, or the cloud refuses."""
    target = targets().get(app_name)
    if not isinstance(target, dict):
        raise StartError(f"this app may not start {app_name!r}; list it under permissions: "
                         f"start: in the app's pdt.yml and deploy again")
    starter = STARTERS.get(str(target.get("provider")))
    if starter is None:
        raise StartError(f"{START_TARGETS_ENV} names {app_name!r} with no provider this pdt "
                         "can start; deploy the app again")
    return starter(app_name, target)


def _trigger_env() -> str:
    from pdt.lifecycle import TRIGGER_ENV
    return TRIGGER_ENV


def _refused(app_name: str, where: str, grant: str, detail: str) -> StartError:
    return StartError(f"{where} refused to start {app_name}: {detail}. This app needs {grant}; "
                      f"run `pdt deploy {_this_app()}`, which grants it while the app's pdt.yml "
                      f"lists {app_name} under permissions: start:")


def _http_json(request: urllib.request.Request) -> tuple[int, dict]:
    """The status and JSON body of `request`; an HTTP error gives its status and body too."""
    try:
        with urllib.request.urlopen(request, timeout=HTTP_SECONDS) as response:
            raw, status = response.read(), response.status
    except urllib.error.HTTPError as exc:
        raw, status = exc.read(), exc.code
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        body = {"error": {"message": raw.decode("utf-8", errors="replace")[:500]}}
    return status, body if isinstance(body, dict) else {}


def _message(body: dict) -> str:
    error = body.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or error)
    return str(error or body)[:500]


def _google(app_name: str, target: dict) -> str:
    """POST the Cloud Run job's :run with PDT_TRIGGER=manual, as the app's service account."""
    import google.auth
    from google.auth.transport.requests import Request

    credentials, _ = google.auth.default(scopes=[GOOGLE_SCOPE])
    credentials.refresh(Request())
    body = {"overrides": {"containerOverrides": [
        {"env": [{"name": _trigger_env(), "value": "manual"}]}]}}
    request = urllib.request.Request(
        f"{GOOGLE_RUN_API}/{target['job']}:run", data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {credentials.token}",
                 "Content-Type": "application/json"})
    status, answer = _http_json(request)
    if status == 403:
        raise _refused(app_name, "Google Cloud", "the role roles/run.jobsExecutorWithOverrides "
                       f"on Cloud Run job {target['job'].rsplit('/', 1)[-1]}", _message(answer))
    if status >= 300:
        raise StartError(f"Google Cloud could not start {app_name} ({status}): "
                         f"{_message(answer)}")
    execution = str((answer.get("metadata") or {}).get("name") or answer.get("name") or "")
    return execution.rsplit("/", 1)[-1]


def _azure(app_name: str, target: dict) -> str:
    """Start the Container Apps Job with PDT_TRIGGER=manual, as the app's managed identity. A
    start with an override replaces the container, so it repeats the job's own one, as
    `pdt run <app> --deployed` does."""
    from azure.identity import DefaultAzureCredential

    token = DefaultAzureCredential().get_token(f"{AZURE_MANAGEMENT}/.default").token
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    version = f"api-version={target['api_version']}"
    job_url = f"{AZURE_MANAGEMENT}{target['job']}"
    grant = (f"the role Container Apps Jobs Operator on Container Apps Job "
             f"{target['job'].rsplit('/', 1)[-1]}")
    status, job = _http_json(urllib.request.Request(f"{job_url}?{version}", headers=headers))
    if status == 403:
        raise _refused(app_name, "Azure", grant, _message(job))
    if status >= 300:
        raise StartError(f"Azure could not read the job of {app_name} ({status}): "
                         f"{_message(job)}")
    container = job["properties"]["template"]["containers"][0]
    trigger = _trigger_env()
    env = [var for var in container.get("env") or [] if var.get("name") != trigger]
    template = {"containers": [{
        "name": container["name"], "image": container["image"],
        "resources": container.get("resources") or {},
        "env": [*env, {"name": trigger, "value": "manual"}]}]}
    request = urllib.request.Request(f"{job_url}/start?{version}",
                                     data=json.dumps(template).encode(), method="POST",
                                     headers=headers)
    status, answer = _http_json(request)
    if status == 403:
        raise _refused(app_name, "Azure", grant, _message(answer))
    if status >= 300:
        raise StartError(f"Azure could not start {app_name} ({status}): {_message(answer)}")
    return str(answer.get("name") or "")


def _aws(app_name: str, target: dict) -> str:
    """Submit the job the schedule submits, with PDT_TRIGGER=manual, as the app's job role."""
    import boto3
    from botocore.exceptions import ClientError

    batch = boto3.client("batch", region_name=target["region"])
    try:
        response = batch.submit_job(
            jobName=target["name"], jobQueue=target["queue"], jobDefinition=target["definition"],
            tags=target.get("tags") or {},
            containerOverrides={"environment": [{"name": _trigger_env(), "value": "manual"}]})
    except ClientError as exc:
        error = exc.response.get("Error") or {}
        if error.get("Code") in ("AccessDeniedException", "AccessDenied",
                                 "UnauthorizedOperation"):
            raise _refused(app_name, "AWS", f"batch:SubmitJob on Batch job definition "
                           f"{target['definition']}", str(error.get("Message") or exc)) from exc
        raise StartError(f"AWS could not start {app_name}: {exc}") from exc
    return str(response["jobId"])


def pdt_command() -> list[str]:
    """The pdt command of this Python environment, else the one on the PATH."""
    found = (shutil.which("pdt", path=str(Path(sys.executable).parent)) or shutil.which("pdt"))
    if found is None:
        raise StartError("pdt is not on the PATH of this app, so it cannot start a run on this "
                         "computer")
    return [found]


def _local(app_name: str, target: dict) -> str:
    """`pdt run <app>` on this computer, in the background; its output joins this one's."""
    from pdt import config

    if target.get("container"):
        raise StartError(f"this app runs in Docker on this computer, where it cannot start "
                         f"{app_name}; run `pdt run {app_name}` yourself")
    try:
        project = config.find_project()
    except config.ConfigError as exc:
        raise StartError(f"this run cannot find its pdt project, so it cannot start {app_name} "
                         f"here; run `pdt run {app_name}` yourself") from exc
    run_id = uuid.uuid4().hex[:12]
    env = {key: value for key, value in os.environ.items() if key not in RUN_ENV}
    env.update({"PDT_PROJECT": str(project), "PDT_RUN_ID": run_id})
    subprocess.Popen([*pdt_command(), "run", app_name], cwd=project, env=env,
                     stdin=subprocess.DEVNULL)
    return run_id


STARTERS = {"google-cloud": _google, "azure": _azure, "aws": _aws, "local": _local}
