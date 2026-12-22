"""Move a project's settings, and the text pdt wrote into its AGENTS.md, to those of this pdt.

pdt reads only the newest shape of its settings. When pdt moves, renames, or retires a setting,
a migration moves the project's files to the new shape, and pdt reads the old shape nowhere
else, not even to say where it went: the migration's docstring and docs/migrations.md do that.

Each migration has an id: the time it was written, in seconds since 1970 UTC. The project's
pdt.yml records the id of the newest migration it went through as `pdt_migration:`; a project
without the key went through none. A pdt release ships every migration up to its own newest, so
the release points at that time. Before each command that works on a project (cli.run) and at
the end of `pdt upgrade`, `run` applies each migration newer than the project, oldest first, and
then saves the id of the last one, without a line of its own: each file a migration changed has
one. pdt.yml changes only when there is a newer migration.

A project whose `pdt_migration` is newer than this pdt's newest migration was moved by a newer
pdt, which this pdt cannot read, so `run` stops with a ConfigError that says to upgrade.

Each migration is one module of this package named `<id>.py` (pdt.migrations.base), and
MIGRATIONS holds every such module, oldest first. One migration makes one change
("Migrations" in AGENTS.md has the rules). A migration finds the old shape in the files and
leaves a file without it as it is, so running it again changes nothing: `pdt migrate` runs every
migration, for a file that a branch made before a migration brought back. When a migration finds
a value it cannot move, `run` stops there and saves no newer id, so the next command tries
again.
"""

from __future__ import annotations

import importlib
import pkgutil
import re
from pathlib import Path

from pdt import config, console
from pdt.config import ConfigError
from pdt.migrations.base import Migration


def _load() -> tuple[Migration, ...]:
    """Each `<id>.py` module of this package, oldest first."""
    found = []
    for info in pkgutil.iter_modules(__path__):
        if info.name.isdigit():
            module = importlib.import_module(f"{__name__}.{info.name}")
            summary = (module.__doc__ or "").strip().split("\n")[0]
            found.append(Migration(int(info.name), summary, module.run))
    return tuple(sorted(found, key=lambda migration: migration.id))


MIGRATIONS = _load()
NEWEST = MIGRATIONS[-1].id
KEY = "pdt_migration"


def stamp_problem(value: object) -> str:
    """Why a pdt_migration value is not one this pdt reads, or ""."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return (f"{KEY} must be the id of a pdt migration, such as {NEWEST}; pdt writes it when it "
                "moves the project's settings")
    if value > NEWEST:
        from pdt import __version__
        return (f"{KEY} is {value}: a newer pdt moved this project's settings, and this pdt is "
                f"{__version__}, which cannot read them. Run `pdt upgrade`")
    return ""


def project_stamp(project: Path) -> int:
    """The id of the newest migration the project went through, or 0 for none. Raises
    ConfigError for a pdt_migration this pdt cannot read."""
    value = config.load_yaml(project / config.PROJECT_FILE).get(KEY)
    if value is None:
        return 0
    problem = stamp_problem(value)
    if problem:
        raise ConfigError(f"{config.PROJECT_FILE}: {problem}")
    return int(value)


def pending(project: Path) -> list[Migration]:
    """The migrations newer than the project."""
    after = project_stamp(project)
    return [migration for migration in MIGRATIONS if migration.id > after]


def run(project: Path, plan: bool = False, everything: bool = False) -> list[Migration]:
    """Apply each pending migration (with `everything`, each migration) in order and save the
    project's new pdt_migration; return the migrations that finished. With `plan`, change
    nothing, and raise ConfigError when a pending migration would change a file, since this pdt
    cannot read the settings until it runs."""
    current = project_stamp(project)
    todo = list(MIGRATIONS) if everything else pending(project)
    if plan:
        if any(migration.run(project, False).changed for migration in todo):
            raise ConfigError("this project's settings are older than those this pdt reads. Run "
                              "a pdt command without --plan, such as `pdt validate`, which moves "
                              "them, then plan again.")
        return []
    finished = []
    for migration in todo:
        done = migration.run(project, True)
        for path in done.changed:
            console.done(f"Migrated {console.value(path.relative_to(project).as_posix())}: "
                         f"{console.escape(migration.summary)}")
        if done.notes:
            for note in done.notes:
                console.warn(console.escape(note))
            console.warn("pdt moves this project's settings the rest of the way once you fix the "
                         "above; until then each command tries again")
            break
        finished.append(migration)
    if finished and finished[-1].id > current:
        save_stamp(project, finished[-1].id)
    return finished


def save_stamp(project: Path, migration_id: int) -> None:
    """Write `pdt_migration: <id>` into the project's pdt.yml: in place of the key, or else
    below the comments at the top of the file."""
    path = project / config.PROJECT_FILE
    line = f"{KEY}: {migration_id}"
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
            lines[at:at] = [COMMENT, line, ""]
        config.write_text_atomically(path, "\n".join(lines),
                                     newline="\r\n" if b"\r\n" in raw else "\n")


# The line above pdt_migration in a project's pdt.yml.
COMMENT = "# The newest pdt migration this project went through. pdt moves it forward."
