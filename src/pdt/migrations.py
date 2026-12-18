"""Move a project's config files from the shape an older pdt read to the shape this pdt reads.

Each `Migration` names the pdt release that changed the shape, and edits the text of one config
file: the project's pdt.yml (its `apps:` entries) or an app's own pdt.yml (or config.yml). It
edits the text, as config.save_platform_key does, so comments and the order of keys survive, and
it moves a value to the same file and the same app it was in.

A migration finds the old shape in the file alone, and leaves a file without it as it is. pdt
keeps no record of which migrations ran: the files are the record, so a file from an old branch
or from a teammate who still runs an older pdt is moved too, and running every migration again
changes nothing.

`migrate` runs them before each command that works on a project (cli.run), except
`pdt deploy --plan`, which changes no config file, and at the end of `pdt upgrade`. It prints
each file it changed, and warns about a value it found but could not move, which `pdt validate`
then names too.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import yaml

from pdt import config, console

# A list of (first line, line after the last, new lines) to put in place of those lines.
Edits = list[tuple[int, int, list[str]]]


@dataclass(frozen=True)
class Migration:
    # The pdt release that reads the new shape.
    version: str
    # What moved, for the line that names a changed file.
    summary: str
    # The new text of a file, and what it found but could not move.
    edit: Callable[[str], tuple[str, list[str]]]


def migrate(project: Path | None = None) -> list[Path]:
    """Run every migration on every config file of the project, and return the files changed."""
    project = project or config.find_project()
    changed = []
    for path in config_files(project):
        shown = path.relative_to(project).as_posix()
        try:
            text, done, notes = _migrated(path.read_bytes())
            if done:
                # Read again under the lock, so a file another pdt changed meanwhile is not lost.
                with config.locked(path):
                    raw = path.read_bytes()
                    text, done, notes = _migrated(raw)
                    if done:
                        # The file's own line endings, also on Windows, where the default
                        # would turn \n into \r\n.
                        config.write_text_atomically(
                            path, text, newline="\r\n" if b"\r\n" in raw else "\n")
        except (OSError, UnicodeError) as e:
            console.warn(f"could not migrate {console.value(shown)}: {console.escape(str(e))}")
            continue
        for note in notes:
            console.warn(f"{console.value(shown)}: {console.escape(note)}")
        for migration in done:
            console.done(f"Migrated {console.value(shown)} to pdt "
                         f"{console.value(migration.version)}: {console.escape(migration.summary)}")
        if done:
            changed.append(path)
    return changed


def _migrated(raw: bytes) -> tuple[str, list[Migration], list[str]]:
    """The text of a file after every migration, the migrations that changed it, and what they
    found but could not move."""
    text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    done, notes = [], []
    for migration in MIGRATIONS:
        before = text
        text, found = migration.edit(text)
        notes += found
        if text != before:
            done.append(migration)
    return text, done, notes


def config_files(project: Path) -> list[Path]:
    """The project's pdt.yml and the settings file of each app folder that has one."""
    files = [project / config.PROJECT_FILE]
    for name in config.app_folders():
        path = config.app_file(project / name)
        if path.is_file():
            files.append(path)
    return files


# pdt 0.1.20: `resources:` sizes any app, and the request and scale keys of a web app sit in
# `web:` itself.

SIZE_KEYS = ("cpu", "memory")


def move_web_resources(text: str) -> tuple[str, list[str]]:
    """Move `cpu` and `memory` of each `web.resources` to a `resources:` next to that `web:`,
    and its other keys (timeout, min_instances, max_instances, concurrency) into the `web:`."""
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return text, []  # pdt validate names what is wrong with the file
    if not isinstance(root, yaml.MappingNode):
        return text, []
    # An app's own file holds the app at its top level, and the project's file in apps: entries.
    sections = [root]
    apps = _value(root, "apps")
    if isinstance(apps, yaml.SequenceNode):
        sections += [item for item in apps.value if isinstance(item, yaml.MappingNode)]
    lines = text.split("\n")
    edits: Edits = []
    notes = []
    for section in sections:
        web_pair = _pair(section, "web")
        if web_pair is None or not isinstance(web_pair[1], yaml.MappingNode):
            continue
        res_pair = _pair(web_pair[1], "resources")
        if res_pair is None:
            continue
        line = f"line {res_pair[0].start_mark.line + 1}"
        if web_pair[1].flow_style:
            notes.append(f"{line}: web: is written on one line, so pdt cannot move web.resources "
                         "out of it; move cpu and memory to resources:, and the other keys into "
                         "web:, by hand")
        elif _pair(section, "resources") is not None:
            notes.append(f"{line}: the app has both resources: and web.resources; move the keys "
                         "of web.resources by hand, cpu and memory to resources: and the other "
                         "keys into web:")
        elif not isinstance(res_pair[1], yaml.MappingNode) and not _empty(res_pair[1]):
            notes.append(f"{line}: web.resources is no mapping, so pdt leaves it for you to fix")
        else:
            edits += _move_resources(text, lines, *web_pair, *res_pair)
    # From the end of the file back, so each edit leaves the lines of the earlier ones in place.
    for start, end, new in sorted(edits, key=lambda edit: (edit[0], edit[1]), reverse=True):
        lines[start:end] = new
    return "\n".join(lines), notes


MIGRATIONS = (
    Migration("0.1.20", "moved cpu and memory of web.resources to resources:, and its other keys "
                        "into web:", move_web_resources),
)


def _move_resources(text: str, lines: list[str], web_key: yaml.Node, web: yaml.MappingNode,
                    res_key: yaml.Node, res: yaml.Node) -> Edits:
    web_col, res_col = web_key.start_mark.column, res_key.start_mark.column
    res_start, res_end = res_key.start_mark.line, _last_line(res_key, res) + 1
    size_lines: list[str] = []
    scale_lines: list[str] = []
    if isinstance(res, yaml.MappingNode) and not res.flow_style:
        # Each key moves with its own lines and the comment lines above it, shifted to the
        # indent of its new home.
        first = res_start + 1
        for key, value in res.value:
            stop = _last_line(key, value) + 1
            chunk = lines[first:stop]
            if key.value in SIZE_KEYS:
                size_lines += _dedent(chunk, res_col - web_col)
            else:
                scale_lines += _dedent(chunk, key.start_mark.column - res_col)
            first = stop
    elif isinstance(res, yaml.MappingNode):
        for key, value in res.value:
            pair = f"{_source(text, key)}: {_source(text, value)}"
            if key.value in SIZE_KEYS:
                size_lines.append(" " * res_col + pair)
            else:
                scale_lines.append(" " * res_col + pair)
    header = " " * web_col + "resources:"
    rest = lines[res_start][res_key.end_mark.column:]
    if "#" in rest and not (isinstance(res, yaml.MappingNode) and res.flow_style):
        header += "  " + rest[rest.index("#"):]
    web_end = _last_line(web_key, web) + 1
    return [(res_start, res_end, scale_lines),
            (web_end, web_end, [header, *size_lines] if size_lines else [])]


def _pair(mapping: yaml.MappingNode, name: str) -> tuple[yaml.Node, yaml.Node] | None:
    return next(((key, value) for key, value in mapping.value
                 if isinstance(key, yaml.ScalarNode) and key.value == name), None)


def _value(mapping: yaml.MappingNode, name: str) -> yaml.Node | None:
    pair = _pair(mapping, name)
    return pair[1] if pair else None


def _empty(node: yaml.Node) -> bool:
    """A key with no value, such as `resources:` alone on its line."""
    return isinstance(node, yaml.ScalarNode) and node.value == "" and node.style is None


def _last_line(key: yaml.Node, value: yaml.Node) -> int:
    """The last line of `key: value`, 0-based. A value with nothing after the colon has its
    marks at the next token, so its key's line is the last line."""
    if _empty(value):
        return key.start_mark.line
    if isinstance(value, yaml.MappingNode) and not value.flow_style and value.value:
        return _last_line(*value.value[-1])
    if isinstance(value, yaml.SequenceNode) and not value.flow_style and value.value:
        return _last_line(value.value[-1], value.value[-1])
    end = value.end_mark
    # A block scalar ends at the start of the line after it.
    return end.line - 1 if end.column == 0 and end.line > value.start_mark.line else end.line


def _source(text: str, node: yaml.Node) -> str:
    return text[node.start_mark.index:node.end_mark.index]


def _dedent(chunk: list[str], width: int) -> list[str]:
    return [line[min(width, len(line) - len(line.lstrip(" "))):] for line in chunk]
