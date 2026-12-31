import argparse
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import add_app, started
from pdt import cli, config, console, deploy, lifecycle, powershell, scaffold, watch
from pdt.deploy_common import FORCE_ENV, REBUILD_ENV


def run_cli(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["pdt", *argv])
    return cli.main()


APP_COMMANDS = ["run", "deploy", "login", "destroy", "secrets", "storage", "runs", "logs",
                "pause", "unpause"]


def test_no_command_prints_help(monkeypatch, capsys):
    assert run_cli(monkeypatch) == 0
    out = capsys.readouterr().out
    assert "Usage: pdt" in out
    assert "deploy" in out


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_points_to_the_help_page_and_hides_welcome(monkeypatch, capsys, flag):
    with pytest.raises(SystemExit):
        run_cli(monkeypatch, flag)
    out = capsys.readouterr().out
    assert f"{watch.SUPPORT} {watch.SUPPORT_URL}" in " ".join(out.split())
    assert "welcome" not in out


@pytest.mark.parametrize("opened", [True, False])
def test_help_opens_the_help_page(tmp_path, monkeypatch, capsys, opened):
    monkeypatch.chdir(tmp_path)
    urls = []
    monkeypatch.setattr("webbrowser.open", lambda url: urls.append(url) or opened)
    assert run_cli(monkeypatch, "help") == 0
    assert urls == ["https://www.autoidm.com/help?utm_source=pdt_cli&utm_medium=referral"
                    "&utm_campaign=pdt"]
    assert urls[0] in "".join(capsys.readouterr().out.split())


def test_welcome_with_a_command_prints_the_welcome_then_an_error(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as raised:
        run_cli(monkeypatch, "--welcome", "init", "demo", "--yes")
    assert raised.value.code == 2
    out, err = capsys.readouterr()
    assert "Get started:" in out
    assert "--welcome takes no command" in err
    assert not (tmp_path / "demo").exists()


def test_welcome_runs_without_a_project(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("PDT_PROJECT", raising=False)
    monkeypatch.chdir(tmp_path)
    assert run_cli(monkeypatch, "--welcome") == 0
    assert watch.SUPPORT_URL in capsys.readouterr().out


@pytest.mark.parametrize("command", APP_COMMANDS)
def test_command_without_app_lists_apps(project, monkeypatch, capsys, command):
    add_app(project, "hello-world")
    add_app(project, "daily-report")
    assert run_cli(monkeypatch, command) == 1
    out = capsys.readouterr().out
    assert cli.APP_QUESTIONS[command] in out
    assert "hello-world" in out
    assert "daily-report" in out
    assert "pdt list" in out
    assert f"pdt {command} <app>" in out


def test_destroy_with_unknown_app_lists_apps(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    add_app(project, "daily-report")
    assert run_cli(monkeypatch, "destroy", "hello-wrld") == 1
    out = capsys.readouterr().out
    assert "error: no app named 'hello-wrld'" in out
    assert "hello-world" in out
    assert "daily-report" in out
    assert "pdt destroy <app>" in out


def test_command_without_app_caps_the_list_at_five(project, monkeypatch, capsys):
    for i in range(7):
        add_app(project, f"app-{i}")
    assert run_cli(monkeypatch, "storage") == 1
    out = capsys.readouterr().out
    assert "app-4" in out
    assert "app-5" not in out
    assert "... and 2 more" in out
    assert "pdt list" in out


@pytest.mark.parametrize("command", ["storage", "destroy"])
def test_command_without_app_in_empty_project(project, monkeypatch, capsys, command):
    assert run_cli(monkeypatch, command) == 1
    out = capsys.readouterr().out
    assert "no apps yet" in out
    assert "pdt new" in out


def record_app(monkeypatch, command):
    picked = []
    if command == "run":
        monkeypatch.setattr(lifecycle.subprocess, "Popen", started(
            lambda argv, cwd, **_: picked.append(cwd.name) or subprocess.CompletedProcess(argv, 0)))
    else:
        target = "pause" if command == "unpause" else command
        monkeypatch.setattr(deploy, target, lambda app, *a, **k: picked.append(app) or 0)
    return picked


@pytest.mark.parametrize("command", APP_COMMANDS)
def test_command_inside_an_app_folder_uses_that_app(project, monkeypatch, capsys, command):
    add_app(project, "hello-world")
    nested = add_app(project, "daily-report") / "data"
    nested.mkdir()
    monkeypatch.chdir(nested)
    picked = record_app(monkeypatch, command)
    assert run_cli(monkeypatch, command) == 0
    assert picked == ["daily-report"]
    assert "Using app daily-report (current folder)." in capsys.readouterr().out


def test_a_named_app_wins_over_the_app_folder(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    monkeypatch.chdir(add_app(project, "daily-report"))
    picked = record_app(monkeypatch, "logs")
    assert run_cli(monkeypatch, "logs", "hello-world") == 0
    assert picked == ["hello-world"]
    assert "current folder" not in capsys.readouterr().out


def test_a_mistyped_app_inside_an_app_folder_is_an_error(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    monkeypatch.chdir(add_app(project, "daily-report"))
    picked = record_app(monkeypatch, "logs")
    assert run_cli(monkeypatch, "logs", "hello-wrld") == 1
    assert picked == []
    out = capsys.readouterr().out
    assert "error: no app named 'hello-wrld'" in out
    assert "current folder" not in out


def test_a_disabled_app_folder_picks_no_app(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    monkeypatch.chdir(add_app(project, "not-ready", "enabled: false\n"))
    picked = record_app(monkeypatch, "deploy")
    assert run_cli(monkeypatch, "deploy") == 1
    assert picked == []
    assert cli.APP_QUESTIONS["deploy"] in capsys.readouterr().out


def test_pdt_project_with_the_working_folder_outside_it_lists_apps(project, tmp_path,
                                                                    monkeypatch, capsys):
    add_app(project, "hello-world")
    outside = tmp_path.parent / "outside-the-project"
    outside.mkdir()
    monkeypatch.setenv("PDT_PROJECT", str(project))
    monkeypatch.chdir(outside)
    assert run_cli(monkeypatch, "deploy") == 1
    assert cli.APP_QUESTIONS["deploy"] in capsys.readouterr().out


@pytest.mark.parametrize("command", ["runs", "logs"])
def test_json_output_inside_an_app_folder_has_no_extra_line(project, monkeypatch, capsys,
                                                            command):
    monkeypatch.chdir(add_app(project, "daily-report"))
    picked = record_app(monkeypatch, command)
    assert run_cli(monkeypatch, command, "--json") == 0
    assert picked == ["daily-report"]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("argv, sent", [
    (["secrets", "save"], ("secrets", "daily-report", False, ["save"])),
    (["secrets", "set", "API_KEY"], ("secrets", "daily-report", False, ["set", "API_KEY"])),
    (["logs", "3"], ("logs", "daily-report", False, ["--", "3"])),
    (["storage", "ls", "state/"], ("storage", "daily-report", False, ["--", "ls", "state/"])),
])
def test_the_next_argument_moves_past_the_app_inside_an_app_folder(project, monkeypatch,
                                                                    argv, sent):
    add_app(project, "hello-world", "schedule: daily\n")
    monkeypatch.chdir(add_app(project, "daily-report", "schedule: daily\n"))
    monkeypatch.setattr(config, "check_env", lambda env: [])
    calls = []
    monkeypatch.setattr(deploy, "dispatch", lambda provider, *a, **k: calls.append(a) or 0)
    assert run_cli(monkeypatch, *argv) == 0
    assert calls == [sent]


def test_a_run_number_at_the_project_root_is_not_an_app(project, monkeypatch, capsys):
    add_app(project, "hello-world", "schedule: daily\n")
    monkeypatch.setattr(deploy, "dispatch", lambda *a: pytest.fail("dispatched"))
    assert run_cli(monkeypatch, "logs", "3") == 1
    assert "no app named '3'" in capsys.readouterr().out


@pytest.mark.parametrize("argv, extra", [([], ["--open"]), (["2"], ["2", "--open"])])
def test_logs_open_passes_the_run_number_only_when_one_is_given(project, monkeypatch, argv, extra):
    add_app(project, "hello-world", "schedule: daily\n")
    calls = []
    monkeypatch.setattr(deploy, "dispatch", lambda *a: calls.append(a) or 0)
    assert run_cli(monkeypatch, "logs", "hello-world", *argv, "--open") == 0
    assert calls == [("azure", "logs", "hello-world", False, ["--", *extra])]


def test_run_starts_a_powershell_app_through_the_wrapper(project, monkeypatch):
    monkeypatch.setenv("PSModulePath", "")
    folder = project / "ps-report"
    folder.mkdir()
    monkeypatch.setattr(powershell, "extract", lambda folder: {"files": []})
    monkeypatch.setattr(powershell, "install_for_run", lambda app: {"PSModulePath": "MODULE-PATH"})
    (folder / "report.ps1").write_text("")
    calls = []
    monkeypatch.setattr(lifecycle.subprocess, "Popen", started(lambda command, **kwargs: calls.append(
        (command, kwargs)) or subprocess.CompletedProcess(command, 0)))
    assert run_cli(monkeypatch, "run", "ps-report") == 0
    (command, kwargs), = calls
    assert command == ["uv", "run", "--project", str(project), "--script",
                       str(Path(cli.__file__).with_name("run_powershell.py")), str(folder)]
    assert kwargs["cwd"] == folder
    assert os.environ["PSModulePath"] == "MODULE-PATH"
    assert kwargs["env"] == dict(os.environ, PDT_PROJECT=str(project), PYTHONUNBUFFERED="1",
                                 PDT_RUN_ID=lifecycle.storage.RUN_ID)


def test_run_stops_when_a_powershell_module_does_not_install(project, monkeypatch, capsys):
    folder = project / "ps-report"
    folder.mkdir()
    (folder / "report.ps1").write_text("")

    def fail(app):
        raise powershell.PowerShellError("pdt could not install the PowerShell module ImportExcel")

    monkeypatch.setattr(powershell, "extract", lambda folder: {"files": []})
    monkeypatch.setattr(powershell, "install_for_run", fail)
    monkeypatch.setattr(lifecycle.subprocess, "Popen", lambda *a, **k: pytest.fail("the app ran"))
    assert run_cli(monkeypatch, "run", "ps-report") == 1
    assert "ps-report: pdt could not install the PowerShell module ImportExcel" in capsys.readouterr().out


def test_run_starts_the_run_py_that_replaces_the_wrapper(project, monkeypatch):
    monkeypatch.setenv("PSModulePath", "")
    folder = project / "ps-report"
    folder.mkdir()
    monkeypatch.setattr(powershell, "extract", lambda folder: {"files": []})
    monkeypatch.setattr(powershell, "install_for_run", lambda app: {"PSModulePath": "MODULE-PATH"})
    for name in ("report.ps1", "requirements.psd1", "run.py"):
        (folder / name).write_text("")
    calls = []
    monkeypatch.setattr(lifecycle.subprocess, "Popen", started(lambda command, **kwargs: calls.append(
        (command, kwargs)) or subprocess.CompletedProcess(command, 0)))
    assert run_cli(monkeypatch, "run", "ps-report") == 0
    (command, kwargs), = calls
    assert command == ["uv", "run", "--script", "run.py"]
    assert kwargs["cwd"] == folder
    assert kwargs["env"]["PDT_RUN_ID"] == lifecycle.storage.RUN_ID
    assert os.environ["PSModulePath"] == "MODULE-PATH"


@pytest.mark.parametrize("command", [["init"], ["deploy", "hello-world"],
                                     ["destroy", "hello-world"], ["secrets", "hello-world"]])
def test_y_is_short_for_yes(command):
    parser = cli.build_parser()
    assert parser.parse_args([*command, "-y"]).yes
    assert parser.parse_args([*command, "--yes"]).yes
    assert not parser.parse_args(command).yes


def test_new_takes_from_scripts_but_not_together_with_from(monkeypatch, capsys):
    parser = cli.build_parser()
    args = parser.parse_args(["new", "ad-report", "--from-scripts"])
    assert args.from_scripts and args.source is None
    with pytest.raises(SystemExit):
        parser.parse_args(["new", "ad-report", "--from-scripts", "--from", "hello-world"])
    assert "not allowed with argument" in capsys.readouterr().err


def test_runs_and_logs_forward_their_flags_after_a_separator(project, monkeypatch):
    add_app(project, "hello-world", "schedule: daily\n")
    calls = []
    monkeypatch.setattr(deploy, "dispatch", lambda *a, **k: calls.append(a) or 0)
    assert run_cli(monkeypatch, "runs", "hello-world", "--json") == 0
    assert run_cli(monkeypatch, "logs", "hello-world") == 0
    assert run_cli(monkeypatch, "logs", "hello-world", "3", "--failed", "--errors") == 0
    assert run_cli(monkeypatch, "runs", "hello-world", "--since", "3d", "--span", "1d",
                   "--count", "5") == 0
    assert run_cli(monkeypatch, "logs", "hello-world", "--count", "5", "--since", "3d",
                   "--span", "1d") == 0
    assert run_cli(monkeypatch, "logs", "hello-world", "--lines", "50", "--head") == 0
    assert run_cli(monkeypatch, "logs", "hello-world", "--follow") == 0
    assert run_cli(monkeypatch, "logs", "hello-world", "--no-follow") == 0
    assert calls == [
        ("azure", "runs", "hello-world", False, ["--", "--json"]),
        ("azure", "logs", "hello-world", False, ["--", "1"]),
        ("azure", "logs", "hello-world", False, ["--", "3", "--failed", "--errors"]),
        ("azure", "runs", "hello-world", False,
         ["--", "--since", "3d", "--span", "1d", "--count", "5"]),
        ("azure", "logs", "hello-world", False,
         ["--", "1", "--since", "3d", "--span", "1d", "--count", "5"]),
        ("azure", "logs", "hello-world", False, ["--", "1", "--lines", "50", "--head"]),
        ("azure", "logs", "hello-world", False, ["--", "1", "--follow"]),
        ("azure", "logs", "hello-world", False, ["--", "1", "--no-follow"]),
    ]


def test_health_checks_every_enabled_app(project, monkeypatch, capsys):
    add_app(project, "hello-world", "schedule: daily\n")
    add_app(project, "not-ready", "enabled: false\n")
    add_app(project, "daily-report", "schedule: daily\n")
    calls = []

    def fake_output(provider, command, app_name, extra, stderr=None):
        calls.append((provider, command, app_name, extra))
        if app_name == "daily-report":
            return 0, "status line\n" + one_run("failed")
        return 0, NO_RUNS

    monkeypatch.setattr(deploy, "dispatch_output", fake_output)
    assert run_cli(monkeypatch, "health") == 1
    assert sorted(calls) == [("azure", "runs", name, ["--", "--json", "--health"])
                             for name in ("daily-report", "hello-world")]
    out = capsys.readouterr().out
    assert "not-ready" not in out
    assert "not yet run" in out
    assert "0 of 1 succeeded" in out


def fake_health(monkeypatch):
    calls = []
    monkeypatch.setattr(deploy, "health", lambda names, as_json: calls.append(names) or 0)
    return calls


def test_health_inside_an_app_folder_checks_only_that_app(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    monkeypatch.chdir(add_app(project, "daily-report"))
    calls = fake_health(monkeypatch)
    assert run_cli(monkeypatch, "health") == 0
    assert run_cli(monkeypatch, "health", "--all") == 0
    assert calls == [["daily-report"], ["daily-report", "hello-world"]]
    out = capsys.readouterr().out
    assert "Using app daily-report (current folder)." in out
    assert "pdt health --all" in out


def test_health_at_the_project_root_checks_every_app(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    add_app(project, "daily-report")
    calls = fake_health(monkeypatch)
    assert run_cli(monkeypatch, "health") == 0
    assert calls == [["daily-report", "hello-world"]]
    assert "current folder" not in capsys.readouterr().out


def test_health_json_inside_an_app_folder_has_no_extra_line(project, monkeypatch, capsys):
    monkeypatch.chdir(add_app(project, "daily-report"))
    calls = fake_health(monkeypatch)
    assert run_cli(monkeypatch, "health", "--json") == 0
    assert calls == [["daily-report"]]
    assert capsys.readouterr().out == ""


def test_health_with_an_app_and_all_is_refused(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    calls = fake_health(monkeypatch)
    assert run_cli(monkeypatch, "health", "hello-world", "--all") == 1
    assert calls == []
    assert "pick an app or --all, not both" in capsys.readouterr().out


def fake_deploys(monkeypatch, codes, seconds=0.0):
    calls = []

    def fake_deploy(name, assume_yes=False, run=None, rebuild=False, force=False):
        assert run is False
        calls.append((name, assume_yes))
        return codes.get(name, 0)

    def fake_process(name, args, env):
        calls.append((name, "--yes" in args))
        time.sleep(0 if codes.get(name) else seconds)
        return codes.get(name, 0), f"{name} first line\n{name} last line\n"

    monkeypatch.setattr(deploy, "deploy", fake_deploy)
    monkeypatch.setattr(deploy, "deploy_process", fake_process)
    return calls


def test_deploy_all_at_a_terminal_deploys_every_enabled_app_in_order(project, monkeypatch,
                                                                       capsys):
    add_app(project, "hello-world")
    add_app(project, "not-ready", "enabled: false\n")
    add_app(project, "daily-report")
    calls = fake_deploys(monkeypatch, {})
    answer(monkeypatch)
    assert run_cli(monkeypatch, "deploy", "--all") == 0
    assert calls == [("daily-report", False), ("hello-world", False)]
    out = capsys.readouterr().out
    assert "Deploying daily-report (1 of 2)" in out
    assert "Deploying hello-world (2 of 2)" in out
    assert "not-ready" not in out


def test_deploy_all_with_yes_deploys_one_app_alone_then_the_rest_in_parallel(project, monkeypatch,
                                                                              capsys):
    four_apps(project)
    calls = fake_deploys(monkeypatch, {})
    monkeypatch.setattr(deploy, "start_run", lambda name: pytest.fail("started a run"))
    assert run_cli(monkeypatch, "deploy", "--all", "--yes") == 0
    assert calls[0] == ("alpha", True)
    assert sorted(calls[1:]) == [("bravo", True), ("charlie", True), ("delta", True)]
    lines = capsys.readouterr().out.splitlines()
    assert "Deploying alpha (1 of 4)" in lines
    assert "Deploying 3 apps, at most 4 at once; the lines of each app print when its deploy ends." in lines
    for name in ("bravo", "charlie", "delta"):
        at = lines.index(f"{name} first line")
        assert lines[at - 1].startswith(f"Deploying {name} (")
        assert lines[at + 1] == f"{name} last line"


def test_a_parallel_deploy_passes_force_and_rebuild_to_each_app(project, monkeypatch):
    four_apps(project)
    flags = []
    monkeypatch.setattr(deploy, "deploy", lambda name, **kwargs: 0)
    monkeypatch.setattr(deploy, "deploy_process",
                        lambda name, args, env: (flags.append(args), (0, ""))[1])
    assert run_cli(monkeypatch, "deploy", "--all", "--yes", "--force") == 0
    assert run_cli(monkeypatch, "deploy", "--all", "--yes", "--rebuild") == 0
    assert flags == [["--yes", "--force"]] * 3 + [["--yes", "--rebuild"]] * 3


def test_deploy_all_deploys_the_first_app_with_storage_alone(project, monkeypatch):
    four_apps(project)
    for name in ("alpha", "bravo"):
        (project / name / "pdt.yml").write_text("storage: false\n")
    calls = fake_deploys(monkeypatch, {})
    monkeypatch.setattr(cli, "can_prompt", lambda interactive: False)
    assert run_cli(monkeypatch, "deploy", "--all") == 0
    assert calls[0] == ("charlie", False)
    assert sorted(calls[1:]) == [("alpha", False), ("bravo", False), ("delta", False)]


def test_a_parallel_deploy_names_the_apps_it_waits_for(project, monkeypatch, capsys):
    add_app(project, "alpha")
    add_app(project, "bravo")
    fake_deploys(monkeypatch, {}, seconds=0.3)
    monkeypatch.setattr(deploy, "DEPLOY_STATUS_SECONDS", 0.1)
    assert run_cli(monkeypatch, "deploy", "--all", "--yes") == 0
    assert "still deploying: bravo (0s)" in capsys.readouterr().out


def test_a_parallel_deploy_starts_no_app_after_a_failure(project, monkeypatch, capsys):
    for name in ("alpha", "bravo", "charlie", "delta", "echo"):
        add_app(project, name)
    calls = fake_deploys(monkeypatch, {"bravo": 3}, seconds=0.2)
    monkeypatch.setattr(deploy, "DEPLOY_PARALLEL", 2)
    monkeypatch.setattr(cli, "can_prompt", lambda interactive: False)
    assert run_cli(monkeypatch, "deploy", "--all") == 3
    assert sorted(calls) == [("alpha", False), ("bravo", False), ("charlie", False)]
    out = capsys.readouterr().out
    assert out.index("charlie last line") < out.index(STOP_HINT)


def answer(monkeypatch, *answers):
    questions = []
    queue = list(answers)

    def fake_confirm(question="Proceed?"):
        questions.append(question)
        return queue.pop(0)

    monkeypatch.setattr(cli, "can_prompt", lambda interactive: True)
    monkeypatch.setattr(console, "confirm", fake_confirm)
    return questions


def four_apps(project):
    for name in ("alpha", "bravo", "charlie", "delta"):
        add_app(project, name)


STOP_HINT = ("Fix the problem above and run pdt deploy --all again, "
             "or add --skip-failures to go on past it.")


def test_deploy_all_stops_when_the_person_will_not_skip(project, monkeypatch, capsys):
    four_apps(project)
    calls = fake_deploys(monkeypatch, {"bravo": 3})
    questions = answer(monkeypatch, False)
    assert run_cli(monkeypatch, "deploy", "--all") == 3
    assert calls == [("alpha", False), ("bravo", False)]
    assert questions == ["Skip the failing app bravo and deploy the rest?"]
    out = capsys.readouterr().out
    assert "bravo did not deploy." in out
    assert STOP_HINT in out


def test_deploy_all_with_skip_failures_runs_unattended(project, monkeypatch, capsys):
    four_apps(project)
    calls = fake_deploys(monkeypatch, {"bravo": 3})
    questions = answer(monkeypatch)
    assert run_cli(monkeypatch, "deploy", "--all", "--yes", "--skip-failures") == 1
    assert sorted(name for name, _ in calls) == ["alpha", "bravo", "charlie", "delta"]
    assert questions == []
    assert config.is_enabled("bravo")
    out = capsys.readouterr().out
    assert "bravo did not deploy." in out
    assert "Not deployed: bravo" in out


def test_skip_failures_without_all_is_refused(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    calls = fake_deploys(monkeypatch, {})
    assert run_cli(monkeypatch, "deploy", "hello-world", "--skip-failures") == 1
    assert calls == []
    assert "--skip-failures only works with --all" in capsys.readouterr().out


def test_deploy_all_with_yes_never_disables_an_app(project, monkeypatch, capsys):
    four_apps(project)
    calls = fake_deploys(monkeypatch, {"bravo": 3}, seconds=0.2)
    questions = answer(monkeypatch, True)
    assert run_cli(monkeypatch, "deploy", "--all", "--yes") == 1
    assert sorted(name for name, _ in calls) == ["alpha", "bravo", "charlie", "delta"]
    assert questions == ["Skip the failing app bravo and deploy the rest?"]
    assert config.is_enabled("bravo")
    assert "Not deployed: bravo" in capsys.readouterr().out


def test_deploy_all_skips_without_disabling_the_app(project, monkeypatch, capsys):
    four_apps(project)
    calls = fake_deploys(monkeypatch, {"bravo": 3})
    questions = answer(monkeypatch, True, False)
    assert run_cli(monkeypatch, "deploy", "--all") == 1
    assert [name for name, _ in calls] == ["alpha", "bravo", "charlie", "delta"]
    assert questions == ["Skip the failing app bravo and deploy the rest?",
                         "Disable the failing app bravo?"]
    assert config.is_enabled("bravo")
    assert not (project / "bravo" / "pdt.yml").exists()
    assert "Not deployed: bravo" in capsys.readouterr().out


def test_deploy_all_disables_a_skipped_app(project, monkeypatch, capsys):
    four_apps(project)
    (project / "bravo" / "pdt.yml").write_text("# my notes\nschedule: daily\n")
    fake_deploys(monkeypatch, {"bravo": 3})
    questions = answer(monkeypatch, True, True)
    assert run_cli(monkeypatch, "deploy", "--all") == 1
    assert "Skip the failing app bravo" in questions[0]
    assert "Disable the failing app bravo" in questions[1]
    assert not config.is_enabled("bravo")
    text = (project / "bravo" / "pdt.yml").read_text()
    assert "# my notes" in text
    assert "schedule: daily" in text
    out = capsys.readouterr().out
    assert f"Disabled bravo in {Path('bravo', 'pdt.yml')}." in out
    assert "Not deployed: bravo" in out


def test_deploy_all_with_no_terminal_stops_at_the_failure(project, monkeypatch, capsys):
    four_apps(project)
    calls = fake_deploys(monkeypatch, {"alpha": 3})
    questions = answer(monkeypatch)
    monkeypatch.setattr(cli, "can_prompt", lambda interactive: False)
    assert run_cli(monkeypatch, "deploy", "--all") == 3
    assert calls == [("alpha", False)]
    assert questions == []
    assert STOP_HINT in capsys.readouterr().out


def test_deploy_all_with_an_app_name_is_refused(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    calls = fake_deploys(monkeypatch, {})
    assert run_cli(monkeypatch, "deploy", "hello-world", "--all") == 1
    assert calls == []
    assert "pick an app or --all, not both" in capsys.readouterr().out


def test_deploy_all_goes_on_past_a_declined_app(project, monkeypatch, capsys):
    four_apps(project)
    calls = fake_deploys(monkeypatch, {"bravo": deploy.DECLINED})
    questions = answer(monkeypatch)
    assert run_cli(monkeypatch, "deploy", "--all") == 1
    assert [name for name, _ in calls] == ["alpha", "bravo", "charlie", "delta"]
    assert questions == []
    assert config.is_enabled("bravo")
    out = capsys.readouterr().out
    assert "bravo did not deploy." not in out
    assert "Not deployed: bravo" in out


def fake_destroys(monkeypatch, codes, raises=None):
    calls = []

    def fake_destroy(name, assume_yes=False):
        calls.append((name, assume_yes))
        if name == raises:
            raise KeyboardInterrupt
        return codes.get(name, 0)

    monkeypatch.setattr(deploy, "destroy", fake_destroy)
    return calls


def four_deployed(project):
    four_apps(project)
    for name in ("alpha", "bravo", "charlie", "delta"):
        config.mark_deployed(name, True)


def test_destroy_all_destroys_every_deployed_app_in_order(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    add_app(project, "idle")
    add_app(project, "not-ready", "enabled: false\n")
    add_app(project, "daily-report")
    config.mark_deployed("hello-world", True)
    config.mark_deployed("daily-report", True)
    calls = fake_destroys(monkeypatch, {})
    assert run_cli(monkeypatch, "destroy", "--all", "--yes") == 0
    assert calls == [("daily-report", True), ("hello-world", True)]
    out = capsys.readouterr().out
    assert "Destroying daily-report (1 of 2)" in out
    assert "Destroying hello-world (2 of 2)" in out
    assert out.count("Not deployed, so nothing to destroy: idle") == 1
    assert "not-ready" not in out


def test_destroy_all_lists_the_apps_unless_yes(project, monkeypatch, capsys):
    four_deployed(project)
    fake_destroys(monkeypatch, {})
    answer(monkeypatch)
    assert run_cli(monkeypatch, "destroy", "--all") == 0
    out = capsys.readouterr().out
    assert out.index("pdt destroy --all will destroy these apps") < out.index("Destroying alpha")
    assert run_cli(monkeypatch, "destroy", "--all", "--yes") == 0
    assert "will destroy these apps" not in capsys.readouterr().out


def test_destroy_all_never_offers_to_disable_an_app(project, monkeypatch, capsys):
    four_deployed(project)
    fake_destroys(monkeypatch, {"bravo": 3})
    questions = answer(monkeypatch, True)
    assert run_cli(monkeypatch, "destroy", "--all", "--yes") == 1
    assert questions == ["Skip the failing app bravo and destroy the rest?"]
    assert config.is_enabled("bravo")


def test_destroy_all_stops_on_ctrl_c(project, monkeypatch, capsys):
    four_deployed(project)
    calls = fake_destroys(monkeypatch, {}, raises="bravo")
    assert run_cli(monkeypatch, "destroy", "--all", "--yes") == 130
    assert [name for name, _ in calls] == ["alpha", "bravo"]


def test_destroy_all_with_no_deployed_app_does_nothing(project, monkeypatch, capsys):
    four_apps(project)
    calls = fake_destroys(monkeypatch, {})
    assert run_cli(monkeypatch, "destroy", "--all", "--yes") == 0
    assert calls == []
    assert "No app is deployed, so there is nothing to destroy." in capsys.readouterr().out


def test_destroy_all_with_an_app_name_is_refused(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    calls = fake_destroys(monkeypatch, {})
    assert run_cli(monkeypatch, "destroy", "hello-world", "--all") == 1
    assert calls == []
    assert "pick an app or --all, not both" in capsys.readouterr().out


def test_destroy_skip_failures_without_all_is_refused(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    calls = fake_destroys(monkeypatch, {})
    assert run_cli(monkeypatch, "destroy", "hello-world", "--skip-failures") == 1
    assert calls == []
    assert "--skip-failures only works with --all" in capsys.readouterr().out


NO_RUNS = '{"deployed": true, "runs": []}\n'


def one_run(status):
    return json.dumps({"deployed": True, "runs": [
        {"id": "e1", "started": "2026-09-23T10:00:00+00:00", "ended": "2026-09-23T10:00:12+00:00",
         "status": status, "exit_code": 0, "number": 1}]}) + "\n"


def test_health_keeps_the_app_order_when_apps_finish_in_another_order(project, monkeypatch,
                                                                      capsys):
    names = ["app-a", "app-b", "app-c", "app-d"]
    for name in names:
        add_app(project, name)
    finished = []
    done = {name: threading.Event() for name in names}

    def fake_output(provider, command, app_name, extra, stderr=None):
        later = names[names.index(app_name) + 1:]
        if later:
            assert done[later[0]].wait(5)
        stderr.write(f"line from {app_name}\n")
        finished.append(app_name)
        done[app_name].set()
        return 0, one_run("succeeded")

    monkeypatch.setattr(deploy, "dispatch_output", fake_output)
    assert run_cli(monkeypatch, "health", "--all") == 0
    assert finished == names[::-1]
    captured = capsys.readouterr()
    assert [line.split()[0] for line in captured.out.splitlines() if "app-" in line] == names
    assert captured.err == "checking: 4 apps\n" + "".join(f"line from {name}\n" for name in names)


def test_health_runs_at_most_health_parallel_apps_at_once(project, monkeypatch, capsys):
    for i in range(7):
        add_app(project, f"app-{i}")
    monkeypatch.setattr(deploy, "HEALTH_PARALLEL", 3)
    lock = threading.Lock()
    running, most = 0, 0

    def fake_output(provider, command, app_name, extra, stderr=None):
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.05)
        with lock:
            running -= 1
        return 0, NO_RUNS

    monkeypatch.setattr(deploy, "dispatch_output", fake_output)
    assert run_cli(monkeypatch, "health", "--all") == 0
    assert most == 3


def test_health_shows_every_app_when_one_fails(project, monkeypatch, capsys):
    for name in ("app-a", "app-b", "app-c"):
        add_app(project, name)
    monkeypatch.setattr(deploy, "child_can_ask", lambda: False)

    def fake_output(provider, command, app_name, extra, stderr=None):
        if app_name == "app-b":
            stderr.write("error: not signed in\n")
            return 1, ""
        return 0, one_run("succeeded")

    monkeypatch.setattr(deploy, "dispatch_output", fake_output)
    assert run_cli(monkeypatch, "health", "--all") == 1
    captured = capsys.readouterr()
    rows = [line.split()[:3] for line in captured.out.splitlines() if "app-" in line]
    assert rows == [["app-a", "yes", "ok"], ["app-b", "unknown", "unknown"],
                    ["app-c", "yes", "ok"]]
    assert captured.err == "checking: 3 apps\nerror: not signed in\n"


def test_health_shows_an_app_with_no_provider_as_not_deployed(project, monkeypatch, capsys):
    (project / "pdt.yml").write_text("platform: {}\n")
    add_app(project, "report")
    monkeypatch.setattr(deploy, "read_health", lambda *args: pytest.fail("asked a provider"))
    assert run_cli(monkeypatch, "health", "--json") == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert (row["deployed"], row["status"]) == (False, None)


def test_health_does_not_say_no_for_a_deployed_app_whose_provider_was_removed(
        project, monkeypatch, capsys):
    (project / "pdt.yml").write_text("platform: {}\n")
    add_app(project, "report")
    config.mark_deployed("report", {"provider": "aws"})
    assert run_cli(monkeypatch, "health", "--json") == 1
    answer = capsys.readouterr()
    assert json.loads(answer.out)[0]["deployed"] is None
    assert "platform.provider must be one of" in answer.err


def test_health_runs_a_failed_app_again_alone_when_it_can_ask_for_a_login(project, monkeypatch,
                                                                          capsys):
    for name in ("app-a", "app-b", "app-c"):
        add_app(project, name)
    monkeypatch.setattr(deploy, "child_can_ask", lambda: True)
    calls = []

    def fake_output(provider, command, app_name, extra, stderr=None):
        calls.append((app_name, stderr is None))
        if stderr is not None and app_name != "app-a":
            stderr.write("Log in first\n")
            return 1, ""
        return 0, one_run("succeeded")

    monkeypatch.setattr(deploy, "dispatch_output", fake_output)
    assert run_cli(monkeypatch, "health", "--all") == 0
    assert sorted(calls[:3]) == [("app-a", False), ("app-b", False), ("app-c", False)]
    assert calls[3:] == [("app-b", True), ("app-c", True)]
    assert "Log in first" not in capsys.readouterr().err


def test_health_json_lists_the_apps_in_order(project, monkeypatch, capsys):
    for name in ("app-a", "app-b"):
        add_app(project, name)
    add_app(project, "app-c", "platform:\n  provider: nowhere\n")
    monkeypatch.setattr(deploy, "child_can_ask", lambda: False)

    def fake_output(provider, command, app_name, extra, stderr=None):
        time.sleep(0.1 if app_name == "app-a" else 0)
        stderr.write(f"line from {app_name}\n")
        return (0, one_run("failed")) if app_name == "app-a" else (0, NO_RUNS)

    monkeypatch.setattr(deploy, "dispatch_output", fake_output)
    assert run_cli(monkeypatch, "health", "--all", "--json") == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == [
        {"app": "app-a", "deployed": True, "status": "failed", "last_run": "2026-09-23T10:00:00+00:00",
         "succeeded": 0, "runs": 1, "url": None},
        {"app": "app-b", "deployed": True, "status": "not yet run", "last_run": None, "succeeded": 0, "runs": 0,
         "url": None},
        {"app": "app-c", "deployed": None, "status": "unknown", "last_run": None, "succeeded": 0, "runs": 0,
         "url": None}]
    lines = captured.err.splitlines()
    assert lines[:2] == ["line from app-a", "line from app-b"]
    assert "platform.provider must be one of" in lines[2]


def test_health_and_list_json_give_a_web_app_its_url_and_a_job_none(project, monkeypatch,
                                                                    capsys):
    add_app(project, "report", "schedule: daily\n")
    add_app(project, "site", "app_profile: web\nweb:\n  auth:\n    provider: microsoft\n"
                             "    allowed_domains: [example.com]\n")
    url = "https://pdt-site-1234567.nice.eastus.azurecontainerapps.io/"

    def fake_output(provider, command, app_name, extra, stderr=None):
        if app_name == "report":
            return 0, one_run("succeeded")
        return 0, json.dumps({"deployed": True, "runs": [
            {"id": "pdt-site-1234567", "started": "2026-09-23T10:00:00+00:00", "ended": None,
             "status": "running", "exit_code": None, "number": 1, "url": url}]}) + "\n"

    monkeypatch.setattr(deploy, "dispatch_output", fake_output)
    assert run_cli(monkeypatch, "health", "--all") == 0
    assert capsys.readouterr().out.splitlines()[2].split()[-1] == url
    assert run_cli(monkeypatch, "health", "--all", "--json") == 0
    assert {row["app"]: row["url"] for row in json.loads(capsys.readouterr().out)} == {
        "report": None, "site": url}
    assert run_cli(monkeypatch, "list", "--json") == 0
    assert {record["name"]: record["url"] for record in json.loads(capsys.readouterr().out)} == {
        "report": None, "site": url}


PARSER_COMMANDS = cli.build_parser().commands
JSON_COMMANDS = [name for name, command in PARSER_COMMANDS.items()
                 if "--json" in command._option_string_actions]


def no_apps(project, monkeypatch):
    pass


def disabled_apps(project, monkeypatch):
    add_app(project, "hello-world", "enabled: false\n")


def no_project(project, monkeypatch):
    outside = project.parent / f"{project.name}-outside"
    outside.mkdir()
    monkeypatch.chdir(outside)


def provider_fails(project, monkeypatch):
    add_app(project, "hello-world", "schedule: daily\n")
    monkeypatch.setattr(deploy, "dispatch", lambda *a, **k: console.error("not signed in") or 1)
    monkeypatch.setattr(deploy, "dispatch_output", lambda *a: (1, ""))


def unknown_provider(project, monkeypatch):
    add_app(project, "hello-world", "platform:\n  provider: nowhere\n")


@pytest.mark.parametrize("case", [no_apps, disabled_apps, no_project, provider_fails,
                                  unknown_provider])
@pytest.mark.parametrize("command", JSON_COMMANDS)
def test_json_stdout_holds_only_json(project, monkeypatch, capsys, command, case):
    case(project, monkeypatch)
    takes_app = any(action.dest == "app" for action in PARSER_COMMANDS[command]._actions)
    named = takes_app and case not in (no_apps, disabled_apps)
    code = run_cli(monkeypatch, command, *(["hello-world"] if named else []), "--json")
    out = capsys.readouterr().out
    if case in (no_apps, disabled_apps):
        assert code == 0
    if out == "":
        assert code != 0
    else:
        json.loads(out)


@pytest.mark.parametrize("case", [no_apps, disabled_apps, no_project, provider_fails,
                                  unknown_provider])
def test_storage_ls_json_stdout_holds_only_json(project, monkeypatch, capsys, case):
    case(project, monkeypatch)
    named = [] if case in (no_apps, disabled_apps) else ["hello-world"]
    code = run_cli(monkeypatch, "storage", *named, "ls", "--json")
    out = capsys.readouterr().out
    if case in (no_apps, disabled_apps):
        assert (code, json.loads(out)) == (0, [])
    if out == "":
        assert code != 0
    else:
        json.loads(out)


@pytest.fixture
def report(project, monkeypatch):
    add_app(project, "warehouse", "schedule: hourly\n")
    add_app(project, "report", "schedule: daily\nstorage:\n  read: [warehouse]\n")
    folder = project / ".pdt" / "storage" / "warehouse"
    folder.mkdir(parents=True)
    (folder / "sales.csv").write_text("1,2")
    monkeypatch.delenv("PDT_STORAGE_URL", raising=False)
    monkeypatch.setenv("PDT_STORAGE_READ_URLS",
                       json.dumps({"warehouse": folder.as_uri() + "/"}))
    monkeypatch.chdir(project / "report")
    return project / "report"


def test_storage_reads_a_listed_app_via_read_urls_also_without_pdt_yml(
        report, tmp_path, monkeypatch, capsys):
    outside = tmp_path / "custom-container"
    outside.mkdir()
    monkeypatch.chdir(outside)
    assert run_cli(monkeypatch, "storage", "warehouse", "ls", "--recursive", "--json") == 0
    assert [entry["name"] for entry in json.loads(capsys.readouterr().out)] == ["sales.csv"]
    assert run_cli(monkeypatch, "storage", "warehouse", "get", "sales.csv", "copy.csv") == 0
    assert (outside / "copy.csv").read_text() == "1,2"


def test_storage_read_only_mode_refuses_unlisted_apps_writes_bad_flags_and_traversal(
        report, monkeypatch, capsys):
    assert run_cli(monkeypatch, "storage", "hello-world", "ls") == 1
    assert "may not read the storage of 'hello-world'" in capsys.readouterr().out
    assert run_cli(monkeypatch, "storage", "warehouse", "destroy") == 1
    assert "usage: pdt storage" in capsys.readouterr().out
    assert run_cli(monkeypatch, "storage", "warehouse", "ls", "--unknown") == 1
    assert "unknown option" in capsys.readouterr().out
    assert run_cli(monkeypatch, "storage", "warehouse", "get", "../other/secret.csv") == 1
    assert "invalid path" in capsys.readouterr().out
    assert run_cli(monkeypatch, "storage", "warehouse", "get", "missing.csv") == 1
    assert "was not found" in capsys.readouterr().out


def test_json_commands_are_found():
    assert {"list", "validate", "health", "runs", "logs"} <= set(JSON_COMMANDS)


@pytest.mark.parametrize("command", ["health", "runs", "logs"])
def test_json_without_apps_prints_an_empty_list(project, monkeypatch, capsys, command):
    assert run_cli(monkeypatch, command, "--json") == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == []
    assert "This project has no apps yet." in captured.err


@pytest.mark.parametrize("argv", [["storage"], ["health"], ["deploy", "--all"]])
def test_no_enabled_apps_says_so(project, monkeypatch, capsys, argv):
    add_app(project, "hello-world", "enabled: false\n")
    run_cli(monkeypatch, *argv)
    out = capsys.readouterr().out
    assert "This project has no enabled apps." in out
    assert "pdt list" in out
    assert "no apps yet" not in out
    assert "pdt new" not in out


def test_list_json_has_the_fields_the_table_shows(project, monkeypatch, capsys):
    add_app(project, "hello-world", "schedule: daily\n")
    add_app(project, "not-ready", "enabled: false\n")
    add_app(project, "broken", "platform: [1]\n")
    assert run_cli(monkeypatch, "list", "--json") == 0
    records = {record["name"]: record for record in json.loads(capsys.readouterr().out)}
    assert records["hello-world"] == {"name": "hello-world", "profile": "job", "schedule": "daily",
                                      "platform": "azure", "enabled": True, "paused": False,
                                      "error": None, "url": None}
    assert records["not-ready"]["enabled"] is False
    assert records["broken"]["platform"] is None
    assert records["broken"]["error"]


def test_validate_json_lists_each_problem_with_its_app(project, monkeypatch, capsys):
    add_app(project, "hello-world", "platform:\n  provider: nowhere\n")
    assert run_cli(monkeypatch, "validate", "--json") == 1
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False
    assert [problem["app"] for problem in result["problems"]] == ["hello-world"]
    assert "platform.provider must be one of" in result["problems"][0]["message"]


def test_validate_json_of_a_valid_project_prints_no_discovery_lines(project, monkeypatch, capsys):
    add_app(project, "hello-world", "schedule: daily\n")
    assert run_cli(monkeypatch, "validate", "--json") == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"ok": True, "problems": []}
    assert "Project folder" not in captured.err
    assert "runs run.py" not in captured.err


@pytest.fixture
def one_app_needs_a_secret(project, monkeypatch):
    monkeypatch.delenv("APP2_TOKEN", raising=False)
    add_app(project, "app1", "schedule: daily\n")
    add_app(project, "app2", "schedule: daily\nenv:\n  required: [APP2_TOKEN]\n")
    return project


def test_validate_checks_only_the_app_it_names(one_app_needs_a_secret, monkeypatch, capsys):
    assert run_cli(monkeypatch, "validate", "app1") == 0
    assert "app2" not in capsys.readouterr().out
    assert run_cli(monkeypatch, "validate", "app2", "--json") == 1
    assert [problem["app"] for problem in json.loads(capsys.readouterr().out)["problems"]] == ["app2"]


def test_validate_inside_an_app_folder_checks_that_app(one_app_needs_a_secret, monkeypatch):
    monkeypatch.chdir(one_app_needs_a_secret / "app1")
    assert run_cli(monkeypatch, "validate") == 0
    assert run_cli(monkeypatch, "validate", "--all") == 1


def test_validate_at_the_project_top_checks_every_app(one_app_needs_a_secret, monkeypatch, capsys):
    assert run_cli(monkeypatch, "validate") == 1
    capsys.readouterr()
    assert run_cli(monkeypatch, "validate", "--json") == 1
    assert [problem["app"] for problem in json.loads(capsys.readouterr().out)["problems"]] == ["app2"]


def test_validate_names_no_app_for_a_problem_every_app_shares(project, monkeypatch):
    (project / "pdt.yml").write_text("platform:\n  provider: azure\n  colour: blue\n")
    add_app(project, "hello-world")
    add_app(project, "daily-report")
    problems = config.validate_by_app()
    assert [app for app, problem in problems if "colour" in problem] == [None]


def test_a_provider_script_for_json_prints_only_the_data_on_stdout(project):
    src = Path(deploy.__file__).resolve().parent.parent
    code = (f"import subprocess, sys; sys.path.insert(0, {str(src)!r}); "
            "from pdt import console; console.json_output(); console.say('Signing in...'); "
            "subprocess.run([sys.executable, '-c', 'print(1)']); console.data('[]')")
    proc = subprocess.run([sys.executable, "-c", code], env=deploy.provider_env(["--", "--json"]),
                          check=True, capture_output=True, text=True)
    assert proc.stdout == "[]\n"
    assert proc.stderr == "Signing in...\n1\n"


@pytest.mark.parametrize("script", deploy.PROVIDERS.values())
def test_every_provider_script_starts_with_json_output(script):
    source = Path(deploy.__file__).with_name(script).read_text()
    assert 'if __name__ == "__main__":\n    console.json_output()\n' in source


def test_cloud_cli_passthroughs_are_registered():
    for name, script in cli.CLOUD_CLIS.items():
        path = Path(cli.__file__).with_name(script)
        assert path.exists(), f"pdt {name} points at a missing script"
        assert f'sys.argv[1] == "{name}"' in path.read_text(), (
            f"{script} has no `{name}` passthrough branch")


def test_pause_writes_the_key_and_tells_a_deployed_app(project, monkeypatch, capsys):
    add_app(project, "hello-world", "schedule: daily\n")
    calls = []
    monkeypatch.setattr(deploy, "dispatch", lambda *a, **k: calls.append(a) or 0)
    assert run_cli(monkeypatch, "pause", "hello-world") == 0
    assert (project / "hello-world" / "pdt.yml").read_text() == "schedule: daily\npause: true\n"
    assert calls == []
    assert "not deployed" in capsys.readouterr().out
    config.mark_deployed("hello-world", True)
    assert run_cli(monkeypatch, "unpause", "hello-world") == 0
    assert (project / "hello-world" / "pdt.yml").read_text() == "schedule: daily\npause: false\n"
    assert calls == [("azure", "unpause", "hello-world", False)]


def test_pause_writes_into_an_existing_config_yml(project, monkeypatch):
    folder = add_app(project, "hello-world")
    (folder / "config.yml").write_text("schedule: daily\n")
    monkeypatch.setattr(deploy, "dispatch", lambda *a, **k: 0)
    assert run_cli(monkeypatch, "pause", "hello-world") == 0
    assert (folder / "config.yml").read_text() == "schedule: daily\npause: true\n"
    assert not (folder / "pdt.yml").exists()


def test_list_shows_the_schedule_from_a_config_yml(project, monkeypatch, capsys):
    folder = add_app(project, "hello-world")
    (folder / "config.yml").write_text("schedule: weekly\n")
    assert run_cli(monkeypatch, "list") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "hello-world/config.yml: config.yml is deprecated. Rename it to pdt.yml."
    assert "weekly" in next(line for line in lines[1:] if "hello-world" in line)


def test_run_deployed_starts_the_deployed_job(project, monkeypatch, capsys):
    add_app(project, "hello-world", "schedule: daily\n")
    calls = []
    monkeypatch.setattr(deploy, "dispatch", lambda *a, **k: calls.append(a) or 0)
    assert run_cli(monkeypatch, "run", "hello-world", "--deployed") == 1
    assert "not deployed" in capsys.readouterr().out
    config.mark_deployed("hello-world", True)
    assert run_cli(monkeypatch, "run", "hello-world", "--deployed") == 0
    assert calls == [("azure", "start", "hello-world", False)]


def test_list_shows_whether_an_app_is_paused(project, monkeypatch, capsys):
    add_app(project, "hello-world", "schedule: daily\npause: true\n")
    add_app(project, "daily-report", "schedule: daily\n")
    assert run_cli(monkeypatch, "list") == 0
    lines = capsys.readouterr().out.splitlines()
    assert "paused" in lines[0]
    assert next(line for line in lines if "hello-world" in line).split()[-1] == "true"
    assert next(line for line in lines if "daily-report" in line).split()[-1] == "false"


def test_list_shows_a_disabled_app_and_names_leaves_it_out(project, monkeypatch, capsys):
    add_app(project, "hello-world")
    add_app(project, "not-ready")
    (project / "not-ready" / "pdt.yml").write_text("enabled: false\n")
    assert run_cli(monkeypatch, "list") == 0
    assert "not-ready" in capsys.readouterr().out
    assert run_cli(monkeypatch, "list", "--names") == 0
    assert capsys.readouterr().out.split() == ["hello-world"]
    assert run_cli(monkeypatch, "run", "not-ready") == 1
    assert "no app named 'not-ready'" in capsys.readouterr().out


def test_every_command_is_in_exactly_one_help_group():
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    grouped = [name for names in cli.COMMAND_GROUPS.values() for name in names]
    assert sorted(grouped + sorted(cli.HIDDEN_COMMANDS)) == sorted(sub.choices)
    assert len(grouped) == len(set(grouped))


def test_migrate_is_left_out_of_the_help_and_says_it_is_not_needed(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["pdt", "--help"])
    with pytest.raises(SystemExit):
        cli.main()
    assert "migrate" not in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["pdt", "migrate", "--help"])
    with pytest.raises(SystemExit):
        cli.main()
    assert "You do not need this" in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize("argv, hint", [
    (["lgos"], "Did you mean `pdt logs`?"),
    (["deploy", "--yse"], "Did you mean `--yes`?"),
    (["runs", "--sinse", "3d"], "Did you mean `--since`?"),
    (["completion", "zhs"], "Did you mean `pdt completion zsh`?"),
])
def test_a_mistyped_command_or_option_names_the_closest_one(monkeypatch, capsys, argv, hint):
    with pytest.raises(SystemExit) as stop:
        run_cli(monkeypatch, *argv)
    assert stop.value.code == 2
    assert capsys.readouterr().err.rstrip().endswith(hint)


def test_a_word_close_to_nothing_gets_no_hint(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        run_cli(monkeypatch, "xyzzy")
    assert "Did you mean" not in capsys.readouterr().err


def test_a_subcommand_error_shows_a_usage_line_that_runs(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        run_cli(monkeypatch, "logs", "--lines", "x")
    err = capsys.readouterr().err
    assert "pdt logs: error:" in err
    assert "<command> ..." not in err


def test_a_mistyped_app_names_the_closest_app(project, monkeypatch, capsys):
    add_app(project, "list-empty-security-groups", "schedule: daily\n")
    assert run_cli(monkeypatch, "logs", "list-empty-securty-groups") == 1
    assert ("no app named 'list-empty-securty-groups'. Did you mean "
            "`pdt logs list-empty-security-groups`?") in capsys.readouterr().out


def test_a_mistyped_secrets_action_names_the_closest_action(project, monkeypatch, capsys):
    add_app(project, "hello-world", "schedule: daily\n")
    assert run_cli(monkeypatch, "secrets", "hello-world", "sav") == 1
    assert "Did you mean `pdt secrets hello-world save`?" in capsys.readouterr().out


def test_secrets_takes_the_action_before_the_app(project, monkeypatch):
    add_app(project, "hello-world", "schedule: daily\n")
    monkeypatch.setattr(config, "check_env", lambda env: [])
    calls = []
    monkeypatch.setattr(deploy, "dispatch", lambda provider, *a, **k: calls.append(a) or 0)
    assert run_cli(monkeypatch, "secrets", "save", "hello-world") == 0
    assert calls == [("secrets", "hello-world", False, ["save"])]


def test_validate_says_it_scans_a_powershell_app(monkeypatch, capsys):
    def scan(app, provider):
        raise powershell.PowerShellError("pwsh failed")

    monkeypatch.setattr(powershell, "scan", scan)
    assert cli.powershell_problems("report", {"platform": {}}) == ["report: pwsh failed"]
    assert "Scanning the PowerShell scripts in report..." in capsys.readouterr().out


def test_deploy_all_with_run_deploys_every_app_then_runs_each_one(project, monkeypatch, capsys):
    four_apps(project)
    calls = fake_deploys(monkeypatch, {"bravo": 1})
    started = []
    monkeypatch.setattr(deploy, "start_run", lambda name: started.append(name) or (2 if name == "charlie" else 0))
    assert run_cli(monkeypatch, "deploy", "--all", "--yes", "--skip-failures", "--run") == 1
    assert sorted(name for name, _ in calls) == ["alpha", "bravo", "charlie", "delta"]
    assert started == ["alpha", "charlie", "delta"]
    out = capsys.readouterr().out
    assert "Running alpha (1 of 3)" in out
    assert "Not deployed: bravo" in out
    assert "Runs that failed: charlie" in out


@pytest.mark.parametrize("argv, rebuild", [((), None), (("--rebuild",), "1")])
def test_rebuild_reaches_the_provider_script_as_pdt_rebuild(project, monkeypatch, argv, rebuild):
    add_app(project, "hello-world", "schedule: daily\n")
    monkeypatch.delenv(REBUILD_ENV, raising=False)
    envs = []
    monkeypatch.setattr(deploy, "announce_install", lambda script: None)
    monkeypatch.setattr(deploy, "run_provider", lambda args, **kwargs: envs.append(
        kwargs["env"]) or SimpleNamespace(returncode=0))
    assert run_cli(monkeypatch, "deploy", "hello-world", "--yes", *argv) == 0
    assert [env.get(REBUILD_ENV) for env in envs] == [rebuild]


@pytest.mark.parametrize("argv", [("hello-world", "--yes", "--force"), ("--all", "--yes", "--force"),
                                  ("hello-world", "--plan", "--force")])
def test_force_reaches_the_provider_script_as_pdt_force(project, monkeypatch, argv):
    add_app(project, "hello-world", "schedule: daily\nplatform:\n  region: eastus\n")
    monkeypatch.delenv(FORCE_ENV, raising=False)
    envs = []
    monkeypatch.setattr(deploy, "announce_install", lambda script: None)
    monkeypatch.setattr(deploy, "run_provider", lambda args, **kwargs: envs.append(
        kwargs["env"]) or SimpleNamespace(returncode=0))
    assert run_cli(monkeypatch, "deploy", *argv) == 0
    assert [env.get(FORCE_ENV) for env in envs] == ["1"]


def test_run_deployed_follow_starts_the_job_and_follows_its_log(project, monkeypatch, capsys):
    add_app(project, "hello-world", "schedule: daily\n")
    config.mark_deployed("hello-world", True)
    calls = []
    monkeypatch.setattr(deploy, "dispatch", lambda *a, **k: calls.append(a) or 1)
    assert run_cli(monkeypatch, "run", "hello-world", "--deployed", "--follow") == 1
    assert calls == [("azure", "start", "hello-world", False, ["--", "--follow"])]
    assert "pdt runs hello-world" not in capsys.readouterr().out


@pytest.mark.parametrize("tool, script", [("az", "deploy_azure.py"), ("aws", "deploy_aws.py"),
                                          ("gcloud", "deploy_google_cloud.py")])
def test_a_cloud_cli_passthrough_runs_its_provider_script(monkeypatch, tool, script):
    calls = []
    monkeypatch.setattr(deploy, "announce_install", lambda script: None)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("subprocess.run"))
    monkeypatch.setattr(deploy, "run_provider", lambda args, **kwargs: calls.append(
        args) or SimpleNamespace(returncode=3))
    assert run_cli(monkeypatch, tool, "version") == 3
    assert calls[0][-3:] == [str(Path(cli.__file__).with_name(script)), tool, "version"]


def test_ctrl_c_in_a_cloud_cli_passthrough_exits_130(monkeypatch):
    monkeypatch.setattr(deploy, "announce_install", lambda script: None)

    def ctrl_c(args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(deploy, "run_provider", ctrl_c)
    assert run_cli(monkeypatch, "az", "version") == 130


def test_a_parallel_deploy_at_a_colour_terminal_keeps_the_colour_of_each_app(project, monkeypatch):
    add_app(project, "alpha")
    add_app(project, "bravo")
    out = io.StringIO()
    monkeypatch.setattr(console, "_console", console.MainThreadConsole(
        file=out, force_terminal=True, color_system="truecolor", width=30))
    monkeypatch.setattr(deploy, "deploy", lambda name, **kwargs: 0)
    colours = []

    def child(name, args, env):
        colours.append(env.get("PDT_COLOR_SYSTEM"))
        return 0, "\x1b[1;31merror:\x1b[0m " + "word " * 12 + "\n"

    monkeypatch.setattr(deploy, "deploy_process", child)
    assert run_cli(monkeypatch, "deploy", "--all", "--yes") == 0
    assert colours == ["truecolor"]
    assert "\x1b[1;31merror:\x1b[0m word word word word\n" in out.getvalue()


def at_terminal(monkeypatch, replies, confirms=()):
    replies, confirms = iter(replies), iter(confirms)
    monkeypatch.setattr(scaffold, "can_prompt", lambda interactive: True)
    monkeypatch.setattr(console, "ask", lambda question, default="": next(replies))
    monkeypatch.setattr(console, "confirm", lambda *a, **k: next(confirms))


def test_validate_asks_where_jobs_run_when_no_provider_is_set(project, monkeypatch, capsys):
    (project / "pdt.yml").write_text("apps: []\n")
    add_app(project, "report")
    at_terminal(monkeypatch, ["2", "us-east-2", "America/Chicago"])
    assert run_cli(monkeypatch, "validate") == 0
    assert config.load_yaml(project / "pdt.yml")["platform"] == {
        "provider": "aws", "region": "us-east-2", "timezone": "America/Chicago"}
    assert "Configuration is valid." in capsys.readouterr().out


def test_a_provider_typo_gets_the_close_match_and_the_command_goes_on(project, monkeypatch):
    add_app(project, "report", "platform:\n  provider: gogle-cloud\n")
    at_terminal(monkeypatch, [], [True])
    calls = []
    monkeypatch.setattr(deploy, "dispatch", lambda provider, *args, **kwargs: calls.append(provider) or 0)
    assert run_cli(monkeypatch, "runs", "report") == 0
    assert calls == ["google-cloud"]
    assert config.load_yaml(project / "report" / "pdt.yml")["platform"] == {"provider": "google-cloud"}


def test_a_provider_with_no_close_match_gets_the_menu(project, monkeypatch):
    add_app(project, "report", "platform:\n  provider: foo\n")
    at_terminal(monkeypatch, ["4"])
    monkeypatch.setattr(deploy, "dispatch", lambda provider, *args, **kwargs: 0)
    assert run_cli(monkeypatch, "runs", "report") == 0
    assert config.load_yaml(project / "report" / "pdt.yml")["platform"] == {"provider": "windows"}


def test_decide_later_asks_once_and_changes_nothing(project, monkeypatch, capsys):
    (project / "pdt.yml").write_text("apps: []\n")
    for name in ("app-a", "app-b"):
        add_app(project, name)
    monkeypatch.setattr(scaffold, "_decided_later", False)
    at_terminal(monkeypatch, ["5"])
    assert run_cli(monkeypatch, "health", "--all") == 1
    assert (project / "pdt.yml").read_text() == "apps: []\n"
    out = capsys.readouterr().out
    assert out.count("Where should your jobs run?") == 1
    assert out.count("Run `pdt init` to choose") == 2


def test_deploy_yes_asks_nothing_and_names_pdt_init(project, monkeypatch, capsys):
    (project / "pdt.yml").write_text("apps: []\n")
    add_app(project, "report")
    at_terminal(monkeypatch, [])
    assert run_cli(monkeypatch, "deploy", "report", "--yes") == 1
    assert "Run `pdt init` to choose" in capsys.readouterr().out
