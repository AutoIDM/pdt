"""Run the starter-integration example, a Meltano app, on this computer, with the pdt on the PATH.

    meltano.py <wheel>

The app's run.py installs pdt-cli from the wheel. A test run must leave nothing for
the next run, and a second real run must start from the bookmark of the first.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

APP = "my-sync"
LOADED = [{"id": 1, "name": "Ada Example", "email": "ada@example.com"},
          {"id": 2, "name": "Ben Example", "email": "ben@example.com"}]


def pdt(project: Path, *args: str, steps: str = "") -> str:
    done = subprocess.run(["pdt", *args], cwd=project,
                          env={**os.environ, "NO_COLOR": "1", "PDT_STEPS": steps},
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")
    print(done.stdout, flush=True)
    if done.returncode != 0:
        sys.exit(f"FAIL  pdt {' '.join(args)} exited {done.returncode}")
    return done.stdout


def check(ok: bool, label: str) -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}", flush=True)
    if not ok:
        sys.exit(1)


def main() -> None:
    wheel = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        pdt(Path(folder), "init", "project", "--yes")
        project = Path(folder) / "project"
        pdt(project, "new", APP, "--from", "starter-integration")
        run_py = project / APP / "run.py"
        run_py.write_text(re.sub(r"(pdt-cli\[apps\])==[^\"]+", rf"\1 @ {wheel.as_uri()}",
                                 run_py.read_text()))
        loaded = project / APP / ".pdt" / "loaded.jsonl"

        test = pdt(project, "run", APP)
        check("bookmark value: None" in test and not loaded.exists(), "a test run does not load")

        first = pdt(project, "run", APP, steps="extract transform load")
        check("bookmark value: None" in first, "the first real run has no bookmark from the test run")
        rows = [json.loads(line) for line in loaded.read_text(encoding="utf-8").splitlines()]
        check(sorted(rows, key=lambda row: row["id"]) == LOADED, "it loads the rows that dbt prepared")

        second = pdt(project, "run", APP, steps="extract")
        check("bookmark value: 2026-01-07" in second, "the second real run starts from the bookmark")


if __name__ == "__main__":
    main()
