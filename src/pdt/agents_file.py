"""Keep pdt's part of a project's AGENTS.md at the text this pdt writes.

`pdt init` writes scaffold.AGENTS_TEXT into AGENTS.md between two marker lines. pdt owns the text
between them, and the user owns the rest of the file. Before each command that works on a project,
`refresh` replaces pdt's text when it is not the newest. The first marker holds
scaffold.AGENTS_ID, so an older pdt leaves the text of a newer one as it is.

This is not a migration (pdt.migrations): an old AGENTS.md stops no command, so it needs no
`pdt_migration`, and a teammate's older pdt keeps working.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from pdt import config, console, scaffold

NAME = "AGENTS.md"
BEGIN = re.compile(r"<!-- pdt:begin (\d+)\b.*-->")
END = "<!-- pdt:end -->"
UNMARKED_INTRO = "This folder is a pdt project: "
# Each line of the texts that pdt wrote before it had markers, as the start of its SHA-256. A line
# of such a file that is not here is the user's own. Texts with markers never need a new entry.
UNMARKED_LINES = frozenset("""
059591b2479e 12356c7a4260 1b7e2d0e93f2 1c5ca75039f7 1d7d3c52e345 1f2f7943811a 204aa1e75dc7
23502c4bd080 29a0d3e2bee7 29f4ff788e47 3a04b804fd28 3a7566bf977c 3b58a1205f8d 446be7dd288f
508ebc739ac7 52b75b0929ff 532995509bec 58999399ba4b 61e4e605e216 65aa1b231a15 6884692ca0ea
6c99393dd63c 6ceaeb289dd5 6ebab0555eb3 776cc458485e 787fc8d64a17 7a008e930aa4 7de45296613f
7edeb12d5134 82edd68655b7 8b675ffa2fc6 8e1e750ceda5 8f1b98db540b 91bab6ef0e9e a0b36345e4e4
bba692a84d95 c04869109a29 c224c001ec7a c31dea8c003b c3749fd05ab0 d2093cd478ed d77f910529a0
d786ebbbf030 df1e99e02fca e3ef919be9e5 e4d1422f92f9 e650a2fe4a04 e939e1e05f84 ec8719aeee0d
f6540782143a
""".split())


def block() -> str:
    return (f"<!-- pdt:begin {scaffold.AGENTS_ID} pdt writes the text from here to pdt:end, and "
            "replaces it when pdt changes. Write your own rules below pdt:end. -->\n"
            f"{scaffold.AGENTS_TEXT}{END}\n")


def updated(text: str) -> str:
    """The text of an AGENTS.md with pdt's part at the newest text. A file that pdt did not
    write, or that a newer pdt wrote, comes back as it is."""
    lines = text.split("\n")
    begin = next((i for i, line in enumerate(lines) if BEGIN.fullmatch(line.strip())), None)
    if begin is not None:
        end = next((i for i, line in enumerate(lines) if i > begin and line.strip() == END), None)
        if end is None or int(BEGIN.fullmatch(lines[begin].strip()).group(1)) > scaffold.AGENTS_ID:
            return text
        return "\n".join([*lines[:begin], *block().splitlines(), *lines[end + 1:]])
    if not any(line.startswith(UNMARKED_INTRO) for line in lines):
        return text
    own = "\n".join(line for line in lines if _fingerprint(line) not in UNMARKED_LINES)
    own = re.sub(r"\n{3,}", "\n\n", own).strip("\n")
    return block() + (f"\n{own}\n" if own.strip() else "")


def _fingerprint(line: str) -> str:
    return hashlib.sha256(line.strip().encode()).hexdigest()[:12]


def refresh(project: Path) -> None:
    """Bring the project's AGENTS.md to the newest text. A project without one
    stays without, and a file pdt cannot read or write does not stop the user's command."""
    path = project / NAME
    if not path.is_file():
        return
    try:
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            # On Windows, `pdt init` wrote this file in the code page of the computer.
            text = raw.decode("cp1252")
        text = text.replace("\r\n", "\n")
        new = updated(text)
        if new == text:
            return
        config.write_text_atomically(path, new, newline="\r\n" if b"\r\n" in raw else "\n")
    except (OSError, UnicodeError) as e:
        console.warn(f"could not update {console.value(NAME)}: {console.escape(str(e))}")
        return
    console.done(f"Updated {console.value(NAME)}: the newest pdt rules for AI agents. Any lines of "
                 "your own are kept.")
