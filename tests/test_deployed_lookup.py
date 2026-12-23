import json
import subprocess
from datetime import UTC, datetime

import pytest

from conftest import add_app
from pdt import (cli, config, deploy, deploy_aws_batch, deploy_azure,
                 deploy_azure_container_apps, deploy_google_cloud, deploy_google_cloud_web, deploy_windows,
                 runs_cli)
from test_aws_pause import FakeScheduler, FakeSession, schedule

LOOKUP = deploy.deployed_at_provider


def run_cli(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["pdt", *argv])
    return cli.main()


def found_at_provider(monkeypatch, answers):
    calls = []

    def lookup(app_name, stderr=None):
        calls.append((app_name, stderr))
        return answers[app_name]

    monkeypatch.setattr(deploy, "deployed_at_provider", lookup)
    return calls


@pytest.mark.parametrize("code, output, expected", [
    (0, "true\n", True), (0, "false\n", False), (1, "", None), (0, "Signed in.\n", None)])
def test_the_lookup_reads_the_providers_answer(project, monkeypatch, code, output, expected):
    add_app(project, "hello-world")
    calls = []
    monkeypatch.setattr(deploy, "dispatch_output",
                        lambda *args: calls.append(args[:4]) or (code, output))
    assert LOOKUP("hello-world") is expected
    assert calls == [("azure", "deployed", "hello-world", ["--", "--json"])]


def test_an_app_with_a_record_is_not_looked_up(project, monkeypatch):
    add_app(project, "hello-world")
    config.mark_deployed("hello-world", {"provider": "azure"})
    calls = found_at_provider(monkeypatch, {})
    assert deploy.find_deployed(["hello-world"]) == ["hello-world"]
    assert calls == []


def test_an_app_the_provider_has_gets_a_record(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    found_at_provider(monkeypatch, {"hello-world": True})
    assert deploy.find_deployed(["hello-world"]) == ["hello-world"]
    assert config.deployed_platform("hello-world") == deploy.resolved(config.merged_app("hello-world")["platform"])
    assert "recorded it in .pdt/state" in capsys.readouterr().out


def test_many_apps_are_looked_up_together_and_a_failed_lookup_runs_again_alone(project, monkeypatch):
    for name in ("alpha", "bravo", "charlie"):
        add_app(project, name)
    answers = {("alpha", subprocess.DEVNULL): True, ("bravo", subprocess.DEVNULL): False,
               ("charlie", subprocess.DEVNULL): None, ("charlie", None): True}
    calls = []
    monkeypatch.setattr(deploy, "deployed_at_provider",
                        lambda name, stderr=None: calls.append((name, stderr)) or answers[(name, stderr)])
    assert deploy.find_deployed(["alpha", "bravo", "charlie"]) == ["alpha", "charlie"]
    assert sorted(calls, key=str) == sorted([*answers], key=str)


def test_run_deployed_starts_an_app_that_another_computer_deployed(project, monkeypatch):
    add_app(project, "hello-world", "schedule: daily\n")
    found_at_provider(monkeypatch, {"hello-world": True})
    calls = []
    monkeypatch.setattr(deploy, "dispatch", lambda *a, **k: calls.append(a) or 0)
    assert run_cli(monkeypatch, "run", "hello-world", "--deployed") == 0
    assert calls == [("azure", "start", "hello-world", False)]


def test_pause_reaches_an_app_that_another_computer_deployed(project, monkeypatch):
    add_app(project, "hello-world", "schedule: daily\n")
    found_at_provider(monkeypatch, {"hello-world": True})
    calls = []
    monkeypatch.setattr(deploy, "dispatch", lambda *a, **k: calls.append(a) or 0)
    assert run_cli(monkeypatch, "pause", "hello-world") == 0
    assert calls == [("azure", "pause", "hello-world", False)]


def test_destroy_all_destroys_an_app_that_another_computer_deployed(project, monkeypatch):
    add_app(project, "alpha")
    add_app(project, "bravo")
    found_at_provider(monkeypatch, {"alpha": True, "bravo": False})
    destroyed = []
    monkeypatch.setattr(deploy, "destroy", lambda name, assume_yes=False: destroyed.append(name) or 0)
    assert run_cli(monkeypatch, "destroy", "--all", "--yes") == 0
    assert destroyed == ["alpha"]


@pytest.mark.parametrize("found, printed", [({"name": "pdt-warehouse"}, "true"), (None, "false")])
def test_google_cloud_says_whether_the_job_exists(monkeypatch, capsys, found, printed):
    reads = []
    monkeypatch.setattr(deploy_google_cloud, "project_region", lambda app: ("p", "us-east1"))
    monkeypatch.setattr(deploy_google_cloud, "preflight", lambda app, project, yes: project)
    monkeypatch.setattr(deploy_google_cloud, "read_json_or_none", lambda *a: reads.append(a) or found)
    assert deploy_google_cloud.deployed({"name": "warehouse"}, False) == 0
    assert reads[0][:4] == ("run", "jobs", "describe", "pdt-warehouse")
    assert capsys.readouterr().out.strip() == printed


HEALTH = ["--json", "--health"]


def health_answer(capsys):
    return json.loads(capsys.readouterr().out.splitlines()[-1])


def test_google_cloud_health_of_a_job_that_does_not_exist(monkeypatch, capsys):
    monkeypatch.setattr(deploy_google_cloud, "project_region", lambda app: ("p", "us-east1"))
    monkeypatch.setattr(deploy_google_cloud, "preflight", lambda app, project, yes: project)
    monkeypatch.setattr(deploy_google_cloud, "run_or_none", lambda *a: None)
    monkeypatch.setattr(deploy_google_cloud, "gcloud",
                        lambda *a: subprocess.CompletedProcess(a, 0, "[]", ""))
    assert deploy_google_cloud.runs({"name": "warehouse"}, HEALTH, False) == 0
    assert health_answer(capsys) == {"deployed": False, "runs": []}


def test_google_cloud_health_fails_when_the_runs_cannot_be_read(monkeypatch, capsys):
    monkeypatch.setattr(deploy_google_cloud, "project_region", lambda app: ("p", "us-east1"))
    monkeypatch.setattr(deploy_google_cloud, "preflight", lambda app, project, yes: project)
    monkeypatch.setattr(deploy_google_cloud, "run_or_none", lambda *a: {"metadata": {}})
    monkeypatch.setattr(deploy_google_cloud, "gcloud", lambda *a: subprocess.CompletedProcess(
        a, 1, "", "ERROR: PERMISSION_DENIED"))
    with pytest.raises(SystemExit):
        deploy_google_cloud.runs({"name": "warehouse"}, HEALTH, False)
    assert "PERMISSION_DENIED" in capsys.readouterr().out


def test_aws_health_ignores_the_runs_of_a_destroyed_job(monkeypatch, capsys):
    session = FakeSession(FakeScheduler(None))
    session.region_name = "us-east-1"
    monkeypatch.setattr(deploy_aws_batch, "console_url", lambda session, url: url)
    monkeypatch.setattr(deploy_aws_batch, "console_note", lambda app, session: "")
    monkeypatch.setattr(deploy_aws_batch, "list_runs", lambda *a: [runs_cli.Run(
        "old", datetime(2026, 9, 23, tzinfo=UTC), None, "failed")])
    assert deploy_aws_batch.runs({"name": "my-app"}, session, HEALTH) == 0
    assert health_answer(capsys) == {"deployed": False, "runs": []}


def test_azure_health_fails_when_the_runs_cannot_be_read(monkeypatch, capsys):
    monkeypatch.setattr(deploy_azure_container_apps, "find_job",
                        lambda settings, name: ("pdt-my-app", {"name": "pdt-my-app"}))
    monkeypatch.setattr(deploy_azure_container_apps, "job_history_url", lambda settings, job: "")
    monkeypatch.setattr(deploy_azure, "az", lambda *a: subprocess.CompletedProcess(
        a, 1, "", "ERROR: AuthorizationFailed"))
    with pytest.raises(SystemExit):
        deploy_azure_container_apps.runs({"name": "my-app"}, {"resource_group": "pdt", "workspace": "pdt-logs"},
                                         HEALTH)
    assert "AuthorizationFailed" in capsys.readouterr().out


@pytest.mark.parametrize("found, printed", [({"name": "pdt-dashboard"}, "true"), (None, "false")])
def test_google_cloud_says_whether_the_web_service_exists(monkeypatch, capsys, found, printed):
    reads = []
    gc = deploy_google_cloud_web.gc
    monkeypatch.setattr(gc, "project_region", lambda app: ("p", "us-east1"))
    monkeypatch.setattr(gc, "preflight", lambda app, project, yes: project)
    monkeypatch.setattr(gc, "read_json_or_none", lambda *a: reads.append(a) or found)
    assert deploy_google_cloud_web.deployed({"name": "dashboard"}, False) == 0
    assert reads[0][:3] == ("run", "services", "describe")
    assert capsys.readouterr().out.strip() == printed


@pytest.mark.parametrize("existing, printed", [(schedule("ENABLED"), "true"), (None, "false")])
def test_aws_says_whether_the_schedule_exists(capsys, existing, printed):
    assert deploy_aws_batch.deployed({"name": "my-app"}, FakeSession(FakeScheduler(existing))) == 0
    assert capsys.readouterr().out.strip() == printed


@pytest.mark.parametrize("current, printed", [({"name": "pdt-my-app"}, "true"), (None, "false")])
def test_azure_says_whether_the_job_exists(monkeypatch, capsys, current, printed):
    monkeypatch.setattr(deploy_azure_container_apps, "find_job",
                        lambda settings, name: ("pdt-my-app", current))
    assert deploy_azure_container_apps.deployed({"name": "my-app"}, {}) == 0
    assert capsys.readouterr().out.strip() == printed


@pytest.mark.parametrize("state, printed", [("managed", "true"), ("absent", "false"),
                                            ("unmanaged", "false")])
def test_windows_says_whether_its_task_exists(monkeypatch, capsys, state, printed):
    monkeypatch.setattr(deploy_windows, "_preflight", lambda require_uv=True: ("pwsh", None))
    monkeypatch.setattr(deploy_windows, "_task_state", lambda powershell, name: state)
    assert deploy_windows.deployed({"name": "my-app"}) == 0
    assert capsys.readouterr().out.strip() == printed
