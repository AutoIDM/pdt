#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.15"
# dependencies = [
#     "pyyaml",
#     "rich",
#     "python-dotenv",
#     "backoff",
#     "fsspec",
#     "duckdb",
# ]
# ///
"""`pdt storage APP --local`: the storage folder that `pdt run` uses on this computer."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

if "pdt" not in sys.modules:
    _package = Path(__file__).resolve().parent
    _spec = importlib.util.spec_from_file_location("pdt", _package / "__init__.py",
                                                   submodule_search_locations=[str(_package)])
    sys.modules["pdt"] = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(sys.modules["pdt"])
from pdt import config, console, storage_cli
from pdt.utils.storage import Store


def main(app_name: str, rest: list[str]) -> int:
    console.json_output()
    app = config.merged_app(app_name)
    folder = config.find_project() / ".pdt" / "storage" / app_name
    return storage_cli.run(Store(folder.as_uri() + "/", None), app, rest, False, str(folder),
                           local=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
