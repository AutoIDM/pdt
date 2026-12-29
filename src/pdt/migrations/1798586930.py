"""Added the folder for a run's output files to the rules for AI agents, and kept your own lines.

Old shape: an AGENTS.md whose pdt text names PDT_OUTPUT_DIR only for PowerShell:

    writes files to keep into `$env:PDT_OUTPUT_DIR`

New shape: the scaffold.AGENTS_TEXT of this pdt, which names it for every app:

    Every app, Python or PowerShell, writes the files a run should keep to `PDT_OUTPUT_DIR`
"""

from __future__ import annotations

import importlib

run = importlib.import_module("pdt.migrations.1798050103").run
