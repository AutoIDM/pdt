"""The log files of runs on this computer: one file per run, for a run of a Windows task and
for a local `pdt run`.

A file is named `<UTC start>.log`, or `<UTC start>-<run id>.log` when the run has an id of its
own. Each line follows the UTC time it arrived (run_windows_task.timed), and the last line is
`pdt: exit N`.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from pdt import console, runs_cli
from pdt.run_windows_task import LINE_TIME

START_FORM = "%Y%m%dT%H%M%SZ"
FOLLOW_POLL_SECONDS = 0.25
EXIT_LINE_BYTES = 256


def parse_line(raw: bytes) -> runs_cli.Line:
    text = raw.decode("utf-8-sig", "replace")
    match = LINE_TIME.match(text)
    try:
        written = datetime.fromisoformat(match.group(1)) if match else None
    except ValueError:
        written = None
    if written is None:
        return runs_cli.parse_line(text, None)
    return runs_cli.parse_line(text[match.end():].removeprefix("\ufeff"), written)


def read_lines(path: Path, follow: bool = False) -> Iterator[runs_cli.Line]:
    try:
        file = path.open("rb")
    except FileNotFoundError:
        return
    with file:
        rest = b""
        heard = time.monotonic()
        while True:
            chunk = file.read()
            *complete, rest = (rest + chunk).split(b"\n")
            for raw in complete:
                line = parse_line(raw)
                yield line
                if line.message.startswith(runs_cli.EXIT_MARKER):
                    return
            if not follow:
                return
            if chunk:
                heard = time.monotonic()
            elif time.monotonic() - heard >= runs_cli.STREAM_QUIET:
                return
            time.sleep(FOLLOW_POLL_SECONDS)


def _tail(file: Path) -> tuple[list[runs_cli.Line], float] | None:
    """The log's last whole lines, enough to hold its exit line, and its write time."""
    try:
        handle = file.open("rb")
    except FileNotFoundError:
        return None
    with handle:
        facts = os.fstat(handle.fileno())
        start = max(0, facts.st_size - EXIT_LINE_BYTES)
        handle.seek(start)
        tail = handle.read()
    if start > 0:
        tail = tail.partition(b"\n")[2]
    return [parse_line(raw) for raw in tail.splitlines()], facts.st_mtime


def _started(file: Path) -> datetime | None:
    """When the run of the log started, or None for a file that no run wrote."""
    try:
        return datetime.strptime(file.stem.partition("-")[0], START_FORM).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def log_files(folder: Path) -> list[Path]:
    """The runs' log files, newest first."""
    try:
        files = [file for file in folder.iterdir()
                 if file.suffix == ".log" and _started(file) is not None and not file.is_dir()]
    except FileNotFoundError:
        return []
    except OSError as exc:
        console.warn_once(f"pdt cannot read the logs folder: {console.escape(str(exc))}")
        return []
    return sorted(files, key=lambda file: file.name, reverse=True)


def list_runs(folder: Path, is_running: Callable[[Path], bool]) -> list[runs_cli.Run]:
    """The runs of the folder, newest first. `is_running` answers for a file with no exit line."""
    found = []
    for file in log_files(folder):
        stamp, _, run_id = file.stem.partition("-")
        started = _started(file)
        try:
            read = _tail(file)
        except OSError as exc:
            console.warn_once(f"pdt leaves out a run whose log it cannot read: "
                              f"{console.escape(str(exc))}")
            continue
        if read is None:
            continue
        lines, mtime = read
        running = False
        if runs_cli.exit_code(lines) is None:
            running = is_running(file)
            if not running:
                # The run can write its exit line and end while is_running looks.
                lines, mtime = _tail(file) or read
        status = runs_cli.marker_status(lines, lambda: running)
        code = runs_cli.exit_code(lines)
        ended = datetime.fromtimestamp(mtime, tz=timezone.utc) if code is not None else None
        found.append(runs_cli.Run(run_id or stamp, started, ended, status, code))
    return found
