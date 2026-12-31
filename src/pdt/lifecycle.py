#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.15"
# dependencies = [
#     "pyyaml",
#     "python-dotenv",
#     "rich",
#     "cryptography",
#     "pyjwt",
#     "certifi",
#     "fsspec",
# ]
# ///
"""Lifecycle events: a name, the UTC time, and a few parameters.

usage: lifecycle.py -- <command...>

`emit` gives each event to every entry of the app's `alerts:` list that
receives it, once per entry and in config order, through the entry's type
in TRANSPORTS. An entry receives an event that matches at least one name in
its `events` and no name in its `exclude-events`; a name may hold a `*`
glob, and `all` is every event. An event that no entry receives this way is
unhandled, and goes to each entry with `unhandled` in its `events` (its
`exclude-events` still apply). When no entry names `unhandled` in `events`
or `exclude-events`, the list ends with the implicit entry
{type: console, events: [unhandled]}, so with no `alerts:` the console
prints every event. `alerts: false` is an empty list with no
implicit entry, so no entry receives any event.

A Transport is a name, the extra entry keys it allows, and
`deliver(event, entry, unhandled)`, where `unhandled` says the entry got the
event through `unhandled`. `secrets(entry)` and `optional(entry)` name the env
vars the entry reads, and `problem(entry)` is what is wrong with its own keys,
or "". `options` names the settings that an app's own alert may give this type in
`Event.options[<type>]`, which no other type reads, and `options_problem` checks
their values. The console type prints one `[alert]` line with
the sentence of pdt.alert_message.event_sentence, the same line for a handled
and an unhandled event. The slack type (pdt.slack) posts to a Slack channel,
the teams type (pdt.teams) posts to a Teams channel, and the email type
(pdt.email_alert) sends an email.
`deliver` must not change the event. The console prints at once; every
other transport delivers on a thread of its own entry, one event at a time
in emit order, so `emit` returns at once. `flush`, which `run_job` and the
end of every pdt command call, waits for every open delivery for at most
FLUSH_SECONDS in total, or the longer `flush_seconds` of the type. An event
that a transport did not deliver in that time, or whose `deliver` raised (with
a warning on stderr that names the error), prints on the console marked `not
delivered to <type>`. A
transport never changes the exit code of a run, a deploy, or a destroy, and pdt emits
no event about a failed delivery.

`job:` names are events of a scheduled job's run, `app:` names are events
of the app itself. The names pdt emits are the constants below. An app sends
its own event with pdt.utils.alerts.send or `pdt alert`, under a name
`<group>:<name>` that `custom_event_problem` accepts, in a group other than
RESERVED_GROUPS. `emit` takes any name, so an app that calls it directly still
works. The standard parameters are
project, app, and provider (the configured one), and for a `job:run-*` event
run_id, deployed (false for a local `pdt run`), and trigger (`schedule`, `manual`,
or `mr` for a test of a merge request, which adds mr_iid). `app:secrets-updated` adds action and count, and no env var name or value.

`run_job` runs an app's command between `job:run-started` and
`job:run-completed` or `job:run-failed`, and gives the
command PDT_RUN_ID so the app's `runs/` folder ends with the run_id of the
events. A SIGINT or SIGTERM to `run_job` goes on to the command, and the
run ends with `job:run-failed` and reason=interrupted once the command exits; on Windows a
Ctrl+Break does the same. A deployed web
app is a server, which its platform stops with SIGTERM when no request needs it, so that stop
ends the run with `job:run-completed`, reason=stopped, and exit code 0, when the server exits
with 0 or by that SIGTERM; any other exit code is `job:run-failed`. A web app whose
sign-in holds a credential with an end date gets that date in PDT_SIGNIN_ENDS. From
SIGNIN_WARN_DAYS before it, `run_job` emits `job:run-failed` with the date as reason at
each start of the app and then once a day, while the app serves on. `pdt run` calls
it, and the Windows task and every cloud image (a copy at
/opt/pdt-lifecycle, deploy_common.LIFECYCLE_MODULES) run this file as a
script around the app's command, from the app folder, so the events land in
the run's log. `main` starts that log with `pdt: version X`, which `pdt --version` of the
app's own pdt prints (`app_pdt`): for an app with a run.py, the pdt in the environment uv
keeps for that run.py, which its pin chose; for a PowerShell app with no run.py, the pdt on
the PATH, which a cloud image installs at the deploying pdt's release. With no such pdt, or
before uv has made the run.py's environment, the line is `pdt: version not found`. A SIGKILL, a Windows task that Task Scheduler ends, or a
power loss stops pdt at once, so no event fires.

Every run of a job gets an empty output folder in PDT_OUTPUT_DIR. When the command
ends, `keep_output` copies the files it left there to runs/<time>-<run id>/ of the
app's store.

When the project sets `managed_services`, `run_job` also gives the run to
pdt.managed_services: its events, its output, and its output folder. No failure
there changes the exit code.
"""

from __future__ import annotations

import importlib.util
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Callable

if "pdt" not in sys.modules:
    _package = Path(__file__).resolve().parent
    _spec = importlib.util.spec_from_file_location("pdt", _package / "__init__.py",
                                                   submodule_search_locations=[str(_package)])
    sys.modules["pdt"] = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(sys.modules["pdt"])
from pdt import alert_message, config, console, email_alert, managed_services, slack, teams
from pdt.utils import storage

JOB_RUN_STARTED = "job:run-started"
JOB_RUN_COMPLETED = "job:run-completed"
JOB_RUN_FAILED = "job:run-failed"
JOB_PAUSED = "job:paused"
JOB_UNPAUSED = "job:unpaused"
APP_DEPLOY_STARTED = "app:deploy-started"
APP_DEPLOY_COMPLETED = "app:deploy-completed"
APP_DEPLOY_FAILED = "app:deploy-failed"
APP_DESTROY_STARTED = "app:destroy-started"
APP_DESTROY_COMPLETED = "app:destroy-completed"
APP_DESTROY_FAILED = "app:destroy-failed"
APP_SECRETS_UPDATED = "app:secrets-updated"
EVENTS = (APP_DEPLOY_STARTED, APP_DEPLOY_COMPLETED, APP_DEPLOY_FAILED, JOB_RUN_STARTED,
          JOB_RUN_COMPLETED, JOB_RUN_FAILED, JOB_PAUSED, JOB_UNPAUSED, APP_DESTROY_STARTED,
          APP_DESTROY_COMPLETED, APP_DESTROY_FAILED, APP_SECRETS_UPDATED)
RESERVED_GROUPS = ("app", "job")
CUSTOM_EVENT = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*:[a-z0-9]+(-[a-z0-9]+)*")
# Set to `manual` for one execution by the pdt command that starts a deployed run.
TRIGGER_ENV = "PDT_TRIGGER"
MR_TRIGGER = "mr"
MR_IID_ENV = "PDT_MR_IID"
SIGNIN_ENDS_ENV = "PDT_SIGNIN_ENDS"
SIGNIN_WARN_DAYS = 14
DAY_SECONDS = 24 * 3600
VERSION_SECONDS = 30


@dataclass(frozen=True)
class Event:
    name: str
    at: datetime
    params: dict[str, object]
    options: dict[str, dict] = field(default_factory=dict)


def print_event(event: Event, entry: dict, unhandled: bool) -> None:
    console.event(alert_message.event_sentence(event))


@dataclass(frozen=True)
class Transport:
    name: str
    keys: frozenset[str]
    deliver: Callable[[Event, dict, bool], None]
    one_of: tuple[str, ...] = ()
    secrets: Callable[[dict], list[str]] = lambda entry: []
    optional: Callable[[dict], list[str]] = lambda entry: []
    problem: Callable[[dict], str] = lambda entry: ""
    options: tuple[str, ...] = ()
    options_problem: Callable[[dict], str] = lambda options: ""
    flush_seconds: float = 0


ENTRY_KEYS = ("type", "events", "exclude-events")
ALL = "all"
UNHANDLED = "unhandled"
TRANSPORTS: dict[str, Transport] = {
    "console": Transport("console", frozenset(), print_event),
    "slack": Transport("slack", slack.KEYS, slack.deliver, slack.ONE_OF, slack.secrets),
    "teams": Transport("teams", teams.KEYS, teams.deliver, teams.ONE_OF, teams.secrets),
    "email": Transport("email", email_alert.KEYS, email_alert.deliver, (), email_alert.secrets,
                       email_alert.optional, email_alert.problem, email_alert.OPTIONS,
                       email_alert.options_problem, email_alert.TIMEOUT_SECONDS + 5),
}


def parse_alerts(alerts: object, where: str) -> list[dict]:
    if alerts is False:
        return []
    if not isinstance(alerts, list):
        raise config.ConfigError(
            f"{where}: alerts must be a list of entries, each with a type, or false")
    parsed = [parse_entry(alert, where) for alert in alerts]
    if not any(UNHANDLED in alert["events"] + alert["exclude-events"] for alert in parsed):
        parsed.append({"type": "console", "events": [UNHANDLED], "exclude-events": []})
    return parsed


def parse_entry(alert: object, where: str) -> dict:
    known = ", ".join(TRANSPORTS)
    if not isinstance(alert, dict) or "type" not in alert:
        raise config.ConfigError(f"{where}: every alerts entry needs a type, one of: {known}")
    if alert["type"] not in TRANSPORTS:
        raise config.ConfigError(
            f"{where}: alerts type {alert['type']!r} is not known; use one of: {known}")
    allowed = [*ENTRY_KEYS, *sorted(TRANSPORTS[alert["type"]].keys)]
    for key in alert:
        if key not in allowed:
            raise config.ConfigError(
                f"{where}: alerts: unknown key {key!r}; a {alert['type']} entry takes: "
                + ", ".join(allowed))
    one_of = TRANSPORTS[alert["type"]].one_of
    present = [key for key in one_of if key in alert]
    if one_of and not present:
        raise config.ConfigError(
            f"{where}: the {alert['type']} alerts entry needs {' or '.join(one_of)}; "
            "run pdt alerts setup to add one")
    if len(present) > 1:
        raise config.ConfigError(
            f"{where}: the {alert['type']} alerts entry sets both {' and '.join(present)}; "
            "keep only one")
    problem = TRANSPORTS[alert["type"]].problem(alert)
    if problem != "":
        raise config.ConfigError(f"{where}: the {alert['type']} alerts entry {problem}")
    if "events" not in alert and "exclude-events" not in alert:
        raise config.ConfigError(
            f"{where}: the {alert['type']} alerts entry needs events, for example "
            "events: [all]")
    return {**alert, "events": event_patterns(alert, "events", where),
            "exclude-events": event_patterns(alert, "exclude-events", where)}


def event_patterns(alert: dict, key: str, where: str) -> list[str]:
    names = alert.get(key, [])
    if not (isinstance(names, list) and all(isinstance(n, str) for n in names)):
        raise config.ConfigError(
            f"{where}: alerts {key} must be a list of event names, for example [all]")
    return names


def matches(pattern: str, name: str) -> bool:
    return pattern == ALL or fnmatchcase(name, pattern)


def excludes(alert: dict, name: str) -> bool:
    return any(matches(p, name) for p in alert["exclude-events"])


def receives(alert: dict, name: str) -> bool:
    """True when a name in `events` other than `unhandled` matches, and no exclude does."""
    return (any(matches(p, name) for p in alert["events"] if p != UNHANDLED)
            and not excludes(alert, name))


def alerts_for(app: object) -> list[dict]:
    """The app's alerts, or the project's when no app config loads."""
    if app is not None:
        try:
            return config.merged_app(str(app))["alerts"]
        except config.ConfigError:
            pass
    try:
        root_cfg = config.load_yaml(config.find_project() / config.PROJECT_FILE)
        return parse_alerts(root_cfg.get("alerts", []), config.PROJECT_FILE)
    except config.ConfigError:
        return parse_alerts([], config.PROJECT_FILE)


FLUSH_SECONDS = 10.0
# One queue and thread per entry, so each entry gets its events in order. Each item is
# [event, entry, unhandled, state]; state goes from "open" to "done" or "fallen back".
_queues: dict[str, queue.Queue] = {}
_open: list[list] = []
_lock = threading.Condition()


def _deliver_each(items: queue.Queue) -> None:
    while True:
        item = items.get()
        event, entry, unhandled, _state = item
        with _lock:
            if item[3] != "open":
                continue
        try:
            TRANSPORTS[entry["type"]].deliver(event, entry, unhandled)
            failed = False
        except Exception as e:
            console.event_failed(f"The {console.value(entry['type'])} alert could not send "
                                 f"{console.value(event.name)}: {console.escape(str(e))}")
            failed = True
        with _lock:
            if failed and item[3] == "open":
                _fall_back(item)
            item[3] = "done" if item[3] == "open" else item[3]
            _lock.notify_all()


def _fall_back(item: list) -> None:
    event, entry, _unhandled, _state = item
    item[3] = "fallen back"
    console.event(alert_message.event_sentence(event), f"not delivered to {entry['type']}:")


def flush() -> None:
    """Wait at most FLUSH_SECONDS, or the longer `flush_seconds` of a type with an open
    delivery, for every open delivery. Then print each one still open on the console, after
    each line that a delivery thread printed. A Ctrl+C ends the wait early."""
    with _lock:
        seconds = max([FLUSH_SECONDS, *(TRANSPORTS[item[1]["type"]].flush_seconds
                                        for item in _open if item[3] == "open")])
        try:
            _lock.wait_for(lambda: all(item[3] != "open" for item in _open), seconds)
        except KeyboardInterrupt:
            pass
        for item in _open:
            if item[3] == "open":
                _fall_back(item)
        _open.clear()
    console.drain()


def receivers(alerts: list[dict], name: str) -> list[tuple[dict, bool]]:
    """Each entry of `alerts` that gets the event `name`, in order, with True when it gets
    it through `unhandled`."""
    unhandled = not any(receives(alert, name) for alert in alerts)
    found = []
    for alert in alerts:
        if receives(alert, name):
            found.append((alert, False))
        elif (unhandled and UNHANDLED in alert["events"]
              and UNHANDLED not in alert["exclude-events"] and not excludes(alert, name)):
            found.append((alert, True))
    return found


def emit(name: str, **params: object) -> Event:
    if name in (ALL, UNHANDLED):
        raise ValueError(f"{name!r} is a reserved word in alerts, not an event name")
    return dispatch(Event(name, datetime.now(timezone.utc), params))


def dispatch(event: Event) -> Event:
    name, params = event.name, event.params
    for alert, through_unhandled in receivers(alerts_for(params.get("app")), name):
        if alert["type"] == "console":
            TRANSPORTS["console"].deliver(event, alert, through_unhandled)
            continue
        item = [event, alert, through_unhandled, "open"]
        with _lock:
            _open.append(item)
            key = repr(sorted(alert.items()))
            if key not in _queues:
                _queues[key] = queue.Queue()
                threading.Thread(target=_deliver_each, args=(_queues[key],), daemon=True).start()
            _queues[key].put(item)
    return event


def custom_event_problem(name: str) -> str:
    """Why an app cannot send an event of this name, or "" when it can."""
    if not CUSTOM_EVENT.fullmatch(name):
        return (f"{name!r} is not an event name; use <group>:<name> in lowercase letters, digits, "
                "and hyphens, for example reports:over-limit")
    if name.partition(":")[0] in RESERVED_GROUPS:
        return (f"{name!r} is in a group that pdt keeps for its own events "
                f"({', '.join(group + ':' for group in RESERVED_GROUPS)}); use another group, "
                "for example reports:over-limit")
    return ""


def options_problem(options: object) -> str:
    """What is wrong with the options of an app's own alert, or ""."""
    if not isinstance(options, dict):
        return 'options must hold one section for each alerts type, such as {"email": {...}}'
    for kind, section in options.items():
        names = TRANSPORTS[kind].options if kind in TRANSPORTS else ()
        if not names:
            known = ", ".join(name for name, transport in TRANSPORTS.items() if transport.options)
            return f"no alerts type named {kind!r} takes options; use one of: {known}"
        if not isinstance(section, dict):
            return f"the {kind} options must be names and values: {', '.join(names)}"
        for name in section:
            if name not in names:
                return f"{kind}.{name} is not an option; use one of: " + ", ".join(
                    f"{kind}.{known}" for known in names)
        problem = TRANSPORTS[kind].options_problem(section)
        if problem:
            return problem
    return ""


def app_params(app: str, provider: str) -> dict[str, object]:
    return {"project": config.project_name(), "app": app, "provider": provider}


def monitored(what: str, call: Callable[[], object], default: object = None):
    try:
        return call()
    except Exception as e:
        console.warn(f"AutoIDM did not get {what}: {console.escape(f'{type(e).__name__}: {e}')}")
        return default


def signin_problem(app: str) -> str:
    """Why the sign-in of this web app stops soon, or "" when it does not."""
    ends = os.environ.get(SIGNIN_ENDS_ENV) or ""
    try:
        days = (date.fromisoformat(ends) - datetime.now(timezone.utc).date()).days
    except ValueError:
        return ""
    if days > SIGNIN_WARN_DAYS:
        return ""
    return (f"the client secret of the sign-in {'ended' if days < 0 else 'ends'} on {ends}; "
            f"run pdt deploy {app}")


def output_folder(app_dir: Path) -> Path | None:
    """The run's PDT_OUTPUT_DIR: .pdt/runs/<run id>/output in the app folder, or a temporary
    folder when pdt cannot write there."""
    fallback = Path(tempfile.gettempdir()) / f"pdt-{storage.RUN_ID}" / "output"
    try:
        folder = managed_services.output_folder(app_dir, storage.RUN_ID, fallback)
        folder.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        console.warn(f"pdt cannot make the output folder of this run: "
                     f"{console.escape(f'{type(e).__name__}: {e}')}")
        return None
    return folder


def keep_output(app: str, output: Path) -> None:
    """Copy the files the command left in `output` to runs/<time>-<run id>/ of the app's store,
    unless this run's folder is there already, because the command sent it itself
    (storage.sync, run_powershell.py)."""
    try:
        files = [path for path in output.rglob("*") if path.is_file()]
        if not files or not config.merged_app(app)["storage"]:
            return
        url = os.environ.get("PDT_STORAGE_URL", "").strip()
        if url == "":
            url = (config.find_project() / ".pdt" / "storage" / app).as_uri() + "/"
        store = storage.Store(url)
        if store.has_run_folder():
            return
        folder = store.run_folder()
        store.push(output, folder)
    except Exception as e:
        console.warn(f"pdt did not keep the output files of this run: "
                     f"{console.escape(f'{type(e).__name__}: {e}')}")
        return
    console.note(f"kept {len(files)} output file(s) in {console.value(f'{store.url}{folder}')}")


def run_job(app: str, provider: str, command: list[str], cwd: Path,
            env: dict[str, str] | None = None, deployed: bool = False,
            server: bool = False, popen: Callable | None = None) -> int:
    """Run `command` as one run of the job. `deployed` is True for the deployed job (a cloud
    image, the Windows task), whose trigger is `manual` when PDT_TRIGGER says so, else
    `schedule`; a local `pdt run` is `manual`. A test of a merge request is `mr`. `server` is True for a deployed web
    app. `popen` starts the command in place of subprocess.Popen, and passes what the command
    prints to its `keep` option."""
    asked = os.environ.get(TRIGGER_ENV)
    if asked == MR_TRIGGER:
        trigger = MR_TRIGGER
    elif not deployed or asked == "manual":
        trigger = "manual"
    else:
        trigger = "schedule"
    params = {**app_params(app, provider), "run_id": storage.RUN_ID, "deployed": deployed,
              "trigger": trigger}
    if trigger == MR_TRIGGER:
        params["mr_iid"] = os.environ.get(MR_IID_ENV, "")
    # A deployed web app has no cloud registration, and its run ends only when it stops.
    sender = None if server else monitored("this run", lambda: managed_services.sender(app))
    event = emit(JOB_RUN_STARTED, **params)
    if sender is not None:
        monitored(f"the {console.value(event.name)} event",
                  lambda: sender.run_started(event.at, event.name, params))
    scratch = log = None
    if sender is not None and sender.wants("send_logs"):
        try:
            scratch = Path(tempfile.mkdtemp(prefix=f"pdt-{storage.RUN_ID}-"))
            log = OutputLog(scratch / f"{storage.RUN_ID}.log")
        except OSError as e:
            console.warn(f"pdt cannot keep the output of this run for AutoIDM: "
                         f"{console.escape(str(e))}")
    output = None if server else output_folder(cwd)
    began = time.monotonic()
    stopped: list[int] = []
    child: subprocess.Popen | None = None

    def stop(signum: int, _frame: object) -> None:
        stopped.append(signum)
        # A Ctrl+C or Ctrl+Break in a Windows console reaches the command too, and Windows has
        # no SIGTERM.
        if child is not None and os.name != "nt":
            child.send_signal(signum)

    # SIGBREAK is the stop of a Windows task's run (run_windows_task.STOP_REQUEST).
    stops = (signal.SIGINT, signal.SIGTERM, *([signal.SIGBREAK] if os.name == "nt" else []))
    # Before Popen, so the command does not inherit a SIGINT that a cloud image's sh ignores.
    previous = {signum: signal.signal(signum, stop) for signum in stops}
    try:
        child_env = {**(env or os.environ), "PDT_RUN_ID": storage.RUN_ID}
        child_env.pop("PDT_OUTPUT_DIR", None)
        if output is not None:
            child_env["PDT_OUTPUT_DIR"] = str(output)
        copier = None
        if log is None:
            child = (popen or subprocess.Popen)(command, cwd=cwd, env=child_env)
        elif popen not in (None, subprocess.Popen):
            child = popen(command, cwd=cwd, env=child_env, keep=log.write)
        else:
            # Python holds output to a pipe until a buffer fills, so a print() line would
            # land after a later stderr line.
            child = subprocess.Popen(command, cwd=cwd, env={"PYTHONUNBUFFERED": "1", **child_env},
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            copier = threading.Thread(target=copy_output, args=(child.stdout, log), daemon=True)
            copier.start()
        while True:
            problem = signin_problem(app) if server else ""
            if problem:
                emit(JOB_RUN_FAILED, **params, reason=problem)
            try:
                code = child.wait(DAY_SECONDS) if server else child.wait()
                break
            except subprocess.TimeoutExpired:
                continue
        if copier is not None:
            copier.join(DRAIN_SECONDS)
        if code < 0:
            code = 128 - code
        if output is not None:
            keep_output(app, output)
        state = f"runs/*-{storage.RUN_ID}/"
        if (stopped and server and stopped[0] == signal.SIGTERM
                and code in (0, 128 + signal.SIGTERM)):
            code = 0
            name = JOB_RUN_COMPLETED
            details = {"exit_code": code, "reason": "stopped"}
        elif stopped:
            name = JOB_RUN_FAILED
            details = {"exit_code": code, "reason": "interrupted",
                       "signal": signal.Signals(stopped[0]).name}
        else:
            name = JOB_RUN_COMPLETED if code == 0 else JOB_RUN_FAILED
            details = {"exit_code": code}
        duration = time.monotonic() - began
        emit(name, **params, **details, state=state)
        flush()
        if sender is not None:
            monitored("the end of this run", lambda: sender.run_ended(
                name, {**params, **details, "state": state}, duration, log and log.path, output))
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        if log is not None:
            log.close()
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
    return code


# A process the command started in the background can hold the pipe open.
DRAIN_SECONDS = 2


class OutputLog:
    """What a run printed, up to one byte over MAX_UPLOAD_BYTES, so the upload skips a longer
    log. A failed write is a warning, and the run goes on."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.file = path.open("wb", buffering=0)
        self.size = 0
        self.writing = threading.Lock()

    def write(self, chunk: bytes) -> None:
        with self.writing:
            piece = chunk[:managed_services.MAX_UPLOAD_BYTES + 1 - self.size]
            if self.file.closed or not piece:
                return
            try:
                self.file.write(piece)
                self.size += len(piece)
            except OSError as e:
                self.file.close()
                console.warn(f"pdt stopped keeping the output of this run for AutoIDM: "
                             f"{console.escape(str(e))}")

    def close(self) -> None:
        with self.writing:
            self.file.close()


def copy_output(pipe, log: OutputLog) -> None:
    """Print the command's output and keep it in `log`. A failed write to stdout stops only the
    printing, so the command never waits on a pipe that no one reads."""
    printing = True
    while chunk := pipe.read1():
        log.write(chunk)
        if not printing:
            continue
        try:
            sys.stdout.flush()
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
        except (OSError, ValueError, AttributeError) as e:
            console.say(f"pdt stopped printing the output of this run: "
                        f"{console.escape(str(e))}", stderr=True)
            printing = False


def app_pdt() -> str:
    """The `pdt` command of the app in the current folder, or "" when there is none yet."""
    if not Path("run.py").is_file():
        return shutil.which("pdt") or ""
    uv = os.environ.get("UV") or "uv"
    found = subprocess.run([uv, "python", "find", "--script", "run.py"], capture_output=True,
                           text=True, timeout=VERSION_SECONDS)
    python = Path(found.stdout.strip())
    # A Python that is not a virtual environment is uv's base Python: the run.py's own
    # environment does not exist yet, and another pdt next to it is not the app's.
    if found.returncode != 0 or not (python.parent.parent / "pyvenv.cfg").is_file():
        return ""
    return shutil.which("pdt", path=str(python.parent)) or ""


def app_version() -> str:
    """What `pdt --version` of the app's own pdt prints, or "" when it cannot tell."""
    try:
        pdt = app_pdt()
        if not pdt:
            return ""
        done = subprocess.run([pdt, "--version"], capture_output=True, text=True,
                              timeout=VERSION_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def main(argv: list[str]) -> int:
    if argv[:1] != ["--"] or len(argv) < 2:
        sys.stderr.write("usage: lifecycle.py -- <command...>\n")
        return 2
    app = Path.cwd().name
    try:
        merged = config.merged_app(app)
        provider, server = merged["platform"].get("provider", ""), merged["app_profile"] == "web"
    except config.ConfigError:
        provider, server = "", False
    found = app_version()
    console.say(f"pdt: version {console.value(found) if found else 'not found'}")
    return run_job(app, provider, argv[1:], Path.cwd(), deployed=True, server=server)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
