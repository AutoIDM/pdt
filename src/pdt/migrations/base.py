"""What a migration is, and the helper most of them use to edit config files.

A migration is one module of this package named `<id>.py`, where the id is the time it was
written. The first line of its docstring is what it did, printed after each file it changed;
the rest shows the old and the new shape. It defines `run(project, write)`, which changes the
project's files and says what it changed. With write False it changes nothing and says what it
would change, for `pdt deploy --plan`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from pdt import config


@dataclass
class Done:
    # The files the migration changed, or would change.
    changed: list[Path] = field(default_factory=list)
    # What it found but could not move, each naming the file and line. pdt stops migrating there.
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Migration:
    # When it was written, in seconds since 1970-01-01 UTC: its module's name.
    # Migrations run in this order, and the project's pdt_migration holds the newest it went
    # through. A whole number below 2**63, so any 64-bit reader holds it.
    id: int
    # What it did: the first line of its docstring, for the line that names each changed file.
    summary: str
    run: Callable[[Path, bool], Done]


# The old name of an app's own settings file, which migration 1797610251 renames to pdt.yml. Only migrations read it, so an older migration edits an app's config.yml first.
OLD_APP_FILE = "config.yml"


def app_folders(project: Path) -> list[Path]:
    """Each app folder of the project, also one whose settings file is still a config.yml."""
    return [child for child in sorted(project.iterdir())
            if not child.name.startswith(".") and child.is_dir()
            and (config.is_app(child)
                 or ((child / "Dockerfile").is_file() and (child / OLD_APP_FILE).is_file()))]


def config_files(project: Path) -> list[Path]:
    """The project's pdt.yml and the settings file of each app folder that has one: its
    pdt.yml, else its config.yml."""
    files = [project / config.PROJECT_FILE]
    for folder in app_folders(project):
        path = next((folder / name for name in (config.APP_FILE, OLD_APP_FILE)
                     if (folder / name).is_file()), None)
        if path is not None:
            files.append(path)
    return files


def edit_config_files(project: Path, edit: Callable[[str], tuple[str, list[str]]],
                      write: bool = True) -> Done:
    """Run `edit` on the text of each config file of the project, and write back each file it
    changed (when `write`), with the file's own line endings. `edit` returns the new text and
    what it found but could not move. It edits the text rather than the parsed YAML, so comments
    survive."""
    done = Done()
    for path in config_files(project):
        shown = path.relative_to(project).as_posix()
        raw = path.read_bytes()
        text, notes = edit(_text(raw))
        done.notes += [f"{shown}: {note}" for note in notes]
        if text == _text(raw):
            continue
        done.changed.append(path)
        if not write:
            continue
        # Read again under the lock, so a change another pdt made meanwhile is not lost.
        with config.locked(path):
            raw = path.read_bytes()
            text, _notes = edit(_text(raw))
            # The file's own line endings, also on Windows, where the default turns \n into \r\n.
            config.write_text_atomically(path, text, newline="\r\n" if b"\r\n" in raw else "\n")
    return done


def _text(raw: bytes) -> str:
    return raw.decode("utf-8-sig").replace("\r\n", "\n")
