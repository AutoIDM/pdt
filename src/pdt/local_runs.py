"""The runs of `pdt run` on this computer: each run's log file, and the list of them.

`recorded` runs an app and writes what it prints to `folder(app)`, in the format of
pdt.run_files, while the terminal shows it too. It does not depend on the app's storage.
The run holds a lock on its file, so a file with no exit line and no lock is a run that
was killed. `clean_up` deletes the files older than runs_cli.LOG_RETENTION_DAYS.
"""

from __future__ import annotations

import contextlib
import hashlib
import locale
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from rich.text import Text

from pdt import config, console, run_files, runs_cli
from pdt.run_windows_task import DRAIN_SECONDS, timed
from pdt.utils import storage

# Windows stops every other process from reading a locked byte, so the lock is on a byte
# that no log reaches.
LOCK_BYTE = 2**31 - 2


def logs_home() -> Path:
    return config.state_home() / "pdt" / "logs"


def folder(app_name: str) -> Path:
    project = config.find_project().resolve()
    code = hashlib.sha256(str(project).encode()).hexdigest()[:8]
    return logs_home() / f"{project.name}-{code}" / app_name


def log_file(app_name: str, run: runs_cli.Run) -> Path:
    return folder(app_name) / f"{run.started:{run_files.START_FORM}}-{run.id}.log"


def _lock(fd: int, wait: bool) -> None:
    """Lock the open file, or raise OSError when `wait` is off and another process holds it."""
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, LOCK_BYTE, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
        os.lseek(fd, 0, os.SEEK_SET)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_SH | fcntl.LOCK_NB)


def is_running(file: Path) -> bool:
    try:
        handle = file.open("rb")
    except FileNotFoundError:
        return False
    with handle:
        try:
            _lock(handle.fileno(), wait=False)
        except OSError:
            return True
    return False


def list_runs(app_name: str) -> list[runs_cli.Run]:
    return run_files.list_runs(folder(app_name), is_running)


def history(app_name: str) -> runs_cli.RunHistory:
    home = folder(app_name)
    return runs_cli.RunHistory(
        lambda: list_runs(app_name),
        lambda run, since: list(run_files.read_lines(log_file(app_name, run))),
        store="the run's log file",
        stream=lambda run, follow: run_files.read_lines(log_file(app_name, run), follow),
        place=runs_cli.LogPlace("Local logs folder", str(home), "Log File",
                                lambda runs: [log_file(app_name, run).name for run in runs],
                                lambda: str(home), lambda item: str(home / item), home))


def clean_up() -> None:
    """Delete old logs of every project, on a thread that no command waits for."""
    threading.Thread(target=_delete_old, daemon=True).start()


def _delete_old() -> None:
    oldest = time.time() - runs_cli.LOG_RETENTION_DAYS * 24 * 3600
    for file in logs_home().glob("*/*/*.log"):
        with contextlib.suppress(OSError):
            if file.stat().st_mtime < oldest and not is_running(file):
                file.unlink()


def recorded(app_name: str, run: Callable[[Callable], int]) -> int:
    """`run(popen)`, with what the processes of `popen` and pdt itself print kept in a log."""
    try:
        log = Log(folder(app_name))
    except OSError as exc:
        console.warn(f"pdt cannot keep this run's log: {console.escape(str(exc))}")
        return run(subprocess.Popen)
    code = 1
    try:
        with console.copied(log.write):
            code = run(log.popen)
    except KeyboardInterrupt:
        code = 130
        raise
    finally:
        log.end(code)
    return code


class Log:
    def __init__(self, home: Path) -> None:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        started = f"{datetime.now(timezone.utc):{run_files.START_FORM}}"
        self.file = (home / f"{started}-{storage.RUN_ID}.log").open("xb", buffering=0)
        self.writing = threading.Lock()
        self.open = True
        _lock(self.file.fileno(), wait=True)

    def write(self, text: str) -> None:
        try:
            with self.writing:
                if self.open:
                    self.file.write(b"".join(timed(line.encode("utf-8", "replace"))
                                             for line in text.split("\n")))
        except OSError as exc:
            self.open = False
            console.warn(f"pdt stopped writing this run's log: {console.escape(str(exc))}")

    def write_output(self, raw: bytes) -> None:
        """One line an app printed, as the terminal shows it at the end: with no colour codes,
        and only what follows the last carriage return, since a progress bar redraws its line."""
        try:
            text = raw.decode()
        except UnicodeDecodeError:
            text = raw.decode(locale.getpreferredencoding(False), "replace")
        shown = text.rstrip("\r").rsplit("\r", 1)[-1]
        if "\x1b" in shown:
            shown = Text.from_ansi(shown).plain
        if shown or not text.strip("\r"):
            self.write(shown)

    def end(self, code: int) -> None:
        self.write(f"{runs_cli.EXIT_MARKER}{code}")
        with self.writing:
            self.open = False
            self.file.close()

    def popen(self, command: list[str], **options) -> Process:
        return Process(self, command, options)


class Process:
    """A subprocess.Popen whose output goes to this process's own streams and to `log`. On
    macOS and Linux an app whose output goes to a terminal still gets one, so it keeps its
    colours. Windows gives it a pipe."""

    def __init__(self, log: Log, command: list[str], options: dict) -> None:
        self.log = log
        streams = [sys.stdout] if _same_place(sys.stdout, sys.stderr) else [sys.stdout, sys.stderr]
        channels = [_channel(stream) for stream in streams]
        env = dict(options.pop("env", None) or os.environ)
        if not all(terminal for _, _, terminal in channels):
            env.setdefault("PYTHONUNBUFFERED", "1")
        if os.name == "nt" and console.isatty(sys.stdout):
            env.setdefault("PYTHONIOENCODING", "utf-8")
        try:
            self.child = subprocess.Popen(command, env=env, stdout=channels[0][1],
                                          stderr=channels[-1][1], **options)
        except BaseException:
            for read, write, _ in channels:
                os.close(read)
                os.close(write)
            raise
        self.terminals = [write for _, write, terminal in channels if terminal]
        for _, write, terminal in channels:
            if not terminal:
                os.close(write)
        self.readers = [threading.Thread(target=self._copy, args=(read, stream.buffer), daemon=True)
                        for (read, _, _), stream in zip(channels, streams)]
        for reader in self.readers:
            reader.start()

    def __getattr__(self, name: str):
        return getattr(self.child, name)

    def wait(self, timeout: float | None = None) -> int:
        code = self.child.wait(timeout)
        while self.terminals:
            _close_terminal(self.terminals.pop())
        # A process that the app started can hold the output open after the app exits.
        deadline = time.monotonic() + DRAIN_SECONDS
        for reader in self.readers:
            reader.join(max(0.0, deadline - time.monotonic()))
        return code

    def _copy(self, read: int, out) -> None:
        rest = b""
        try:
            while True:
                try:
                    chunk = os.read(read, 65536)
                except OSError:  # Linux ends a pseudo-terminal with EIO
                    chunk = b""
                if not chunk:
                    break
                out.write(chunk)
                out.flush()
                *complete, rest = (rest + chunk).split(b"\n")
                for raw in complete:
                    self.log.write_output(raw)
                rest = rest[rest.rfind(b"\r", 0, -1) + 1:]
            if rest:
                self.log.write_output(rest)
        except (OSError, ValueError):
            pass  # Nobody reads pdt's output any more; the close below tells the app so.
        finally:
            os.close(read)


def _same_place(first, second) -> bool:
    if console.isatty(first) and console.isatty(second):
        return True
    try:
        return os.name != "nt" and os.path.sameopenfile(first.fileno(), second.fileno())
    except (OSError, ValueError):
        return False


def _channel(stream) -> tuple[int, int, bool]:
    """The end pdt reads, the end the app writes, and whether that end is a terminal."""
    if os.name == "nt" or not console.isatty(stream):
        return *os.pipe(), False
    import pty
    import termios
    read, write = pty.openpty()
    settings = termios.tcgetattr(write)
    settings[1] &= ~termios.OPOST
    termios.tcsetattr(write, termios.TCSANOW, settings)
    termios.tcsetwinsize(write, termios.tcgetwinsize(stream.fileno()))
    return read, write, True


def _close_terminal(fd: int) -> None:
    """macOS drops what the app wrote last unless pdt reads it before the terminal closes."""
    import termios
    with contextlib.suppress(OSError, termios.error):
        termios.tcdrain(fd)
    os.close(fd)
