"""`permissions: start:`: an app may start runs of other jobs of the project."""

import io
import json
import subprocess
import sys
import types
import urllib.error

import pytest

from conftest import add_app, plain
from pdt import (cli, deploy, deploy_aws_batch, deploy_azure_container_apps, deploy_common,
                 deploy_google_cloud, jobs_cli, sizes)
from pdt.config import merged_app, validate_app
from pdt.utils import jobs

GOOGLE = "platform:\n  provider: google-cloud\n"


def test_permissions_start_names_other_jobs(project):
    (project / "pdt.yml").write_text(GOOGLE)
    add_app(project, "warehouse", "schedule: daily\n")
    add_app(project, "dashboards", "app_profile: web\nweb:\n  auth:\n    provider: google\n"
            "    allowed_users: [a@example.com]\npermissions:\n  start: [warehouse]\n")
    assert validate_app("dashboards") == []
    assert merged_app("dashboards")["permissions_start"] == ["warehouse"]
    assert merged_app("warehouse")["permissions_start"] == []


def test_permissions_start_must_be_a_list_of_app_names(project):
    add_app(project, "report", "permissions: warehouse\n")
    assert validate_app("report") == [
        "report/pdt.yml: permissions must be a map, such as permissions: start: [other-app]"]
    add_app(project, "report", "permissions:\n  start: warehouse\n")
    assert validate_app("report") == [
        "report/pdt.yml: permissions.start must be a list of app names"]
    add_app(project, "report", "permissions:\n  stop: []\n")
    assert validate_app("report") == ["report/pdt.yml: permissions: unknown key 'stop'"]


def test_permissions_start_names_a_job_of_the_project_once_and_not_itself(project):
    add_app(project, "site", "app_profile: web\n")
    add_app(project, "warehouse", "schedule: daily\n")
    add_app(project, "report",
            "permissions:\n  start: [report, missing, site, warehouse, warehouse]\n")
    assert validate_app("report") == [
        "report/pdt.yml: permissions.start names 'report', which is this app; an app cannot "
        "start itself, so remove the name",
        "report/pdt.yml: permissions.start names 'missing', which is not an app of this project",
        "report/pdt.yml: permissions.start names 'site', which is a web app; only a job has "
        "runs to start",
        "report/pdt.yml: permissions.start names 'warehouse' more than once; keep one"]


def test_permissions_start_needs_one_cloud_provider(project):
    add_app(project, "warehouse", "schedule: daily\n" + GOOGLE)
    add_app(project, "report", "permissions:\n  start: [warehouse]\n")
    assert validate_app("report") == [
        "report/pdt.yml: permissions.start names 'warehouse', which uses the google-cloud "
        "provider; an app can start only jobs on its own provider, azure"]
    add_app(project, "report",
            "platform:\n  provider: windows\npermissions:\n  start: [warehouse]\n")
    assert validate_app("report") == [
        "report/pdt.yml: permissions.start works with the aws, azure, and google-cloud "
        "providers only, and this app uses windows; remove the key"]


def test_deploy_all_puts_each_job_before_the_apps_that_start_it(project):
    add_app(project, "dashboards", "app_profile: web\npermissions:\n  start: [warehouse]\n")
    add_app(project, "report", "storage: true\n")
    add_app(project, "warehouse", "schedule: daily\n")
    assert deploy.start_order(["dashboards", "report", "warehouse"]) == [
        "warehouse", "dashboards", "report"]
    # The app deployed alone first may start no app of the list.
    assert deploy.first_alone(["dashboards", "report", "warehouse"]) == "report"


def test_apps_that_start_each_other_keep_their_order(project):
    add_app(project, "a", "permissions:\n  start: [b]\n")
    add_app(project, "b", "permissions:\n  start: [a]\n")
    assert deploy.start_order(["a", "b"]) == ["b", "a"]
    assert deploy.start_order(["b", "a"]) == ["a", "b"]


def test_a_deploy_stops_before_any_change_when_a_job_to_start_is_missing(capsys):
    app = {"name": "dashboards"}
    deploy_common.require_start_jobs(app, [], "Batch job definition", False)
    deploy_common.require_start_jobs(app, ["warehouse"], "Batch job definition", True)
    assert ("permissions.start names warehouse, which has no Batch job definition yet; "
            "deploy it first with pdt deploy warehouse") in " ".join(capsys.readouterr().out.split())
    with pytest.raises(SystemExit):
        deploy_common.require_start_jobs(app, ["warehouse"], "Batch job definition", False)
    assert "then run pdt deploy dashboards again" in " ".join(capsys.readouterr().out.split())


# Google Cloud


def test_google_cloud_names_the_cloud_run_job_to_start():
    assert deploy_google_cloud.start_targets("p", "us-east4", ["warehouse"]) == {
        "warehouse": {"provider": "google-cloud",
                      "job": "projects/p/locations/us-east4/jobs/pdt-warehouse"}}
    lines = plain(deploy_google_cloud.start_plan_lines("sa@p", ["warehouse"], ["old"]))
    assert lines == [
        "allow sa@p to start Cloud Run job pdt-warehouse (roles/run.invoker)",
        "remove sa@p access to start Cloud Run job pdt-old"]


def google_api(monkeypatch, answers):
    """api_json answers from `answers` (a URL part and its answer); any other URL fails."""
    asked = []

    def api_json(url, data=None, method=None):
        asked.append(url)
        for part, answer in answers.items():
            if part in url:
                return answer
        raise deploy_google_cloud.ApiReadError(url)

    monkeypatch.setattr(deploy_google_cloud, "api_json", api_json)
    return asked


def job_item(name):
    return {"metadata": {"name": name, "labels": {"managed-by": "pdt"}}}


def test_google_cloud_reads_which_jobs_an_account_may_start(monkeypatch):
    role = deploy_google_cloud.START_ROLE
    mine = {"bindings": [{"role": role, "members": ["serviceAccount:sa@p"]}]}
    google_api(monkeypatch, {
        "/namespaces/p/jobs": {"items": [job_item("pdt-warehouse"), job_item("pdt-old"),
                                         job_item("pdt-report"), job_item("other")]},
        "pdt-warehouse:getIamPolicy": mine,
        "pdt-old:getIamPolicy": {"bindings": [
            {"role": "roles/run.viewer", "members": ["serviceAccount:sa@p"]}]},
        "pdt-report:getIamPolicy": mine})
    deployed, held = deploy_google_cloud.held_starts("p", "us-east4", "report", "sa@p", False)
    assert deployed == {"warehouse", "old", "report"}
    # The job of the app itself holds the same role for its schedule, which a deploy must keep.
    assert held == ["warehouse"]


def test_an_app_that_starts_no_job_runs_no_gcloud_to_read_grants(monkeypatch):
    def no_gcloud(*args):
        raise AssertionError("gcloud ran")

    monkeypatch.setattr(deploy_google_cloud, "list_json", no_gcloud)
    monkeypatch.setattr(deploy_google_cloud, "describe_json", no_gcloud)
    assert deploy_google_cloud.held_starts("p", "us-east4", "report", "sa@p", False) == (set(), [])


def test_google_cloud_grants_and_removes_the_role_on_the_job(monkeypatch):
    policies = {"pdt-warehouse": {"bindings": []}}
    writes = []

    def api_json(url, data=None, method=None):
        job = url.split("/jobs/")[1].split(":")[0]
        if data is None:
            return json.loads(json.dumps(policies[job]))
        writes.append(url)
        policies[job] = json.loads(data)["policy"]
        return policies[job]

    monkeypatch.setattr(deploy_google_cloud, "api_json", api_json)
    grant, _ = deploy_google_cloud.grant_start("p", "us-east4", "warehouse", "sa@p")
    grant()
    assert policies["pdt-warehouse"]["bindings"] == [
        {"role": "roles/run.invoker", "members": ["serviceAccount:sa@p"]}]
    revoke, _ = deploy_google_cloud.revoke_start("p", "us-east4", "warehouse", "sa@p")
    revoke()
    assert not any(binding.get("members") for binding in policies["pdt-warehouse"]["bindings"])
    assert all(url.endswith("pdt-warehouse:setIamPolicy") for url in writes)


# AWS


def test_a_google_cloud_plan_shows_the_jobs_the_app_may_start(project, monkeypatch, capsys):
    module = deploy_google_cloud
    monkeypatch.setattr(module, "build_in_cloud", lambda app, builder, image_platform: False)
    monkeypatch.setattr(module, "preflight", lambda app, project, assume_yes: project)
    monkeypatch.setattr(module, "ensure_apis", lambda project, assume_yes, apis: False)
    monkeypatch.setattr(module, "gather_secrets", lambda app: {})
    monkeypatch.setattr(module, "read_json_or_none", lambda *args: None)
    monkeypatch.setattr(module, "service_accounts", lambda project: [])
    monkeypatch.setattr(module, "cost_estimate", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "held_starts", lambda project, region, app_name, sa, required: (
        {"warehouse"}, ["old"]))
    monkeypatch.setattr(module, "run_quiet", lambda *args, **kwargs: pytest.fail("changed"))
    monkeypatch.setattr(module, "confirm", lambda *args: pytest.fail("asked to proceed"))
    app = {"name": "report", "dir": project, "schedule": "0 6 * * *", "timezone": "UTC",
           "storage": False, "storage_read": [], "permissions_start": ["warehouse", "missing"],
           "pause": False, "platform": {"project": "demo-project", "region": "us-central1"}}

    assert module.deploy(app, True, plan_only=True) == 0

    out = " ".join(capsys.readouterr().out.split())
    assert ("permissions.start names missing, which has no Cloud Run job in us-central1 yet; "
            "deploy it first with pdt deploy missing") in out
    assert "to start Cloud Run job pdt-warehouse (roles/run.invoker)" in out
    assert "access to start Cloud Run job pdt-old" in out


def test_aws_lets_the_job_role_submit_each_job_it_may_start():
    statements = deploy_aws_batch.start_statements("123", "us-east-2", ["warehouse"])
    submit, tag = statements
    assert submit["Action"] == ["batch:SubmitJob"]
    assert "arn:aws:batch:us-east-2:123:job-queue/pdt" in submit["Resource"]
    assert any(":job-definition/pdt-warehouse" in arn for arn in submit["Resource"])
    assert tag == {"Effect": "Allow", "Action": ["batch:TagResource"],
                   "Resource": "arn:aws:batch:us-east-2:123:job/*"}
    assert deploy_aws_batch.start_statements("123", "us-east-2", []) == []
    target = deploy_aws_batch.start_targets("us-east-2", ["warehouse"])["warehouse"]
    assert target["provider"] == "aws"
    assert target["queue"] == "pdt"
    assert target["tags"] == {"managed-by": "pdt"}


# Azure


JOB_ID = ("/subscriptions/s/resourceGroups/rg/providers/Microsoft.App/jobs/pdt-warehouse")
ROLE_ID = deploy_azure_container_apps.ROLE_IDS[deploy_azure_container_apps.START_ROLE]


def test_azure_reads_the_jobs_an_identity_may_start(monkeypatch):
    assignments = [
        # The resource manager API nests the fields; the CLI does not.
        {"properties": {"scope": JOB_ID, "roleDefinitionId": f"/x/roleDefinitions/{ROLE_ID}"}},
        {"scope": JOB_ID.replace("warehouse", "old"),
         "roleDefinitionId": f"/x/roleDefinitions/{ROLE_ID}"},
        {"scope": JOB_ID, "roleDefinitionId": "/x/roleDefinitions/other"},
        {"scope": "/subscriptions/s/resourceGroups/rg",
         "roleDefinitionId": f"/x/roleDefinitions/{ROLE_ID}"}]
    monkeypatch.setattr(deploy_azure_container_apps, "arm_list",
                        lambda token, url, command: assignments)
    settings = {"subscription": "s", "resource_group": "rg", "token": "t"}
    held = deploy_azure_container_apps.held_starts(settings, "principal")
    assert held == [JOB_ID, JOB_ID.replace("warehouse", "old")]
    found = {"warehouse": JOB_ID}
    stale = deploy_azure_container_apps.stale_starts(held, found)
    assert stale == [JOB_ID.replace("warehouse", "old")]
    assert plain(deploy_azure_container_apps.start_plan_lines("pdt-dash", found, stale)) == [
        "allow pdt-dash to start Container Apps Job pdt-warehouse (Container Apps Jobs Operator)",
        "remove pdt-dash access to start Container Apps Job pdt-old"]
    assert deploy_azure_container_apps.held_starts(settings, "") == []


def test_azure_grants_the_role_on_the_job_and_removes_stale_ones(monkeypatch):
    calls = []
    monkeypatch.setattr(deploy_azure_container_apps, "assign_role",
                        lambda scope, principal, role: calls.append(("assign", scope, role)))
    monkeypatch.setattr(deploy_azure_container_apps, "revoke_role",
                        lambda scope, principal, role: calls.append(("revoke", scope, role)))
    deploy_azure_container_apps.grant_starts("principal", {"warehouse": JOB_ID, "gone": ""},
                                             ["/old"])
    assert calls == [("assign", JOB_ID, "Container Apps Jobs Operator"),
                     ("revoke", "/old", "Container Apps Jobs Operator")]
    assert deploy_azure_container_apps.start_targets({"warehouse": JOB_ID, "gone": ""}) == {
        "warehouse": {"provider": "azure", "job": JOB_ID,
                      "api_version": deploy_azure_container_apps.JOBS_API_VERSION}}


def test_the_azure_job_names_the_jobs_it_may_start():
    targets = deploy_azure_container_apps.start_targets({"warehouse": JOB_ID})
    body = deploy_azure_container_apps.job_body(
        "pdtregistry", "pdt-dash", "image", "0 0 * * *", "/identity", None, None, "dash", "f",
        sizes.default("azure"), start_targets=targets)
    env = body["properties"]["template"]["containers"][0]["env"]
    assert env == [{"name": "PDT_START_TARGETS", "value": json.dumps(targets, sort_keys=True)}]


# pdt.utils.jobs


@pytest.fixture
def targets_env(monkeypatch):
    def set_targets(targets):
        monkeypatch.setenv(jobs.START_TARGETS_ENV, json.dumps(targets))
    monkeypatch.delenv(jobs.START_TARGETS_ENV, raising=False)
    return set_targets


class Answer(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(json.dumps(body).encode())
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_urlopen(monkeypatch, answers):
    sent = []

    def urlopen(request, timeout=None):
        sent.append(request)
        status, body = answers.pop(0)
        if status >= 300:
            raise urllib.error.HTTPError(request.full_url, status, "no", {},
                                         io.BytesIO(json.dumps(body).encode()))
        return Answer(body, status)

    monkeypatch.setattr(jobs.urllib.request, "urlopen", urlopen)
    return sent


def test_an_app_starts_only_a_job_its_pdt_yml_names(targets_env):
    with pytest.raises(jobs.StartError, match="list it under permissions: start:"):
        jobs.start("warehouse")
    targets_env({"warehouse": {"provider": "mars"}})
    with pytest.raises(jobs.StartError, match="no provider"):
        jobs.start("warehouse")


@pytest.fixture
def google_token(monkeypatch):
    credentials = types.SimpleNamespace(token="ya29.app", refresh=lambda request: None)
    import google.auth
    monkeypatch.setattr(google.auth, "default", lambda scopes=None: (credentials, "p"))


def test_jobs_start_runs_the_cloud_run_job_as_it_is_deployed(targets_env, google_token,
                                                            monkeypatch):
    job = "projects/p/locations/us-east4/jobs/pdt-warehouse"
    targets_env({"warehouse": {"provider": "google-cloud", "job": job}})
    sent = fake_urlopen(monkeypatch, [(200, {"metadata": {
        "name": f"{job.replace('/jobs/pdt-warehouse', '')}/executions/pdt-warehouse-abc12"}})])
    assert jobs.start("warehouse") == "pdt-warehouse-abc12"
    request = sent[0]
    assert request.full_url == f"https://run.googleapis.com/v2/{job}:run"
    assert request.get_header("Authorization") == "Bearer ya29.app"
    # An override needs a role that could also make the job hand over its secrets.
    assert json.loads(request.data) == {}


def test_a_refused_start_names_the_role_and_the_deploy(targets_env, google_token, monkeypatch,
                                                      tmp_path):
    monkeypatch.chdir(tmp_path)
    job = "projects/p/locations/us-east4/jobs/pdt-warehouse"
    targets_env({"warehouse": {"provider": "google-cloud", "job": job}})
    fake_urlopen(monkeypatch, [(403, {"error": {"message": "Permission denied"}})])
    with pytest.raises(jobs.StartError) as error:
        jobs.start("warehouse")
    assert "roles/run.invoker on Cloud Run job pdt-warehouse" in str(error.value)
    assert f"pdt deploy {tmp_path.name}" in str(error.value)


def test_jobs_start_starts_the_azure_job_with_its_own_container(targets_env, monkeypatch):
    identity = types.ModuleType("azure.identity")
    identity.DefaultAzureCredential = lambda: types.SimpleNamespace(
        get_token=lambda scope: types.SimpleNamespace(token="arm-token"))
    monkeypatch.setitem(sys.modules, "azure.identity", identity)
    targets_env({"warehouse": {"provider": "azure", "job": JOB_ID, "api_version": "2024-03-01"}})
    container = {"name": "app", "image": "r.azurecr.io/pdt-warehouse:1",
                 "resources": {"cpu": 0.5, "memory": "1Gi"},
                 "env": [{"name": "PDT_TRIGGER", "value": "schedule"},
                         {"name": "PDT_ENV", "secretRef": "pdt-env"}]}
    sent = fake_urlopen(monkeypatch, [
        (200, {"properties": {"template": {"containers": [container]}}}),
        (202, {"name": "pdt-warehouse-x1y2"})])
    assert jobs.start("warehouse") == "pdt-warehouse-x1y2"
    assert sent[1].full_url == (f"https://management.azure.com{JOB_ID}/start"
                                "?api-version=2024-03-01")
    body = json.loads(sent[1].data)
    assert body["containers"][0]["image"] == container["image"]
    assert body["containers"][0]["env"] == [{"name": "PDT_ENV", "secretRef": "pdt-env"},
                                            {"name": "PDT_TRIGGER", "value": "manual"}]


def test_jobs_start_submits_the_aws_batch_job(targets_env, monkeypatch):
    submitted = []

    class Batch:
        def submit_job(self, **kwargs):
            submitted.append(kwargs)
            return {"jobId": "abc-123"}

    import boto3
    monkeypatch.setattr(boto3, "client", lambda service, region_name=None: Batch())
    targets_env(deploy_aws_batch.start_targets("us-east-2", ["warehouse"]))
    assert jobs.start("warehouse") == "abc-123"
    assert submitted[0]["jobQueue"] == "pdt"
    assert submitted[0]["tags"] == {"managed-by": "pdt"}
    assert submitted[0]["containerOverrides"] == {
        "environment": [{"name": "PDT_TRIGGER", "value": "manual"}]}


def test_on_this_computer_jobs_start_runs_pdt_run(project, targets_env, monkeypatch):
    add_app(project, "warehouse", "schedule: daily\n")
    started = []
    monkeypatch.setattr(jobs.subprocess, "Popen",
                        lambda command, **kwargs: started.append((command, kwargs)))
    monkeypatch.setattr(jobs, "pdt_command", lambda: ["pdt"])
    monkeypatch.setenv("PDT_STORAGE_URL", "file:///dashboards")
    targets_env({"warehouse": {"provider": "local"}})
    run_id = jobs.start("warehouse")
    command, kwargs = started[0]
    assert command == ["pdt", "run", "warehouse"]
    assert kwargs["env"]["PDT_RUN_ID"] == run_id
    # The started run gets its own run env, not the starter's.
    assert "PDT_STORAGE_URL" not in kwargs["env"]
    assert jobs.START_TARGETS_ENV not in kwargs["env"]
    assert kwargs["stdin"] is subprocess.DEVNULL


def test_in_docker_on_this_computer_jobs_start_names_the_command(targets_env):
    targets_env({"warehouse": {"provider": "local", "container": True}})
    with pytest.raises(jobs.StartError, match="run `pdt run warehouse` yourself"):
        jobs.start("warehouse")


# pdt run


def test_pdt_run_deployed_inside_an_app_starts_the_job_as_the_app(targets_env, monkeypatch,
                                                                  capsys):
    targets_env({"warehouse": {"provider": "local"}})
    monkeypatch.setattr(jobs, "start", lambda name: "run-1")
    args = types.SimpleNamespace(app="warehouse", deployed=True)
    assert cli.cmd_run(args) == 0
    assert "Started warehouse: run run-1." in capsys.readouterr().out

    def refused(name):
        raise jobs.StartError("no")

    monkeypatch.setattr(jobs, "start", refused)
    assert jobs_cli.start_from_app("warehouse") == 1


def test_pdt_run_names_each_job_as_a_run_on_this_computer(project):
    add_app(project, "warehouse", "schedule: daily\n")
    add_app(project, "dashboards", "app_profile: web\npermissions:\n  start: [warehouse]\n")
    assert jobs_cli.local_targets(merged_app("dashboards")) == {
        "warehouse": {"provider": "local"}}
