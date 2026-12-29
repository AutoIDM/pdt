#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pdt-cli[apps]==PDT_VERSION", "meltano==4.4.1"]
# ///
"""Start Meltano. meltano.yml names the connectors and the jobs.

PDT_STEPS names the jobs to run. Without it, a run is a test: it runs only
TEST_STEPS, and the next run does not see what it read.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from pdt.config import ConfigError, load_env, merged_app, missing_env
from pdt.utils import storage
from pdt.utils.log import die, log

EXIT_CONFIG = 1
TEST_STEPS = ["extract", "transform"]

APP_DIR = Path(__file__).resolve().parent
MELTANO = shutil.which("meltano", path=str(Path(sys.executable).parent))


def meltano(*args: str, **env: str) -> int:
    return subprocess.run([MELTANO, *args], cwd=APP_DIR, env={**os.environ, **env}).returncode


def main() -> int:
    if "--install-only" in sys.argv:
        return meltano("install")

    try:
        app = merged_app(APP_DIR.name)
    except ConfigError as exc:
        die(EXIT_CONFIG, "config is not valid", problem=str(exc))
    load_env(APP_DIR)
    missing = missing_env(app)
    if missing != "":
        die(EXIT_CONFIG, f"env vars missing: {missing}")

    steps = os.environ.get("PDT_STEPS", "").split()
    jobs = steps or TEST_STEPS
    store = storage.store()
    state = APP_DIR / ".pdt" / store.run_folder() / "state"
    lease = store.pull("state/", state)
    try:
        log("info", "starting meltano", jobs=" ".join(jobs), test=not steps, state=str(state))
        return meltano("run", *jobs, DUCKDB_PATH=str(state / "data.duckdb"),
                       MELTANO_DATABASE_URI="sqlite:///" + (state / "meltano.db").as_posix())
    finally:
        if steps:
            store.push(state, "state/", lease)
        else:
            store.abort(lease)


if __name__ == "__main__":
    sys.exit(main())
