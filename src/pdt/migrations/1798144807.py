"""Added email alerts to the rules for AI agents, and kept your own lines.

Old shape: an AGENTS.md whose pdt text names only Slack and Teams alerts:

    Configure Slack or Teams alerts with `pdt alerts setup`

New shape: the scaffold.AGENTS_TEXT of this pdt, which names email too:

    Configure Slack, Teams, or email alerts with `pdt alerts setup`
"""

from __future__ import annotations

import importlib

run = importlib.import_module("pdt.migrations.1798050103").run
