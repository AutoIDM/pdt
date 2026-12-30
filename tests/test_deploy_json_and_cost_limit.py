import json
import os
import re
from pathlib import Path

import pytest

from conftest import add_app
from pdt import cli, config, console, deploy, deploy_common, deploy_windows, regions
from pdt.deploy_common import MAX_COST_ENV, OVER_COST, REPORT_ENV, CostEstimate

COST = CostEstimate([("runs", 1.004), ("secret", 0.4)], "list prices", "excludes logs", "EUR")


@pytest.fixture
def aws_app(project, monkeypatch):
    monkeypatch.delenv(config.PLAN_ENV, raising=False)
    monkeypatch.setattr(deploy, "can_prompt", lambda _interactive: False)
    (project / "pdt.yml").write_text("platform:\n  provider: aws\n  region: us-east-1\n")
    add_app(project, "report", "schedule: daily\n")
    return project


def provider(monkeypatch, act):
    """A provider script that runs `act(plan_only)` with the environment it would get."""
    seen = []

    def dispatch(_provider, command, _app, _assume_yes, extra=None, **_kwargs):
        env = deploy.provider_env(extra)
        seen.append((command, env.get(MAX_COST_ENV), env.get("PDT_JSON_OUTPUT")))
        try:
            return act("--plan" in (extra or []))
        except SystemExit as stopped:
            return stopped.code

    monkeypatch.setattr(deploy, "dispatch", dispatch)
    return seen


def plan_and_confirm(plan_only, cost=COST):
    actions = [console.Markup(f"create job {console.value('pdt-report')}"), "use [the] VPC"]
    if plan_only:
        return deploy.show_plan(actions, cost)
    return 0 if deploy.confirm(actions, True, cost) else deploy.DECLINED


def run_cli(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["pdt", "deploy", *args])
    return cli.main()


def test_a_plan_as_json_holds_the_actions_and_the_cost(aws_app, monkeypatch, capsys):
    def act(plan_only):
        config.keep_unsaved("account", "123456789012", platform=True)
        return plan_and_confirm(plan_only)

    seen = provider(monkeypatch, act)
    assert run_cli(monkeypatch, "report", "--plan", "--json") == 0
    assert json.loads(capsys.readouterr().out) == {
        "app": "report", "provider": "aws",
        "place": {"region": "us-east-1", "account": "123456789012"},
        "actions": ["create job pdt-report", "use [the] VPC"], "unchanged": False,
        "cost": {"amount": 1.4, "currency": "EUR", "prices": "list prices",
                 "excludes": "excludes logs",
                 "items": [{"label": "runs", "amount": 1.0}, {"label": "secret", "amount": 0.4}]}}
    assert seen == [("deploy", None, "1")]
    assert not {MAX_COST_ENV, REPORT_ENV, "PDT_JSON_OUTPUT"} & os.environ.keys()


def test_a_plan_as_json_of_an_unchanged_app(aws_app, monkeypatch, capsys):
    monkeypatch.delenv(deploy_common.FORCE_ENV, raising=False)
    provider(monkeypatch, lambda plan: 0 if deploy_common.skip_unchanged(
        {"name": "report"}, {}, {}, plan) else 1)
    assert run_cli(monkeypatch, "report", "--plan", "--json", "--max-monthly-cost", "0") == 0
    found = json.loads(capsys.readouterr().out)
    assert (found["unchanged"], found["actions"], found["cost"]) == (True, [], None)


def test_a_plan_that_fails_prints_no_json(aws_app, monkeypatch, capsys):
    provider(monkeypatch, lambda plan: deploy_common.fail("not signed in"))
    assert run_cli(monkeypatch, "report", "--plan", "--json") == 1
    out, err = capsys.readouterr()
    assert out == "" and "not signed in" in err


@pytest.mark.parametrize("ok", [True, False])
def test_a_deploy_as_json(aws_app, monkeypatch, capsys, ok):
    def act(plan_only):
        plan_and_confirm(plan_only)
        deploy_common.report_url("https://report.example.com/")
        return 0 if ok else 1

    provider(monkeypatch, act)
    assert run_cli(monkeypatch, "report", "--yes", "--json") == (0 if ok else 1)
    found = json.loads(capsys.readouterr().out)
    assert found == {"app": "report", "ok": ok, "unchanged": False, "cost": COST.as_dict(),
                     "url": "https://report.example.com/" if ok else None}


@pytest.mark.parametrize("args", [["report", "--json"], ["--all", "--yes", "--json"],
                                  ["report", "--yes", "--run", "--json"]])
def test_json_needs_one_app_and_a_plan_or_yes(aws_app, monkeypatch, capsys, args):
    monkeypatch.setattr(deploy, "deploy", lambda *a, **k: pytest.fail("deployed"))
    assert run_cli(monkeypatch, *args) == 1
    out, err = capsys.readouterr()
    assert out == "" and "--json works for one app" in err


@pytest.mark.parametrize("flags", [["--plan"], ["--yes"]])
@pytest.mark.parametrize("limit, code", [("1.40", 0), ("1.39", OVER_COST), ("0", OVER_COST),
                                         ("1000000.5", 0)])
def test_the_limit_compares_the_total_the_estimate_shows(aws_app, monkeypatch, capsys, flags,
                                                         limit, code):
    seen = provider(monkeypatch, plan_and_confirm)
    assert run_cli(monkeypatch, "report", *flags, "--max-monthly-cost", limit) == code
    assert float(seen[0][1]) == float(limit)
    out = " ".join(capsys.readouterr().out.split())
    assert ("is above --max-monthly-cost" in out) is (code != 0)


def test_a_plan_over_the_limit_still_prints_its_json(aws_app, monkeypatch, capsys):
    provider(monkeypatch, plan_and_confirm)
    assert run_cli(monkeypatch, "report", "--plan", "--json", "--max-monthly-cost", "1") == 11
    assert json.loads(capsys.readouterr().out)["cost"]["amount"] == 1.4


def test_no_estimate_stops_the_deploy_under_a_limit_only(aws_app, monkeypatch, capsys):
    provider(monkeypatch, lambda plan: plan_and_confirm(plan, None))
    assert run_cli(monkeypatch, "report", "--yes") == 0
    assert run_cli(monkeypatch, "report", "--yes", "--max-monthly-cost", "9") == OVER_COST
    assert "there is no cost estimate" in " ".join(capsys.readouterr().out.split())


def test_a_deploy_over_the_limit_is_not_recorded_as_deployed(aws_app, monkeypatch):
    provider(monkeypatch, plan_and_confirm)
    assert run_cli(monkeypatch, "report", "--yes", "--max-monthly-cost", "1") == OVER_COST
    assert not config.is_deployed("report")


def test_the_limit_stops_a_move_before_it_removes_the_app(aws_app, monkeypatch, capsys):
    config.mark_deployed("report", {"provider": "aws", "region": "eu-west-1"})
    monkeypatch.setattr(deploy, "can_prompt", lambda _interactive: True)
    monkeypatch.setattr(deploy, "dispatch", lambda *a, **k: pytest.fail("ran the provider"))
    assert run_cli(monkeypatch, "report", "--max-monthly-cost", "5") == 1
    assert "--max-monthly-cost cannot stop the move" in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize("text", ["-1", "nan", "inf", "ten"])
def test_the_limit_is_an_amount_of_money(aws_app, monkeypatch, text):
    with pytest.raises(SystemExit) as stopped:
        run_cli(monkeypatch, "report", f"--max-monthly-cost={text}")
    assert stopped.value.code == 2


def test_deploy_all_checks_each_app_alone(aws_app, monkeypatch):
    add_app(aws_app, "second", "schedule: daily\n")
    provider(monkeypatch, lambda plan: 0)
    started = []
    monkeypatch.setattr(deploy, "deploy_process",
                        lambda name, args, env: started.append((name, args)) or (OVER_COST, ""))
    assert run_cli(monkeypatch, "--all", "--yes", "--max-monthly-cost", "5") == OVER_COST
    assert started == [("second", ["--yes", "--max-monthly-cost", "5.0"])]


def test_the_secret_alone_is_not_deployed_under_a_limit(monkeypatch):
    held = {deploy_common.DEPLOY_TAG: "a", deploy_common.SECRET_TAG: "old"}
    target = {**held, deploy_common.SECRET_TAG: "new"}
    for name in (deploy_common.FORCE_ENV, deploy_common.REBUILD_ENV, MAX_COST_ENV):
        monkeypatch.delenv(name, raising=False)
    assert deploy_common.only_secrets_changed(held, target)
    monkeypatch.setenv(MAX_COST_ENV, "5")
    assert not deploy_common.only_secrets_changed(held, target)


def test_a_windows_task_costs_nothing_and_stays_within_any_limit(project, monkeypatch):
    monkeypatch.setenv("ProgramData", str(project / "ProgramData"))
    add_app(project, "report", "schedule: daily\nplatform:\n  provider: windows\n")
    for name, value in {"_preflight": lambda: ("powershell.exe", "uv.exe"),
                        "_task_state": lambda powershell, name: "absent",
                        "_deploying_user": lambda: "jane",
                        "_run": lambda *args, **kwargs: True}.items():
        monkeypatch.setattr(deploy_windows, name, value)
    monkeypatch.setattr(regions, "local_currency", lambda: "USD")
    monkeypatch.setenv(MAX_COST_ENV, "0")
    assert deploy_windows.deploy(config.merged_app("report"), True) == 0


@pytest.mark.parametrize("script", ["deploy_aws_batch", "deploy_azure_container_apps",
                                    "deploy_azure_web", "deploy_google_cloud",
                                    "deploy_google_cloud_web", "deploy_windows"])
def test_every_deploy_asks_through_the_one_confirm(script):
    """No provider asks `Proceed?` itself, so none can go around --max-monthly-cost."""
    source = Path(deploy.__file__).with_name(f"{script}.py").read_text()
    assert re.search(r"^from pdt\.deploy import DECLINED, confirm, show_plan$", source, re.M)
    assert not re.search(r"console\.confirm\(\)|\bproceed\(", source)
