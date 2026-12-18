"""Move a project's settings to the shape this pdt reads, one pdt release at a time.

pdt reads only the newest shape of its settings. When a release moves, renames, or retires a
setting, a migration moves the project's files to the new shape, and the old shape is read
nowhere else: `pdt validate` only says where an old key went.

The project's pdt.yml records the release whose settings it has as `pdt_version:`, the version
of the newest migration it went through. A project without the key has the settings of
BASE_VERSION, the last release before migrations. Before each command that works on a project
(cli.run) and at the end of `pdt upgrade`, `run` applies each migration newer than the project,
in order, and then saves the version of the last one, without a line of its own: each file a
migration changed has one. pdt.yml changes only when there is a newer migration: a release with
none leaves it as it is.

A project whose `pdt_version` is newer than this pdt's newest migration was moved by a newer
pdt, which this pdt cannot read, so `run` stops with a ConfigError that says to upgrade.

Each migration is a module of this package that defines one `MIGRATION` (pdt.migrations.base),
named after its version, and MIGRATIONS lists them in order. A migration finds the old shape in
the files, and leaves a file without it as it is, so running it again changes nothing.
`pdt migrate --from VERSION` runs every migration after VERSION again, for a file that a branch
made before a migration brought back. When a migration finds a value it cannot move, `run`
stops there and saves no newer version, so the next command tries again.
"""

from __future__ import annotations

import re
from pathlib import Path

from pdt import config, console
from pdt.config import ConfigError
from pdt.migrations import v0_1_20_web_resources
from pdt.migrations.base import Migration

# Every migration, oldest first.
MIGRATIONS: tuple[Migration, ...] = (
    v0_1_20_web_resources.MIGRATION,
)
# The settings of a project whose pdt.yml has no pdt_version: those of the last release that
# had no migrations.
BASE_VERSION = "0.1.19"
LATEST = MIGRATIONS[-1].version
KEY = "pdt_version"
VERSION = re.compile(r"\d+\.\d+\.\d+")


def version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def version_problem(value: object) -> str:
    """Why a pdt_version value is not one, or ""."""
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        return (f"{KEY} must be a pdt release in quotes, such as \"{LATEST}\"; pdt writes it "
                "when it moves the project's settings")
    if version_tuple(value) > version_tuple(LATEST):
        from pdt import __version__
        return (f"{KEY} is {value}: a newer pdt moved this project's settings to those of pdt "
                f"{value}, and this pdt is {__version__}, which cannot read them. Run "
                "`pdt upgrade`")
    return ""


def project_version(project: Path) -> str:
    """The release whose settings the project has. Raises ConfigError for a pdt_version this pdt
    cannot read."""
    value = config.load_yaml(project / config.PROJECT_FILE).get(KEY)
    if value is None:
        return BASE_VERSION
    problem = version_problem(value)
    if problem:
        raise ConfigError(f"{config.PROJECT_FILE}: {problem}")
    return str(value)


def pending(project: Path, since: str | None = None) -> list[Migration]:
    """The migrations newer than the project, or than `since`."""
    after = version_tuple(since or project_version(project))
    return [migration for migration in MIGRATIONS if version_tuple(migration.version) > after]


def run(project: Path, plan: bool = False, since: str | None = None) -> list[Migration]:
    """Apply each pending migration in order and save the project's new pdt_version; return the
    migrations that finished. With `plan`, change nothing, and raise ConfigError when a pending
    migration would change a file, since this pdt cannot read the settings until it runs."""
    current = project_version(project)
    todo = pending(project, since)
    if plan:
        if any(migration.run(project, False).changed for migration in todo):
            raise ConfigError(f"this project has the settings of pdt {current}, and this pdt "
                              f"reads those of pdt {LATEST}. Run a pdt command without --plan, "
                              "such as `pdt validate`, which moves them, then plan again.")
        return []
    finished = []
    for migration in todo:
        done = migration.run(project, True)
        for path in done.changed:
            console.done(f"Migrated {console.value(path.relative_to(project).as_posix())} to pdt "
                         f"{console.value(migration.version)}: {console.escape(migration.summary)}")
        if done.notes:
            for note in done.notes:
                console.warn(console.escape(note))
            console.warn(f"pdt moves this project to the settings of pdt "
                         f"{console.value(migration.version)} once you fix the above; until then "
                         "each command tries again")
            break
        finished.append(migration)
    if finished and version_tuple(finished[-1].version) > version_tuple(current):
        save_version(project, finished[-1].version)
    return finished


def save_version(project: Path, version: str) -> None:
    """Write `pdt_version: "<version>"` into the project's pdt.yml: in place of the key, or else
    below the comments at the top of the file."""
    path = project / config.PROJECT_FILE
    line = f'{KEY}: "{version}"'
    with config.locked(path):
        raw = path.read_bytes()
        lines = raw.decode("utf-8-sig").replace("\r\n", "\n").split("\n")
        found = next((i for i, text in enumerate(lines) if re.match(rf"{KEY}\s*:", text)), None)
        if found is not None:
            lines[found] = line
        else:
            at = 0
            while at < len(lines) and lines[at].startswith("#"):
                at += 1
            if at and at < len(lines) and not lines[at].strip():
                at += 1
            lines[at:at] = ["# The pdt release whose settings this project has. pdt moves it "
                            "forward.", line, ""]
        config.write_text_atomically(path, "\n".join(lines),
                                     newline="\r\n" if b"\r\n" in raw else "\n")
