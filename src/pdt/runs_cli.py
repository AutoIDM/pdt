"""CLI helpers behind `pdt runs`, `pdt logs`, and `pdt health`.

Each place that holds runs gives a RunHistory. `stream` reads a running run; `read_lines` is
for ended runs and for the fallback. A run's number is its place in the full list, so a
window never renumbers. With --include-local, the full list holds the runs of
`pdt run` on this computer too (pdt.local_runs).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import shlex
import subprocess
import sys
import time
import webbrowser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Iterator

from pdt import console

DEFAULT_RUNS = 10
TAIL_LINES = 20
FOLLOW_SECONDS = 10
NEW_RUN_TRIES = 6
# A quiet live tail ends after this many seconds, so follow re-reads the run's status.
STREAM_QUIET = 60
# https://learn.microsoft.com/en-us/azure/azure-monitor/logs/data-ingestion-time
LOG_DELAY = timedelta(minutes=5)
# How long pdt keeps a log, on AWS and on this computer. Google Cloud and Azure keep one as long.
LOG_RETENTION_DAYS = 30
SINCE_UNITS = {"h": "hours", "d": "days", "w": "weeks"}
SINCE_FORMS = ("a count with a unit (12h, 3d, 2w), a date (2026-09-20), "
               "or a date and time (2026-09-20T14:00)")
EXIT_MARKER = "pdt: exit "
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
TEXT_LINE = re.compile(r"^\d\d:\d\d:\d\d (DEBUG|INFO|WARNING|ERROR)\s+(.*)$")
MELTANO_LINE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z) "
                          r"\[(debug|info|warning|error|critical)\s*\] (.*)$")
MELTANO_LEVELS = {"debug": "DEBUG", "info": "INFO", "warning": "WARNING",
                  "error": "ERROR", "critical": "ERROR"}


@dataclasses.dataclass
class Run:
    id: str
    started: datetime
    ended: datetime | None
    status: str
    exit_code: int | None = None
    number: int = 0
    url: str = ""
    # None in a list that holds deployed runs only.
    local: bool | None = None


@dataclasses.dataclass
class Line:
    time: datetime | None
    level: str
    message: str


@dataclasses.dataclass
class LogPlace:
    label: str
    shared: str
    column: str
    items: Callable[[list[Run]], list[str]]
    page: Callable[[], str]
    link: Callable[[str], str]
    folder: Path | None = None
    note: str = ""


@dataclasses.dataclass
class RunHistory:
    """One place that holds runs of an app: a cloud, Task Scheduler, or this computer. Each
    place builds one, and it is all that `pdt runs`, `pdt logs`, and `pdt health` know of the
    place. A new place needs no change here.

    `deployed` says whether the app's job exists, or reads it. A web app leaves it out: its one
    row is its deployed service, so no row means not deployed. `stream` gives a running run's
    lines as they arrive, and `read_many` reads several runs at once; a place that cannot do
    one leaves it out."""
    list_runs: Callable[[], list[Run]]
    read_lines: Callable[[Run, datetime | None], list[Line]]
    deployed: bool | Callable[[], bool] | None = None
    page: Callable[[], str] | None = None
    note: str = ""
    # The name of what `read_lines` reads, how long it can take to show a run's last line, and
    # how old a line is before every earlier line shows.
    store: str = "the log"
    delay: timedelta = timedelta(0)
    hold: timedelta = timedelta(0)
    read_many: Callable[[list[Run]], dict[str, list[Line]]] | None = None
    stream: Callable[[Run, bool], Iterable[Line]] | None = None
    place: LogPlace | None = None


class StreamError(Exception):
    pass


def parse_line(raw: str, time: datetime | None) -> Line:
    raw = raw.rstrip()
    if raw.startswith("{"):
        try:
            record = json.loads(raw)
        except ValueError:
            record = None
        if isinstance(record, dict) and "message" in record:
            return json_line(record, time)
    match = TEXT_LINE.match(raw)
    if match:
        return Line(time, match.group(1), match.group(2))
    match = MELTANO_LINE.match(raw)
    if match:
        stamp = datetime.fromisoformat(match.group(1))
        return Line(stamp, MELTANO_LEVELS[match.group(2)], match.group(3))
    return Line(time, "", raw)


def in_time_order(lines: list[Line]) -> list[Line]:
    keyed = []
    last = None
    for index, line in enumerate(lines):
        if line.time is not None:
            last = line.time
        keyed.append((last or datetime.min.replace(tzinfo=UTC), index, line))
    keyed.sort(key=lambda item: item[:2])
    return [line for _, _, line in keyed]


def json_line(record: dict, time: datetime | None) -> Line:
    level = str(record.get("severity", "")).upper()
    extra = " ".join(f"{key}={value}" for key, value in record.items()
                     if key not in ("severity", "message"))
    message = str(record["message"]) + (f"  {extra}" if extra else "")
    return Line(time, level if level in LEVELS else "", message)


def exit_code(lines: list[Line]) -> int | None:
    for line in reversed(lines):
        if line.message.startswith(EXIT_MARKER):
            try:
                return int(line.message.removeprefix(EXIT_MARKER))
            except ValueError:
                return None
    return None


def marker_status(lines: list[Line], running: Callable[[], bool]) -> str:
    code = exit_code(lines)
    if code is not None:
        return "succeeded" if code == 0 else "failed"
    return "running" if running() else "failed"


def run_json(run: Run) -> dict:
    return {"id": run.id, "started": run.started.isoformat(),
            "ended": run.ended.isoformat() if run.ended else None, "status": run.status,
            "exit_code": run.exit_code, "number": run.number, **({"url": run.url} if run.url else {}),
            **({} if run.local is None else {"local": run.local})}


def last_json(output: str):
    lines = output.strip().splitlines()
    try:
        return json.loads(lines[-1]) if lines else None
    except ValueError:
        return None


def parse_runs(output: str) -> list[Run] | None:
    records = last_json(output)
    return runs_from(records) if isinstance(records, list) else None


def parse_health(output: str) -> tuple[bool, list[Run]] | None:
    """Whether the app is deployed, and its runs, from `runs --health` of a provider script."""
    answer = last_json(output)
    return (answer["deployed"], runs_from(answer["runs"])) if isinstance(answer, dict) else None


def runs_from(records: list[dict]) -> list[Run]:
    return [Run(record["id"], datetime.fromisoformat(record["started"]),
                datetime.fromisoformat(record["ended"]) if record["ended"] else None,
                record["status"], record["exit_code"], record["number"], record.get("url") or "")
            for record in records]


def local_text(moment: datetime, form: str = "%Y-%m-%d %H:%M:%S") -> str:
    return f"{moment.astimezone():{form}}"


def started_text(run: Run) -> str:
    return local_text(run.started)


def duration_text(run: Run) -> str:
    if run.ended is None:
        return "-"
    seconds = max(0, round((run.ended - run.started).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"


def parse_amount(value: str) -> timedelta | None:
    match = re.fullmatch(r"(\d+)([hdw])", value)
    if match is None:
        return None
    return timedelta(**{SINCE_UNITS[match.group(2)]: int(match.group(1))})


def parse_since(value: str, now: datetime) -> datetime:
    amount = parse_amount(value)
    if amount is not None:
        return now - amount
    for form in ("%Y-%m-%d", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(value, form).astimezone()
        except ValueError:
            pass
    raise ValueError(f"--since {value} is not a time pdt reads; use {SINCE_FORMS}")


def window(found: list[Run], since: datetime | None, span: timedelta | None,
           count: int | None) -> list[Run]:
    if since is not None:
        found = [run for run in found if run.started >= since
                 and (span is None or run.started < since + span)]
    return found if count is None else found[:count]


def add_window_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--since")
    parser.add_argument("--span")
    parser.add_argument("--count", type=int)


def window_options(args: argparse.Namespace) -> list[str]:
    return [part for option, value in (("--since", args.since), ("--span", args.span),
                                       ("--count", args.count)) if value is not None
            for part in (option, str(value))]


def command_text(parts: list[str]) -> str:
    """`parts` as one command line that the user's shell splits back into `parts`."""
    return subprocess.list2cmdline(parts) if sys.platform == "win32" else shlex.join(parts)


def parse_window(args: argparse.Namespace,
                 now: datetime) -> tuple[datetime | None, timedelta | None, int | None]:
    if args.span is not None and args.since is None:
        raise ValueError("--span needs --since")
    if args.count is not None and args.count < 1:
        raise ValueError("--count must be 1 or more")
    since = None if args.since is None else parse_since(args.since, now)
    span = None if args.span is None else parse_amount(args.span)
    if args.span is not None and span is None:
        raise ValueError(f"--span {args.span} is not a length of time pdt reads; "
                         "use a count with a unit (12h, 3d, 2w)")
    if args.count is None and since is None:
        return since, span, DEFAULT_RUNS
    return since, span, args.count


def watching() -> bool:
    """Whether a person sees this command's output at a terminal, so following a running run's
    log helps them; a build server can give a command a terminal, so CI counts as no one."""
    return (os.environ.get("CI", "").strip() == "" and console.isatty(sys.stdin)
            and console.isatty(sys.stdout))


def say_not_run(app_name: str, args: argparse.Namespace, since: datetime | None,
                span: timedelta | None) -> None:
    if since is None:
        console.say(f"{console.value(app_name)} has not run yet.")
        console.command(f"pdt run {app_name} --deployed --follow", "start one run now and follow its log")
    elif span is None:
        console.say(f"{console.value(app_name)} has not run since {console.value(args.since)}.")
    else:
        console.say(f"{console.value(app_name)} has not run between {local_text(since)} "
                    f"and {local_text(since + span)}.")


def open_runs_text(local: bool) -> str:
    return "open Task Scheduler" if local else "open the runs page"


def open_place(target: str, note: str = "") -> int:
    if Path(target).is_absolute() and not Path(target).exists():
        console.error(f"{console.value(target)} does not exist yet; run the app first")
        return 1
    try:
        if target.startswith("https://"):
            if not webbrowser.open(target):
                console.field("open this page in a browser", target)
                if note:
                    console.say(note)
                return 0
        elif sys.platform == "win32":
            os.startfile(target)
        else:
            subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", target],
                           check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        console.error(f"pdt cannot open {console.value(target)}: {console.escape(str(exc))}")
        return 1
    console.done(f"opened {console.value(target)}")
    if note:
        console.say(note)
    return 0


def numbered(found: list[Run]) -> list[Run]:
    return [dataclasses.replace(run, number=number) for number, run in enumerate(found, 1)]


def together(first: Callable, second: Callable) -> tuple:
    """Both answers, read at the same time. `second` runs on a worker thread. When it fails
    there, it runs again on this thread, the only one that may ask the user a question."""
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(second)
        answer = first()
    return answer, second() if future.exception() is not None else future.result()


def with_local(list_runs: Callable[[], list[Run]],
               list_local: Callable[[], list[Run]]) -> Callable[[], list[Run]]:
    def both() -> list[Run]:
        deployed, local = together(list_runs, list_local)
        return sorted([*(dataclasses.replace(run, local=False) for run in deployed),
                       *(dataclasses.replace(run, local=True) for run in local)],
                      key=lambda run: run.started, reverse=True)
    return both


def runs(history: RunHistory, app_name: str, rest: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"pdt runs {app_name}")
    add_window_arguments(parser)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--health", action="store_true")
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--include-local", action="store_true")
    args = parser.parse_args(rest)
    if args.open and args.json:
        console.error("--open does not print JSON; leave out --json")
        return 1
    if args.open and history.page is None:
        console.error(f"{console.value(app_name)} has no {console.value('platform.provider')}, "
                      "so it has no runs page to open")
        return 1
    if args.open:
        return open_place(history.page(), history.note)
    try:
        since, span, count = parse_window(args, datetime.now(UTC))
    except ValueError as exc:
        console.error(console.escape(str(exc)))
        return 1
    list_runs = history.list_runs
    if args.include_local:
        from pdt import local_runs
        list_runs = with_local(list_runs, local_runs.history(app_name).list_runs)
    exists = history.deployed if args.health else None
    with console.waiting("reading: run list"):
        if callable(exists):
            found, exists = together(list_runs, exists)
        else:
            found = [] if exists is False else list_runs()
        found = [] if exists is False else window(numbered(found), since, span, count)
    if args.health:
        console.data(json.dumps({"deployed": bool(found) if exists is None else exists,
                                 "runs": [run_json(run) for run in found]}))
        return 0
    if args.json:
        console.data(json.dumps([run_json(run) for run in found]))
        return 0
    if not found:
        say_not_run(app_name, args, since, span)
        return 0
    rows = [[str(run.number), started_text(run), duration_text(run), run.status,
             "-" if run.exit_code is None else str(run.exit_code), run.id] for run in found]
    row_styles = [["bold", "", "", console.RUN_STATUS_COLOURS[run.status], "", "bold"]
                  for run in found]
    headers = ["#", "Started", "Duration", "Status", "Exit Code", "Id"]
    if args.include_local:
        headers.append("Where")
        for run, row in zip(found, rows):
            row.append(where_text(run))
    console.table(headers, rows, row_styles=row_styles)
    if history.page is not None:
        console.say()
        console.next_steps([(f"pdt runs {app_name} --open",
                             open_runs_text(not history.page().startswith("https://")))])
    return 0


def where_text(run: Run) -> str:
    return "local" if run.local else "deployed"


def logs(deployed: RunHistory, app_name: str, rest: list[str],
         new: Callable[[Run], bool] | None = None) -> int:
    """`new` picks the run a start just made; the list may show it a few seconds late."""
    parser = argparse.ArgumentParser(prog=f"pdt logs {app_name}")
    parser.add_argument("number", nargs="?", type=int)
    parser.add_argument("--id", action="append")
    parser.add_argument("--failed", action="store_true")
    parser.add_argument("--errors", action="store_true")
    parser.add_argument("--lines", type=int)
    parser.add_argument("--head", action="store_true")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--follow", action=argparse.BooleanOptionalAction)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--include-local", action="store_true")
    add_window_arguments(parser)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(rest)
    if args.open and args.json:
        console.error("--open does not print JSON; leave out --json")
        return 1
    if args.open and args.number is None and not args.id and not args.failed:
        return open_place(deployed.place.page(), deployed.place.note)
    if args.list and (args.follow or args.id or args.failed):
        console.error("--list lists the log files; drop --follow, --id, and --failed")
        return 1
    if args.full and (args.lines is not None or args.head):
        console.error("--full prints every line; drop --lines and --head")
        return 1
    if args.follow and (args.json or args.head):
        console.error("--follow prints lines as they arrive; drop --json and --head")
        return 1
    if args.follow and len(args.id or []) > 1:
        console.error("--follow prints one run's lines as they arrive; name one --id")
        return 1
    if args.lines is not None and args.lines < 1:
        console.error("--lines must be 1 or more")
        return 1
    try:
        since, span, count = parse_window(args, datetime.now(UTC))
    except ValueError as exc:
        console.error(console.escape(str(exc)))
        return 1
    local = None
    list_runs = deployed.list_runs
    if args.include_local:
        from pdt import local_runs
        local = local_runs.history(app_name)
        list_runs = with_local(list_runs, local.list_runs)

    def history(run: Run) -> RunHistory:
        return local if run.local else deployed

    if args.list:
        with console.waiting("reading: run list"):
            return list_logs(window(numbered(list_runs()), since, span, count), history, app_name,
                             args, since, span)
    chosen = []
    with console.waiting("reading: run list") as wait:
        found = numbered(list_runs())
        for attempt in range(NEW_RUN_TRIES if new is not None else 0):
            if attempt > 0:
                wait.now("waiting: new run in the run list")
                time.sleep(FOLLOW_SECONDS)
                found = numbered(list_runs())
            chosen = [run for run in found if new(run)][:1]
            if chosen:
                break
    shown = window(found, since, span, count)
    if new is not None:
        if not chosen:
            console.note("the run list does not show the new run yet.")
            console.command(f"pdt logs {app_name} --follow", "print its lines as they arrive")
            return 0
    elif args.id:
        chosen = []
        for wanted in args.id:
            run = next((run for run in found if run.id == wanted), None)
            if run is None:
                console.error(f"pdt runs {console.value(app_name)} knows no run with id "
                              f"{console.value(wanted)}")
                return 1
            chosen.append(run)
    elif not shown and (not found or args.failed or args.number is None):
        say_not_run(app_name, args, since, span)
        if args.json:
            console.data("[]")
        return 0
    elif args.failed:
        failed = [run for run in shown if run.status == "failed"]
        if not failed:
            console.say(f"{console.value(app_name)} has no failed run in its last "
                        f"{len(shown)} runs.")
            if args.json:
                console.data("[]")
            return 0
        chosen = [failed[0]]
    else:
        if args.number is not None and not 1 <= args.number <= len(found):
            console.error(f"pdt runs {console.value(app_name)} knows {len(found)} runs; "
                          f"pick a number from 1 to {len(found)}")
            return 1
        chosen = [shown[0] if args.number is None else found[args.number - 1]]
    if args.open:
        return max(open_place(place.link(item), place.note)
                   for place, item in log_places(chosen, history))
    for run in chosen:
        place = history(run).place
        if place is not None and place.folder is not None:
            console.status(f"reading {console.value(place.folder / place.items([run])[0])}")
    lines_by_id = {}
    live = set()
    with console.waiting("reading: log"):
        for run in chosen:
            source = history(run)
            if source.stream is not None and run.status == "running":
                try:
                    lines_by_id[run.id] = list(source.stream(run, False))
                    live.add(run.id)
                except StreamError as exc:
                    console.warn(f"pdt cannot read the run's live log, so it reads {source.store}: "
                                 f"{console.escape(str(exc))}")
        stored = [run for run in chosen if run.id not in live]
        many = [run for run in stored if history(run).read_many is not None]
        if many:
            lines_by_id.update(deployed.read_many(many))
        lines_by_id.update({run.id: history(run).read_lines(run, None) for run in stored
                            if history(run).read_many is None})
    now = datetime.now(UTC)
    output = {}
    results = []
    # A person who reads a running run's log at a terminal sees it to the end, as a deploy's
    # run does; --no-follow, --json, --head, or several --id print what is there now.
    watch = (args.follow is None and len(chosen) == 1 and not args.json and not args.head
             and watching())
    for run in chosen:
        source = history(run)
        raw = lines_by_id.get(run.id, [])
        follows = args.follow or (watch and run.status == "running")
        if follows and run.id not in live:
            raw = [line for line in raw if line.time is None or line.time <= now - source.hold]
        run = ended_by(run, last_exit_line(raw))
        results.append(run)
        lines = log_lines(raw, args.errors)
        total = len(lines)
        if not args.full:
            keep = args.lines or TAIL_LINES
            lines = lines[:keep] if args.head else lines[-keep:]
        if args.json:
            output[run.id] = [{"time": line.time.isoformat() if line.time else None,
                               "level": line.level, "message": line.message}
                              for line in lines]
            continue
        finished = exit_code(raw) is not None
        settled = settles(run, finished, source.delay)
        following = follows and (run.status == "running"
                                 or (settled is not None and now < settled))
        console.heading(console.escape(run_heading(run, app_name, outcome=not following)))
        if following and run.status == "running":
            console.status(f"watching for log output for {console.value(app_name)}; "
                           "press Ctrl+C to stop, the run keeps going")
        elif following:
            console.status(f"the run ended at {local_text(run.ended, '%H:%M:%S')}, and {source.store} "
                           f"can take up to {minutes_text(source.delay)} to show its last lines, so pdt "
                           f"waits until {local_text(settled, '%H:%M:%S')} at the latest; "
                           "press Ctrl+C to stop")
        if len(lines) < total:
            side = "first" if args.head else "last"
            console.status(f"the {side} {len(lines)} of {total} lines; add --full for all of them")
        for line in lines:
            print_line(line)
        if following:
            return follow(source, run, args.errors, raw)
        say_lag(run, app_name, total, None if run.id in live else source.store, source.delay, finished,
                args.errors)
    if args.json:
        console.data(json.dumps(output if len(args.id or []) > 1 else output[chosen[0].id]))
    elif history(chosen[0]).place is not None and new is None:
        selector = ([part for wanted in args.id for part in ("--id", wanted)] if args.id
                    else ["--failed", *window_options(args)] if args.failed else [str(args.number)])
        console.say()
        if args.include_local:
            selector.append("--include-local")
        console.next_steps([(command_text(["pdt", "logs", app_name, *selector, "--open"]),
                             "open the log in the cloud console"
                             if history(chosen[0]).place.folder is None
                             else "open the log file")])
    return 1 if any(run.status == "failed" for run in results) else 0


def log_places(found: list[Run],
               history: Callable[[Run], RunHistory]) -> list[tuple[LogPlace, str]]:
    """Where each run's log is. A cloud names the logs of all its runs in one read."""
    items = {}
    for local in (False, True):
        some = [run for run in found if bool(run.local) == local]
        if some:
            items[local] = iter(history(some[0]).place.items(some))
    return [(history(run).place, next(items[bool(run.local)])) for run in found]


def list_logs(found: list[Run], history: Callable[[Run], RunHistory], app_name: str,
              args: argparse.Namespace, since: datetime | None, span: timedelta | None) -> int:
    records = []
    places = []
    for run, (place, item) in zip(found, log_places(found, history)):
        if place not in places:
            places.append(place)
        record = dict(run_json(run), location=item)
        if place.folder is not None:
            path = place.folder / item
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                size = 0
            record.update(file=str(path), size=size)
        records.append(record)
    if args.json:
        console.data(json.dumps(records))
        return 0
    if not found:
        say_not_run(app_name, args, since, span)
        return 0
    for place in places:
        console.field(place.label, place.shared)
    headers = ["#", " or ".join(dict.fromkeys(place.column for place in places)), "Started",
               "Exit Code"]
    sizes = any(place.folder is not None for place in places)
    if sizes:
        headers.append("Size")
    if args.include_local:
        headers.append("Where")
    rows = []
    for run, record in zip(found, records):
        code = "-" if run.exit_code is None else str(run.exit_code)
        row = [str(run.number), record["location"], started_text(run),
               "running" if run.exit_code is None and run.status == "running" else code]
        if sizes:
            row.append(console.size(record["size"]) if "size" in record else "-")
        if args.include_local:
            row.append(where_text(run))
        rows.append(row)
    console.table(headers, rows, ["bold", "bold"])
    return 0


def log_lines(lines: list[Line], errors: bool) -> list[Line]:
    lines = in_time_order(lines)
    if errors:
        lines = [line for line in lines if line.level not in ("DEBUG", "INFO")]
    return lines


def run_heading(run: Run, app_name: str, outcome: bool = True) -> str:
    heading = f"run {run.number} of {app_name}{' (local)' if run.local else ''}: started {started_text(run)}"
    if not outcome:
        return heading
    exit_part = "" if run.exit_code is None else f", exit {run.exit_code}"
    duration = "" if run.ended is None else f"{duration_text(run)}, "
    return f"{heading}, {duration}{run.status}{exit_part}"


def say_result(run: Run) -> None:
    after = "" if run.ended is None else f" after {duration_text(run)}"
    exit_part = "" if run.exit_code is None else f", exit {run.exit_code}"
    result_text = f"the run {run.status}{after}{exit_part}"
    if run.status == "succeeded":
        console.done(result_text)
    else:
        console.failed(result_text)


def print_line(line: Line) -> None:
    console.log_line(local_text(line.time, "%H:%M:%S") if line.time else "",
                     line.level, line.message)


def minutes_text(delay: timedelta) -> str:
    minutes = max(1, round(delay.total_seconds() / 60))
    return "1 minute" if minutes == 1 else f"{minutes} minutes"


def settles(run: Run, finished: bool, delay: timedelta) -> datetime | None:
    return None if run.ended is None or finished else run.ended + delay


def say_lag(run: Run, app_name: str, total: int, store: str | None, delay: timedelta,
            finished: bool, errors: bool = False) -> None:
    again = f"pdt logs {app_name} {run.number}{'' if run.local is None else ' --include-local'}"
    kind = "warning or error lines" if errors else "lines"
    if run.status == "running":
        if total == 0 and store is None:
            console.note(f"run {console.value(run.number)} is still running, "
                         f"and has written no {kind} yet.")
        elif total == 0:
            console.note(f"run {console.value(run.number)} is still running, and {store} "
                         f"has no {kind} from it yet.")
        else:
            console.note(f"run {console.value(run.number)} is still running, "
                         "so more lines will come.")
        console.command(f"{again} --follow", "print each line as it arrives")
        return
    settled = settles(run, finished, delay)
    if settled is not None and datetime.now(UTC) < settled:
        console.note(f"run {console.value(run.number)} ended at "
                     f"{local_text(run.ended, '%H:%M:%S')}, and "
                     f"{store} can take up to {minutes_text(delay)} to show a line, so "
                     f"{f'no {kind} are' if total == 0 else 'the last lines may not be'} "
                     "there yet.")
        console.command(f"{again} --follow",
                        f"wait for them, until {local_text(settled, '%H:%M:%S')}")
    elif total == 0 and store is None:
        console.note(f"run {console.value(run.number)} wrote no {kind}.")
    elif total == 0:
        console.note(f"{store} has no {kind} from run {console.value(run.number)}.")


def latest(history: RunHistory, run: Run) -> Run:
    current = next((item for item in history.list_runs() if item.id == run.id), None)
    if current is None:
        return run
    return dataclasses.replace(current, number=run.number, local=run.local)


def line_key(line: Line) -> tuple:
    return (line.time, line.level, line.message)


def last_exit_line(lines: list[Line]) -> Line | None:
    return next((line for line in reversed(lines) if line.message.startswith(EXIT_MARKER)), None)


def unseen(lines: list[Line], errors: bool, seen: Counter) -> list[Line]:
    now_seen = Counter()
    new = []
    for line in log_lines(lines, errors):
        key = line_key(line)
        now_seen[key] += 1
        if now_seen[key] > seen[key]:
            seen[key] = now_seen[key]
            new.append(line)
    return new


def store_and_tail(read: Callable[[datetime | None], list[Line]], tail: Iterable[Line],
                   hold: timedelta) -> Iterator[Line]:
    """The store's lines, then each new tail line, until the exit line. A second store read
    from `hold` before the tail opened gives the lines the store showed late."""
    opened = datetime.now(UTC)
    printed = Counter()
    lines = unseen(read(None), False, printed)
    yield from lines
    if last_exit_line(lines) is not None:
        return
    reread = False
    tailed = Counter()
    for line in tail:
        exit_line = line.message.startswith(EXIT_MARKER)
        if not reread and (exit_line or datetime.now(UTC) >= opened + hold):
            reread = True
            lines = unseen(read(opened - hold), False, printed)
            yield from lines
            if last_exit_line(lines) is not None:
                return
        key = line_key(line)
        tailed[key] += 1
        if tailed[key] > printed[key]:
            printed[key] = tailed[key]
            yield line
        if exit_line:
            return
    if not reread:
        yield from unseen(read(opened - hold), False, printed)


def follow(history: RunHistory, run: Run, errors: bool, shown: list[Line]) -> int:
    # Counts, not a set: a line the job wrote twice prints twice; a reconnected stream's replay prints once.
    seen = Counter(line_key(line) for line in shown)
    try:
        with console.waiting("waiting: run's next line") as wait:
            streamed = (follow_stream(history, run, errors, seen, last_exit_line(shown), wait)
                        if history.stream is not None and run.status == "running" else None)
            run = streamed or follow_store(history, run, errors, seen, wait)
    except KeyboardInterrupt:
        console.say()
        return 130
    say_result(run)
    return 1 if run.status == "failed" else 0


def follow_stream(history: RunHistory, run: Run, errors: bool, seen: Counter,
                  exit_line: Line | None, wait: console.Wait) -> Run | None:
    """Prints the run's live log until the run ends; the ended run, or None when the live
    log failed or showed no line of it. The live log is read once more after the run is
    seen to end, so a short run that starts and ends between two reads still shows."""
    try:
        while exit_line is None:
            ended = run.status != "running"
            wait.now("waiting: run's next line in its live log")
            opened = time.monotonic()
            now_seen = Counter()
            for line in history.stream(run, not ended):
                key = line_key(line)
                now_seen[key] += 1
                if now_seen[key] <= seen[key]:
                    continue
                seen[key] = now_seen[key]
                if line.message.startswith(EXIT_MARKER):
                    exit_line = line
                if not errors or line.level not in ("DEBUG", "INFO"):
                    print_line(line)
            if ended:
                break
            run = latest(history, run)
            if (run.status == "running" and exit_line is None
                    and time.monotonic() - opened < FOLLOW_SECONDS):
                time.sleep(FOLLOW_SECONDS)
    except StreamError as exc:
        console.warn(f"pdt cannot read the run's live log, so it reads {history.store}: "
                     f"{console.escape(str(exc))}")
        return None
    return ended_by(run, exit_line) if seen else None


def ended_by(run: Run, exit_line: Line | None) -> Run:
    """A provider shows a run's end some seconds after the job writes its exit line."""
    if exit_line is None:
        return run
    code = exit_code([exit_line])
    if run.status == "running":
        run = dataclasses.replace(run, status="succeeded" if code == 0 else "failed",
                                  ended=exit_line.time or datetime.now(UTC))
    if run.exit_code is None:
        run = dataclasses.replace(run, exit_code=code)
    return run


def follow_store(history: RunHistory, run: Run, errors: bool, seen: Counter,
                 wait: console.Wait) -> Run:
    """A line prints once it is `hold` old, so a line the store shows late still prints
    in time order. The extra read after the exit line catches a line later than `hold`."""
    store, delay, hold = history.store, history.delay, history.hold
    held = []
    since = None
    first = True
    while True:
        wait.now(f"reading: {store} every {FOLLOW_SECONDS}s for the run's next line"
                 if run.status == "running" else f"waiting: run's last lines in {store}")
        raw = history.read_lines(run, since)
        now = datetime.now(UTC)
        exit_line = last_exit_line(raw)
        done = (exit_line is not None and (
            exit_line.time is None or exit_line.time <= now - hold)) or (
            run.status != "running" and (run.ended is None or now >= run.ended + delay))
        times = [line.time for line in raw
                 if line.time is not None and (done or line.time <= now - hold)]
        if times:
            since = max(times) - hold
        held += unseen(raw, errors, seen)
        ready, waiting = [], []
        for line in held:
            if done or line.time is None or line.time <= now - hold:
                ready.append(line)
            else:
                waiting.append(line)
        held = waiting
        for line in in_time_order(ready):
            print_line(line)
        if done:
            if exit_line is not None and hold and not first:
                wait.now(f"waiting: {FOLLOW_SECONDS}s for lines {store} shows late")
                time.sleep(FOLLOW_SECONDS)
                for line in unseen(history.read_lines(run, since), errors, seen):
                    print_line(line)
            if exit_line is None:
                console.note(f"{store} does not show the run's exit line, so its log may "
                             "end early.")
            return ended_by(run, exit_line)
        first = False
        time.sleep(FOLLOW_SECONDS)
        run = latest(history, run)


def health_row(app_name: str, found: list[Run] | None, service: bool = False,
               deployed: bool = True) -> dict:
    """A web app's one row is its deployed service: `ok` while it serves, `stopped` while it is
    paused, `failed` when it cannot serve; Recent says the same in place of a count of
    finished runs, since a service never finishes. An app that is not deployed has no status."""
    if found is None:
        return {"app": app_name, "deployed": None, "status": "unknown", "last_run": None,
                "succeeded": 0, "runs": 0, "url": None}
    if not deployed or not found:
        return {"app": app_name, "deployed": deployed,
                "status": "not yet run" if deployed else None, "last_run": None,
                "succeeded": 0, "runs": 0, "url": None}
    found = found[:DEFAULT_RUNS]
    if service:
        status = {"running": "ok"}.get(found[0].status, found[0].status)
        return {"app": app_name, "deployed": True, "status": status,
                "last_run": found[0].started.isoformat(), "succeeded": 0, "runs": 0,
                "recent": found[0].status, "url": found[0].url or None}
    status = {"succeeded": "ok"}.get(found[0].status, found[0].status)
    # A run that is still going has no result yet, so "Recent" counts finished runs only.
    finished = [run for run in found if run.status != "running"]
    return {"app": app_name, "deployed": True, "status": status,
            "last_run": found[0].started.isoformat(),
            "succeeded": sum(run.status == "succeeded" for run in finished),
            "runs": len(finished), "url": None}


DEPLOYED_TEXT = {True: "yes", False: "no", None: "unknown"}


def health(answers: dict[str, tuple[bool, list[Run]] | None], as_json: bool,
           services: set[str] = frozenset()) -> int:
    rows = []
    for app_name, answer in answers.items():
        deployed, found = answer or (True, None)
        rows.append(health_row(app_name, found, app_name in services, deployed))
    if as_json:
        console.data(json.dumps(rows))
    else:
        with_url = any(row["url"] for row in rows)
        console.table(
            ["App", "Deployed", "Status", "Last run", "Recent", *(["URL"] if with_url else [])],
            [[row["app"], DEPLOYED_TEXT[row["deployed"]], row["status"] or "-",
              local_text(datetime.fromisoformat(row["last_run"]))
              if row["last_run"] else "",
              row.get("recent")
              or (f"{row['succeeded']} of {row['runs']} succeeded" if row["runs"] else ""),
              *([row["url"] or ""] if with_url else [])]
             for row in rows],
            row_styles=[["bold", "", console.RUN_STATUS_COLOURS.get(row["status"], "dim")]
                        for row in rows])
    return 1 if any(row["status"] in ("failed", "unknown") for row in rows) else 0
