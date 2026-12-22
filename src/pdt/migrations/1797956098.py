"""Updated the rules for AI agents, and kept your own lines.

Old shape: an AGENTS.md with an earlier scaffold.AGENTS_TEXT. pdt 0.1.20 and older wrote that text
with no markers:

    # AGENTS.md

    This folder is a pdt project: ...

New shape: the scaffold.AGENTS_TEXT of this pdt, between two marker lines. pdt owns the text
between them, and the user owns the rest of the file:

    <!-- pdt:begin ... -->
    # AGENTS.md

    This folder is a pdt project: ...
    <!-- pdt:end -->

    The user's own lines.

An AGENTS.md that pdt did not write stays as it is, and a project without one stays without.

Every change of AGENTS_TEXT gives this file a newer id ("Migrations" in AGENTS.md), so each project
goes through it again.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from pdt import config, scaffold
from pdt.migrations.base import Done

BEGIN = re.compile(r"<!-- pdt:begin\b.*-->")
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


def run(project: Path, write: bool) -> Done:
    """Bring pdt's part of the project's AGENTS.md to this pdt's text (pdt.migrations.base)."""
    path = project / "AGENTS.md"
    if not path.is_file():
        return Done()
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        # On Windows, `pdt init` wrote this file in the code page of the computer.
        text = raw.decode("cp1252", errors="replace")
    text = text.replace("\r\n", "\n")
    new = updated(text)
    if new == text:
        return Done()
    if write:
        config.write_text_atomically(path, new, newline="\r\n" if b"\r\n" in raw else "\n")
    return Done(changed=[path])


def updated(text: str) -> str:
    """The text of an AGENTS.md with pdt's part at this pdt's text."""
    lines = text.split("\n")
    begin = next((i for i, line in enumerate(lines) if BEGIN.fullmatch(line.strip())), None)
    if begin is not None:
        end = next((i for i, line in enumerate(lines) if i > begin and line.strip() == END), None)
        if end is None:
            return text
        return "\n".join([*lines[:begin], *scaffold.AGENTS_TEXT.splitlines(), *lines[end + 1:]])
    if not any(line.startswith(UNMARKED_INTRO) for line in lines):
        return text
    current = set(scaffold.AGENTS_TEXT.splitlines()) - {""}
    own = "\n".join(line for line in lines
                    if line not in current and _fingerprint(line) not in UNMARKED_LINES)
    own = re.sub(r"\n{3,}", "\n\n", own).strip("\n")
    return scaffold.AGENTS_TEXT + (f"\n{own}\n" if own.strip() else "")


def _fingerprint(line: str) -> str:
    return hashlib.sha256(line.strip().encode()).hexdigest()[:12]
