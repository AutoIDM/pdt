"""Retire `web.resources`: its keys moved out of it.

Old shape (pdt 0.1.19 and older): a web app's size, request timeout, and scale sit in
`web.resources`:

    web:
      resources:
        cpu: 2
        memory: 4GiB
        timeout: 60
        max_instances: 5

New shape: `resources:` sizes any app, so `cpu` and `memory` go to a `resources:` next to that
`web:`, in the same file and the same app; the other keys (timeout, min_instances,
max_instances, concurrency) go into the `web:` itself:

    web:
      timeout: 60
      max_instances: 5
    resources:
      cpu: 2
      memory: 4GiB

pdt reads `web.resources` nowhere else, and keeps no message about it.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from pdt.migrations.base import Done, Migration, edit_config_files

# A list of (first line, line after the last, new lines) to put in place of those lines.
Edits = list[tuple[int, int, list[str]]]


def run(project: Path, write: bool) -> Done:
    return edit_config_files(project, move_web_resources, write)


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


MIGRATION = Migration(1797609708, "moved cpu and memory of web.resources to resources:, and its "
                                   "other keys into web:", run)
