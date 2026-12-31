import io
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from conftest import add_app, started
from rich.console import Console

from pdt import cli, config, console, deploy, lifecycle, scaffold
from pdt.utils import alerts


def record(monkeypatch, **more):
    seen = []
    transports = {"console": lifecycle.Transport(
        "console", frozenset(), lambda event, entry, unhandled: seen.append((event.name, unhandled)))}
    monkeypatch.setattr(lifecycle, "TRANSPORTS", {**transports, **more})
    return seen


def colour_output(monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(console, "_console", Console(
        file=out, highlight=False, soft_wrap=True, force_terminal=True, color_system="standard",
        width=200))
    return out


@pytest.mark.parametrize(("events", "exclude", "name", "sent"), [
    (["all"], [], "job:run-failed", True),
    ([], [], "job:run-failed", False),
    (["job:run-failed"], [], "job:run-completed", False),
    (["job:*"], [], "job:paused", True),
    (["job:*"], [], "app:deploy-failed", False),
    (None, ["job:run-started"], "job:run-completed", False),
    (["all"], ["job:run-started"], "job:run-started", False),
    (["all"], ["job:run-started"], "job:run-completed", True),
    (["*-failed"], ["app:*"], "app:deploy-failed", False),
    (["*-failed"], ["app:*"], "my-own:check-failed", True),
])
def test_an_entry_receives_an_event_in_events_and_not_in_exclude_events(
        events, exclude, name, sent):
    entry = {"type": "console", "exclude-events": exclude}
    if events is not None:
        entry["events"] = events
    alert = lifecycle.parse_alerts([entry], "pdt.yml")[0]
    assert lifecycle.receives(alert, name) is sent


def test_an_entry_with_neither_events_nor_exclude_events_is_an_error():
    with pytest.raises(config.ConfigError, match="needs events, for example events: \\[all\\]"):
        lifecycle.parse_alerts([{"type": "console"}], "pdt.yml")


def test_an_unknown_entry_key_names_the_key_and_the_keys_of_its_type(project, monkeypatch):
    add_app(project, "report", "alerts:\n  - type: console\n    event: [all]\n")
    assert ("report/pdt.yml: alerts: unknown key 'event'; a console entry takes: "
            "type, events, exclude-events" in config.validate())
    monkeypatch.setitem(lifecycle.TRANSPORTS, "webhook", lifecycle.Transport(
        "webhook", frozenset({"url"}), lambda event, entry, unhandled: None))
    assert lifecycle.parse_alerts([{"type": "webhook", "events": ["all"], "url": "x"}], "pdt.yml")


@pytest.mark.parametrize(("entry", "error"), [
    ({"type": "slack"}, "the slack alerts entry needs webhook or channel; run pdt alerts setup"),
    ({"type": "slack", "webhook": "B1", "channel": "ops"},
     "the slack alerts entry sets both webhook and channel; keep only one"),
    ({"type": "teams"}, "the teams alerts entry needs webhook; run pdt alerts setup"),
    ({"type": "teams", "channel": "ops"},
     "alerts: unknown key 'channel'; a teams entry takes: type, events, exclude-events, name, webhook"),
])
def test_a_chat_entry_sets_exactly_one_of_its_webhook_keys(entry, error):
    with pytest.raises(config.ConfigError, match=f"pdt.yml: {error}"):
        lifecycle.parse_entry({**entry, "events": ["all"]}, "pdt.yml")


def test_validate_names_an_unknown_alerts_type_and_the_known_types(project):
    add_app(project, "report", "alerts:\n  - type: slack-webhook\n    channel: pdt\n")
    assert ("report/pdt.yml: alerts type 'slack-webhook' is not known; use one of: console, slack, teams, email"
            in config.validate())


@pytest.mark.parametrize(("alerts", "seen"), [
    ("", [("job:paused", True)]),
    ("alerts:\n  - type: console\n    events: [all]\n", [("job:paused", False)]),
    ("alerts:\n  - type: console\n    events: [app:*]\n", [("job:paused", True)]),
    ("alerts:\n  - type: console\n    exclude-events: [unhandled]\n", []),
    ("alerts:\n  - type: console\n    events: [unhandled]\n    exclude-events: [job:*]\n", []),
    ("alerts:\n  - type: console\n    events: [unhandled, job:*]\n", [("job:paused", False)]),
])
def test_an_event_no_entry_receives_goes_to_the_unhandled_entries(project, monkeypatch,
                                                                  alerts, seen):
    (project / "pdt.yml").write_text(alerts)
    got = record(monkeypatch)
    lifecycle.emit("job:paused")
    assert got == seen


def test_every_entry_that_receives_an_event_gets_it_once(project, monkeypatch):
    (project / "pdt.yml").write_text(
        "alerts:\n  - type: console\n    events: [all]\n  - type: console\n"
        "    events: [job:*, job:paused]\n")
    seen = record(monkeypatch)
    lifecycle.emit("job:paused")
    assert seen == [("job:paused", False), ("job:paused", False)]


def test_the_app_alerts_replace_the_project_list(project, monkeypatch):
    (project / "pdt.yml").write_text("alerts:\n  - type: console\n    events: [job:*]\n")
    add_app(project, "report", "alerts:\n  - type: console\n    exclude-events: [unhandled]\n")
    seen = record(monkeypatch)
    lifecycle.emit("job:paused", app="report")
    lifecycle.emit("job:paused")
    assert seen == [("job:paused", False)]


@pytest.mark.parametrize(("project_alerts", "app_alerts", "seen"), [
    ("false", None, []),
    ("[{type: console, events: [all]}]", "false", []),
    ("false", "[{type: console, events: [all]}]", [("job:paused", False)]),
])
def test_alerts_false_turns_off_every_alert_and_the_most_specific_level_wins(
        project, monkeypatch, project_alerts, app_alerts, seen):
    (project / "pdt.yml").write_text(f"alerts: {project_alerts}\n")
    add_app(project, "report", "" if app_alerts is None else f"alerts: {app_alerts}\n")
    got = record(monkeypatch)
    lifecycle.emit("job:paused", app="report")
    assert got == seen


def test_alerts_true_is_an_error_that_names_a_list_or_false(project):
    (project / "pdt.yml").write_text("alerts: true\n")
    assert ("pdt.yml: alerts must be a list of entries, each with a type, or false"
            in config.validate())


@pytest.mark.parametrize("name", ["all", "unhandled"])
def test_all_and_unhandled_are_not_event_names(project, name):
    with pytest.raises(ValueError, match="reserved"):
        lifecycle.emit(name)


def test_the_console_prints_an_event_as_one_bold_alert_sentence_handled_or_not(
        project, monkeypatch):
    out = colour_output(monkeypatch)
    lifecycle.emit("job:run-completed", app="report", exit_code=0, run_id="d2142205")
    (project / "pdt.yml").write_text("alerts:\n  - type: console\n    events: [all]\n")
    lifecycle.emit("job:run-completed", app="report", exit_code=0, run_id="d2142205")
    assert out.getvalue().splitlines() == [
        "\x1b[1;35m[alert] Run of report completed\x1b[0m"] * 2


@pytest.mark.parametrize(("name", "params", "line"), [
    ("app:deploy-started", {"provider": "azure"}, "Deploying report to Azure"),
    ("app:deploy-completed", {"provider": "aws"}, "Deployed report to AWS"),
    ("app:deploy-failed", {"provider": "google-cloud", "exit_code": 1},
     "Deploy of report to Google Cloud failed"),
    ("app:deploy-failed", {"provider": "azure", "exit_code": 10, "reason": "declined"},
     "Deploy of report to Azure failed (declined)"),
    ("app:destroy-completed", {"provider": "windows"}, "Destroyed report on this computer"),
    ("job:run-started", {"provider": "aws", "run_id": "d2142205", "deployed": True,
                         "trigger": "schedule"}, "Run of report started"),
    ("job:run-failed", {"provider": "azure", "exit_code": 130, "reason": "interrupted",
                        "signal": "SIGINT", "state": "runs/*-d2142205/"},
     "Run of report failed (interrupted, exit code 130)"),
    ("job:run-failed", {"provider": "windows", "exit_code": 2, "state": "runs/*-d2142205/"},
     "Run of report failed (exit code 2)"),
    ("job:paused", {"provider": "azure", "deployed": False}, "Paused report"),
    ("job:unpaused", {"provider": "", "deployed": True}, "Unpaused report"),
    ("app:secrets-updated", {"provider": "google-cloud", "action": "set", "count": 1},
     "Updated the secrets of report on Google Cloud: 1 changed"),
    ("app:report-ready", {"provider": "azure"}, "Report ready: report"),
])
def test_each_event_is_a_sentence_without_its_time_or_run_id(
        project, monkeypatch, capsys, name, params, line):
    lifecycle.emit(name, project="proj", app="report", **params)
    assert capsys.readouterr().out == f"[alert] {line}\n"


def two_entries(project, kind):
    (project / "pdt.yml").write_text(
        f"alerts:\n  - type: {kind}\n    events: [all]\n  - type: console\n    events: [all]\n")


def test_a_failing_transport_warns_falls_back_to_the_console_and_the_run_goes_on(
        project, monkeypatch, capsys):
    def deliver(event, entry, unhandled):
        raise RuntimeError("no [route]")

    seen = record(monkeypatch, boom=lifecycle.Transport("boom", frozenset(), deliver))
    two_entries(project, "boom")
    code = lifecycle.run_job("report", "local", [sys.executable, "-c", "raise SystemExit(3)"],
                             project)
    assert code == 3
    assert seen == [("job:run-started", False), ("job:run-failed", False)]
    out, err = capsys.readouterr()
    assert err.count("The boom alert could not send job:run-failed: no [route]") == 1
    assert out.count("[alert] not delivered to boom: Run of report failed (exit code 3)\n") == 1


def test_a_delivery_past_the_time_limit_falls_back_to_the_console(project, monkeypatch, capsys):
    monkeypatch.setattr(lifecycle, "FLUSH_SECONDS", 0.2)
    release = threading.Event()
    record(monkeypatch, slow=lifecycle.Transport(
        "slow", frozenset(), lambda event, entry, unhandled: release.wait(5)))
    two_entries(project, "slow")
    started = time.monotonic()
    code = lifecycle.run_job("report", "local", [sys.executable, "-c", "raise SystemExit(0)"],
                             project)
    waited = time.monotonic() - started
    release.set()
    assert code == 0
    assert waited < 3
    out = capsys.readouterr().out
    assert "[alert] not delivered to slow: Run of report started\n" in out
    assert "[alert] not delivered to slow: Run of report completed\n" in out


def test_each_entry_gets_its_events_in_order(project, monkeypatch):
    got = {"a": [], "b": []}

    def deliver(event, entry, unhandled):
        time.sleep(0.01 if entry["exclude-events"] else 0)
        got["a" if entry["exclude-events"] else "b"].append(event.name)

    record(monkeypatch, queued=lifecycle.Transport("queued", frozenset(), deliver))
    (project / "pdt.yml").write_text(
        "alerts:\n  - type: queued\n    events: [all]\n    exclude-events: [app:*]\n"
        "  - type: queued\n    events: [all]\n")
    names = [f"job:event-{n}" for n in range(20)]
    for name in names:
        lifecycle.emit(name)
    lifecycle.flush()
    assert got == {"a": names, "b": names}


def test_run_job_names_the_run_and_its_exit_code(project, monkeypatch):
    seen = []
    monkeypatch.setattr(lifecycle, "emit", lambda name, **params: seen.append((name, params)))
    code = lifecycle.run_job("report", "local", [
        sys.executable, "-c",
        f"import os, sys; sys.exit(3 if os.environ['PDT_RUN_ID'] == {lifecycle.storage.RUN_ID!r} "
        "else 9)"], project)
    assert code == 3
    assert [name for name, _params in seen] == ["job:run-started", "job:run-failed"]
    assert seen[1][1]["exit_code"] == 3
    assert "reason" not in seen[1][1]
    assert seen[1][1]["run_id"] == seen[0][1]["run_id"]
    assert seen[1][1]["state"] == f"runs/*-{seen[0][1]['run_id']}/"


@pytest.mark.skipif(os.name == "nt", reason="sends a POSIX signal")
@pytest.mark.parametrize(("signum", "code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
def test_a_signal_to_run_job_stops_the_command_and_fails_the_run_interrupted(
        project, monkeypatch, signum, code):
    seen = []
    monkeypatch.setattr(lifecycle, "emit", lambda name, **params: seen.append((name, params)))
    ready = project / "ready"
    command = [sys.executable, "-c",
               f"import pathlib, time; pathlib.Path({str(ready)!r}).touch(); time.sleep(30)"]

    def send():
        while not ready.exists():
            threading.Event().wait(0.05)
        os.kill(os.getpid(), signum)

    before = signal.getsignal(signum)
    threading.Thread(target=send, daemon=True).start()
    assert lifecycle.run_job("report", "local", command, project) == code
    assert seen[-1][0] == "job:run-failed"
    assert seen[-1][1]["exit_code"] == code
    assert seen[-1][1]["reason"] == "interrupted"
    assert seen[-1][1]["signal"] == signum.name
    assert signal.getsignal(signum) == before


@pytest.mark.skipif(os.name == "nt", reason="sends a POSIX signal")
def test_a_platform_stop_of_a_deployed_web_app_completes_the_run(project, monkeypatch):
    seen = []
    monkeypatch.setattr(lifecycle, "emit", lambda name, **params: seen.append((name, params)))
    ready = project / "ready"
    command = [sys.executable, "-c",
               f"import pathlib, time; pathlib.Path({str(ready)!r}).touch(); time.sleep(30)"]

    def send():
        while not ready.exists():
            threading.Event().wait(0.05)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=send, daemon=True).start()
    assert lifecycle.run_job("site", "azure", command, project, deployed=True, server=True) == 0
    assert seen[-1][0] == "job:run-completed"
    assert seen[-1][1]["exit_code"] == 0 and seen[-1][1]["reason"] == "stopped"


@pytest.mark.parametrize("days, reason", (
    (15, None), (14, "the client secret of the sign-in ends on {day}; run pdt deploy site"),
    (-1, "the client secret of the sign-in ended on {day}; run pdt deploy site")))
def test_a_web_app_whose_sign_in_ends_soon_emits_a_failed_run_and_serves_on(
        project, monkeypatch, days, reason):
    seen = []
    monkeypatch.setattr(lifecycle, "emit", lambda name, **params: seen.append((name, params)))
    day = (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()
    monkeypatch.setenv("PDT_SIGNIN_ENDS", day)
    command = [sys.executable, "-c", "pass"]
    assert lifecycle.run_job("site", "azure", command, project, deployed=True, server=True) == 0
    failed = [params["reason"] for name, params in seen if name == "job:run-failed"]
    assert failed == ([reason.format(day=day)] if reason else [])
    assert seen[-1][0] == "job:run-completed"
    seen.clear()
    assert lifecycle.run_job("site", "azure", command, project, deployed=True) == 0
    assert [name for name, _ in seen] == ["job:run-started", "job:run-completed"]


def test_a_web_app_checks_the_end_of_its_sign_in_again_each_day(project, monkeypatch):
    seen = []
    monkeypatch.setattr(lifecycle, "emit", lambda name, **params: seen.append(name))
    monkeypatch.setattr(lifecycle, "DAY_SECONDS", 0.2)
    monkeypatch.setenv("PDT_SIGNIN_ENDS", datetime.now(timezone.utc).date().isoformat())
    command = [sys.executable, "-c", "import time; time.sleep(0.5)"]
    assert lifecycle.run_job("site", "azure", command, project, deployed=True, server=True) == 0
    assert seen.count("job:run-failed") >= 2


@pytest.mark.skipif(os.name == "nt", reason="sends a POSIX signal")
def test_a_web_app_whose_shutdown_fails_after_the_platform_stop_fails_the_run(project, monkeypatch):
    seen = []
    monkeypatch.setattr(lifecycle, "emit", lambda name, **params: seen.append((name, params)))
    ready = project / "ready"
    command = [sys.executable, "-c",
               "import pathlib, signal, sys, time\n"
               "signal.signal(signal.SIGTERM, lambda *args: sys.exit(1))\n"
               f"pathlib.Path({str(ready)!r}).touch()\ntime.sleep(30)"]

    def send():
        while not ready.exists():
            threading.Event().wait(0.05)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=send, daemon=True).start()
    assert lifecycle.run_job("site", "azure", command, project, deployed=True, server=True) == 1
    assert seen[-1][0] == "job:run-failed"
    assert seen[-1][1]["exit_code"] == 1 and seen[-1][1]["reason"] == "interrupted"


@pytest.fixture
def deployable(tmp_path, monkeypatch):
    monkeypatch.delenv("PDT_PROJECT", raising=False)
    monkeypatch.chdir(tmp_path)
    assert scaffold.init(None, assume_yes=True) == 0
    (tmp_path / "pdt.yml").write_text("platform:\n  provider: aws\n  region: us-east-1\n")
    seen = []
    monkeypatch.setattr(lifecycle, "emit", lambda name, **params: seen.append((name, params)))
    return seen


STEPS = {"deploy": lambda: deploy.deploy(scaffold.STARTER, assume_yes=True, run=False),
         "destroy": lambda: deploy.destroy(scaffold.STARTER, assume_yes=True)}


@pytest.mark.parametrize("command", STEPS)
def test_ctrl_c_in_a_deploy_or_destroy_fails_it_interrupted(deployable, monkeypatch, command):
    def dispatch(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(deploy, "dispatch", dispatch)
    with pytest.raises(KeyboardInterrupt):
        STEPS[command]()
    assert [(name, params.get("reason")) for name, params in deployable] == [
        (f"app:{command}-started", None), (f"app:{command}-failed", "interrupted")]


@pytest.mark.parametrize("command", STEPS)
@pytest.mark.parametrize(("code", "event", "reason"), [
    (deploy.DECLINED, "failed", "declined"),
    (130, "failed", "interrupted"),
    (1, "failed", None),
    (0, "completed", None),
])
def test_a_declined_plan_or_a_failure_fails_the_step_and_a_success_completes_it(
        deployable, monkeypatch, command, code, event, reason):
    monkeypatch.setattr(deploy, "dispatch", lambda *args, **kwargs: code)
    monkeypatch.setattr(deploy, "deployed_next_steps", lambda *args, **kwargs: None)
    assert STEPS[command]() == code
    assert [name for name, _ in deployable] == [f"app:{command}-started", f"app:{command}-{event}"]
    assert deployable[-1][1].get("reason") == reason
    assert deployable[-1][1]["app"] == scaffold.STARTER


@pytest.mark.parametrize(("deployed", "override", "trigger"), [
    (False, "schedule", "manual"),
    (True, "manual", "manual"),
    (True, "", "schedule"),
])
def test_a_run_says_if_it_is_deployed_and_what_started_it(project, monkeypatch, deployed,
                                                          override, trigger):
    seen = []
    monkeypatch.setattr(lifecycle, "emit", lambda name, **params: seen.append(params))
    monkeypatch.setenv("PDT_TRIGGER", override)
    lifecycle.run_job("report", "azure", [sys.executable, "-c", ""], project, deployed=deployed)
    assert [(p["provider"], p["deployed"], p["trigger"]) for p in seen] == [
        ("azure", deployed, trigger)] * 2


def test_pdt_run_names_the_configured_provider(project, monkeypatch):
    add_app(project, "report")
    seen = []
    monkeypatch.setattr(lifecycle, "emit", lambda name, **params: seen.append(params))
    monkeypatch.setattr("sys.argv", ["pdt", "run", "report"])
    monkeypatch.setattr(lifecycle.subprocess, "Popen", started(
        lambda command, **kwargs: SimpleNamespace(returncode=0)))
    assert cli.main() == 0
    assert (seen[0]["provider"], seen[0]["deployed"], seen[0]["trigger"]) == (
        "azure", False, "manual")


def test_an_mr_run_sends_the_trigger_mr_and_the_merge_request_number(project, monkeypatch):
    sent = []
    monkeypatch.setattr(lifecycle, "emit", lambda name, **params: sent.append((name, params)))
    monkeypatch.setenv(lifecycle.TRIGGER_ENV, "mr")
    monkeypatch.setenv(lifecycle.MR_IID_ENV, "12")
    lifecycle.run_job("report", "windows", [sys.executable, "-c", "raise SystemExit(0)"], project)
    started = sent[0][1]
    assert started["trigger"] == "mr" and started["mr_iid"] == "12"


def test_a_local_run_has_no_merge_request_number(project, monkeypatch):
    sent = []
    monkeypatch.setattr(lifecycle, "emit", lambda name, **params: sent.append((name, params)))
    monkeypatch.delenv(lifecycle.TRIGGER_ENV, raising=False)
    lifecycle.run_job("report", "windows", [sys.executable, "-c", "raise SystemExit(0)"], project)
    assert sent[0][1]["trigger"] == "manual" and "mr_iid" not in sent[0][1]


WRITE_OUTPUT = ("import os, pathlib; out = pathlib.Path(os.environ['PDT_OUTPUT_DIR']); "
                "(out / 'report.csv').write_text('a,b\\n'); (out / 'notes').mkdir(); "
                "(out / 'notes' / 'summary.txt').write_text('done')")


def kept_runs(store_folder):
    return sorted(path.relative_to(store_folder / "runs").as_posix()
                  for path in (store_folder / "runs").rglob("*") if path.is_file())


@pytest.mark.parametrize(("provider", "code"), [("windows", 0), ("aws", 0), ("local", 4)])
def test_every_run_keeps_the_files_of_its_output_folder_in_the_store(
        project, monkeypatch, capsys, provider, code):
    app = add_app(project, "report")
    store = project / "store"
    monkeypatch.setenv("PDT_STORAGE_URL", store.as_uri() + "/")
    command = [sys.executable, "-c", f"{WRITE_OUTPUT}; raise SystemExit({code})"]
    assert lifecycle.run_job("report", provider, command, app) == code
    run = f"{lifecycle.storage.RUN_ID}"
    kept = kept_runs(store)
    folder = kept[0].split("/")[0]
    assert folder.endswith(f"-{run}")
    assert kept == [f"{folder}/_done", f"{folder}/notes/summary.txt", f"{folder}/report.csv"]
    assert (app / ".pdt" / "runs" / run / "output" / "report.csv").read_text() == "a,b\n"
    assert f"kept 2 output file(s) in {store.as_uri()}/runs/{folder}/" in capsys.readouterr().out


def test_a_run_with_no_storage_url_keeps_its_files_in_the_project_store(project):
    app = add_app(project, "report")
    assert lifecycle.run_job("report", "local", [sys.executable, "-c", WRITE_OUTPUT], app) == 0
    assert len(kept_runs(project / ".pdt" / "storage" / "report")) == 3


def test_a_run_that_sent_its_own_run_folder_is_not_sent_again(project, monkeypatch):
    app = add_app(project, "report")
    store = project / "store"
    monkeypatch.setenv("PDT_STORAGE_URL", store.as_uri() + "/")
    sent_by_the_app = (f"{WRITE_OUTPUT}; from pdt.utils import storage; s = storage.store(); "
                       "s.push(out, s.run_folder() + 'output/')")
    pushes = []
    original = lifecycle.storage.Store.push
    monkeypatch.setattr(lifecycle.storage.Store, "push",
                        lambda self, *args, **kwargs: pushes.append(args) or original(self, *args, **kwargs))
    monkeypatch.setenv("PYTHONPATH", str(lifecycle.Path(lifecycle.__file__).resolve().parent.parent))
    assert lifecycle.run_job("report", "windows", [sys.executable, "-c", sent_by_the_app], app) == 0
    assert pushes == []
    assert [path.split("/", 1)[1] for path in kept_runs(store)] == [
        "output/_done", "output/notes/summary.txt", "output/report.csv"]


def test_an_app_with_storage_off_keeps_nothing(project, monkeypatch):
    app = add_app(project, "report", "storage: false\n")
    store = project / "store"
    monkeypatch.setenv("PDT_STORAGE_URL", store.as_uri() + "/")
    assert lifecycle.run_job("report", "aws", [sys.executable, "-c", WRITE_OUTPUT], app) == 0
    assert not store.exists()


def test_a_store_pdt_cannot_reach_is_a_warning_and_keeps_the_exit_code(project, monkeypatch, capsys):
    app = add_app(project, "report")
    monkeypatch.setenv("PDT_STORAGE_URL", "nope://bucket/report/")
    command = [sys.executable, "-c", f"{WRITE_OUTPUT}; raise SystemExit(5)"]
    assert lifecycle.run_job("report", "aws", command, app) == 5
    assert "pdt did not keep the output files of this run: KeyError" in " ".join(
        capsys.readouterr().out.split())


def test_an_empty_output_folder_reaches_no_store(project, monkeypatch):
    app = add_app(project, "report")
    monkeypatch.setenv("PDT_STORAGE_URL", "nope://bucket/report/")
    seen = []
    monkeypatch.setattr(lifecycle.storage, "Store", lambda *args: seen.append(args))
    command = [sys.executable, "-c", "import os, sys; sys.exit(0 if os.environ['PDT_OUTPUT_DIR'] else 1)"]
    assert lifecycle.run_job("report", "windows", command, app) == 0
    assert seen == []


@pytest.mark.parametrize(("name", "error"), [
    ("job:run-failed", "in a group that pdt keeps for its own events (app:, job:)"),
    ("app:over-limit", "in a group that pdt keeps for its own events (app:, job:)"),
    ("over-limit", "is not an event name; use <group>:<name>"),
    ("Reports:Over", "is not an event name; use <group>:<name>"),
])
def test_an_app_sends_no_event_without_a_group_or_in_a_group_of_pdt(project, monkeypatch,
                                                                     name, error):
    monkeypatch.chdir(add_app(project, "app1"))
    seen = record(monkeypatch)
    with pytest.raises(ValueError, match=re.escape(error)):
        alerts.send(name, "Two reports are over the limit")
    assert seen == []


def test_with_no_alerts_entry_a_local_send_prints_the_alert_and_its_text(project, monkeypatch):
    monkeypatch.chdir(add_app(project, "app1"))
    out = io.StringIO()
    monkeypatch.setattr(console, "_console", Console(file=out, width=200))
    alerts.send("reports:over-limit", "Two reports are over the limit")
    assert ("Over limit: app1: Two reports are over the limit"
            in out.getvalue())


@pytest.mark.parametrize("text", ["", "   "])
def test_an_alert_with_no_text_raises_and_sends_nothing(project, monkeypatch, text):
    monkeypatch.chdir(add_app(project, "app1"))
    seen = record(monkeypatch)
    with pytest.raises(ValueError, match="the alert reports:over-limit has no text, so pdt sent "
                                         "nothing"):
        alerts.send("reports:over-limit", text)
    assert seen == []


@pytest.mark.parametrize(("argv", "error"), [
    (["reports:over-limit", " "], "the alert reports:over-limit has no text"),
    (["", "Two reports are over the limit"], "'' is not an event name"),
])
def test_pdt_alert_with_no_text_or_no_name_exits_1_and_sends_nothing(project, monkeypatch,
                                                                     capsys, argv, error):
    monkeypatch.chdir(add_app(project, "app1"))
    seen = record(monkeypatch)
    monkeypatch.setattr("sys.argv", ["pdt", "alert", *argv])
    assert cli.main() == 1
    assert f"error: {error}" in capsys.readouterr().out
    assert seen == []


@pytest.mark.parametrize(("found", "line"), [
    ("0.1.17", "pdt: version 0.1.17\n"),
    ("", "pdt: version not found\n"),
])
def test_a_deployed_run_starts_its_log_with_the_version_of_the_apps_own_pdt(
        project, monkeypatch, capsys, found, line):
    add_app(project, "report")
    monkeypatch.chdir(project / "report")
    monkeypatch.setattr(lifecycle, "app_version", lambda: found)
    monkeypatch.setattr(lifecycle, "run_job", lambda *args, **kwargs: 0)
    assert lifecycle.main(["--", sys.executable, "-c", ""]) == 0
    assert capsys.readouterr().out == line


def a_command(folder, name="pdt"):
    """A file that shutil.which finds as `name` in `folder` on every system."""
    folder.mkdir(parents=True, exist_ok=True)
    for file in (folder / name, folder / f"{name}.exe"):
        file.write_text("")
        file.chmod(0o755)
    return folder


@pytest.fixture
def uv_finds(tmp_path, monkeypatch):
    """`uv python find --script run.py` answers with the Python in `env`, and `pdt --version`
    answers 0.1.17; each call is recorded."""
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args[1:] == ["python", "find", "--script", "run.py"]:
            return SimpleNamespace(returncode=0, stdout=str(tmp_path / "env" / "bin" / "python"))
        return SimpleNamespace(returncode=0, stdout="0.1.17\n")

    monkeypatch.setattr(lifecycle.subprocess, "run", run)
    monkeypatch.chdir(tmp_path)
    return calls


def test_an_app_with_a_run_py_asks_the_pdt_its_pin_installed(tmp_path, uv_finds, monkeypatch):
    (tmp_path / "run.py").write_text("")
    a_command(tmp_path / "env" / "bin")
    (tmp_path / "env" / "pyvenv.cfg").write_text("")
    monkeypatch.setenv("PATH", str(a_command(tmp_path / "elsewhere")))
    assert lifecycle.app_version() == "0.1.17"
    assert uv_finds[-1][0].startswith(str(tmp_path / "env" / "bin" / "pdt"))
    assert uv_finds[-1][1:] == ["--version"]


def test_before_uv_made_the_run_py_environment_no_pdt_answers(tmp_path, uv_finds, monkeypatch):
    (tmp_path / "run.py").write_text("")
    a_command(tmp_path / "env" / "bin")
    monkeypatch.setenv("PATH", str(a_command(tmp_path / "elsewhere")))
    assert lifecycle.app_version() == ""
    assert len(uv_finds) == 1


def test_an_app_with_no_run_py_asks_the_pdt_on_the_path(tmp_path, uv_finds, monkeypatch):
    monkeypatch.setenv("PATH", str(a_command(tmp_path / "opt" / "pdt" / "bin")))
    assert lifecycle.app_version() == "0.1.17"
    assert uv_finds[-1][0].startswith(str(tmp_path / "opt" / "pdt" / "bin" / "pdt"))


def test_a_pdt_that_fails_or_cannot_start_gives_no_version(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(a_command(tmp_path / "bin")))
    monkeypatch.setattr(lifecycle.subprocess, "run",
                        lambda args, **kwargs: SimpleNamespace(returncode=2, stdout="usage"))
    assert lifecycle.app_version() == ""

    def cannot_start(args, **kwargs):
        raise OSError("no such file")

    monkeypatch.setattr(lifecycle.subprocess, "run", cannot_start)
    assert lifecycle.app_version() == ""
