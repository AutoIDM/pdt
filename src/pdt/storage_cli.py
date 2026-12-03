"""CLI helpers behind `pdt storage`, called by every provider's storage command.

Each function takes a `pdt.utils.storage.Store` already scoped to one app.
"""

from __future__ import annotations

import dataclasses
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Callable

from pdt import config, console, runs_cli

USAGE = ("usage: pdt storage <app> ls [path] [--recursive] [--json] | get <path> [dest] [--open] "
         "| put <path> [source|-] [--yes] | query <sql> | unlock [--yes] | destroy [--yes] | --open")


def ls(store, path, as_json: bool = False, recursive: bool = False) -> int:
    with console.waiting(f"reading: {console.value(path or '/')}"):
        fs = store.fs()
        try:
            if recursive:
                entries = [dict(entry, name=name) for name, entry in
                           sorted(fs.find(path, detail=True).items())]
            else:
                entries = sorted(fs.ls(path, detail=True), key=lambda entry: entry["name"])
        except FileNotFoundError:
            entries = []
        totals = {entry["name"].rstrip("/"): [0, 0] for entry in entries
                  if entry.get("type") == "directory"}
        if totals:
            depth = len(next(iter(totals)).split("/"))
            for name, entry in fs.find(path, detail=True).items():
                top = totals.get("/".join(name.split("/")[:depth]))
                if top is not None:
                    top[0] += 1
                    top[1] += entry.get("size") or 0
    rows = []
    for entry in entries:
        files, size = totals.get(entry["name"].rstrip("/"), (1, entry.get("size")))
        rows.append({"name": entry["name"], "files": files, "size": size,
                     "type": entry.get("type", "file")})
    if as_json:
        console.data(json.dumps(rows))
        return 0
    if not rows:
        console.say(f"nothing under {console.value(path or '/')}")
        return 0
    console.table(["Path", "Files", "Size"],
                  [[row["name"], row["files"], console.size(row["size"] or 0)] for row in rows],
                  ["bold"])
    return 0


def get(store, path, dest: Path, show: bool = False) -> int:
    saved = dest / Path(path).name if dest.is_dir() else dest
    with console.waiting(f"downloading: {console.value(path)}"):
        store.fs().get(path, str(dest))
    console.done(f"saved {console.value(path)} to {console.value(dest)}")
    return runs_cli.open_place(str(saved.resolve())) if show else 0


def store_exists(store) -> bool:
    """Whether the place that holds the app folder exists: the bucket or container that
    pdt deploy creates, or the app's folder on Windows."""
    parent = dataclasses.replace(store, url=store.url.rstrip("/").rsplit("/", 1)[0] + "/")
    return parent.fs().exists("")


def put(store, app, path, source, assume_yes, deployed: Callable[[], bool]) -> int:
    from pdt import deploy

    if source != "-" and not Path(source).is_file():
        console.error(f"there is no file {console.value(source)}")
        return 1
    with console.waiting(f"reading: the storage of {console.value(app)}"):
        found = deployed()
    if not found:
        console.note(f"{console.value(app)} is not deployed, so there is no storage to write to.")
        return 0
    data = sys.stdin.buffer.read() if source == "-" else Path(source).read_bytes()
    shown = "stdin" if source == "-" else console.value(source)
    if not deploy.confirm([console.Markup(
            f"write {shown} ({console.size(len(data))}) to {console.value(path)} "
            f"in the storage of {console.value(app)}")], assume_yes):
        return 1
    with console.waiting(f"uploading: {console.value(path)}"):
        try:
            store.backend().put(path, data)
        except Exception as exc:  # each cloud SDK raises its own error type
            console.error(f"pdt could not write {console.value(path)} to the storage of "
                          f"{console.value(app)}: {console.escape(str(exc))}")
            return 1
    console.done(f"saved {shown} to {console.value(path)}")
    return 0


def query(store, sql) -> int:
    import duckdb

    fs = store.fs()
    with tempfile.TemporaryDirectory(prefix="pdt-storage-") as tmp:
        rewritten = sql
        for pattern in set(re.findall(r"'([^']+)'", sql)):
            with console.waiting(f"reading: objects that match {console.value(pattern)}"):
                matches = fs.glob(pattern)
            if not matches:
                console.error(f"no objects match {console.value(repr(pattern))}")
                return 1
            with console.waiting(f"downloading: {len(matches)} object(s) for "
                                 f"{console.value(pattern)}"):
                for match in matches:
                    local_path = Path(tmp) / match
                    local_path.parent.mkdir(parents=True, exist_ok=True)
                    fs.get(match, str(local_path))
            rewritten = rewritten.replace(f"'{pattern}'", f"'{Path(tmp) / pattern}'")
        result = duckdb.sql(rewritten)
        console.table([column[0] for column in result.description], result.fetchall())
    return 0


def unlock(store, app, assume_yes) -> int:
    from pdt import deploy

    held = store.read_lock()
    if held is None:
        console.say(f"no run holds the state of {console.value(app)}; nothing to unlock")
        return 0
    holder = f"run {held.get('run', '?')} started at {held.get('started', '?')}"
    if held.get("host"):
        holder += f" on {held['host']}"
    if not deploy.confirm([f"release the state lock held by {holder}",
                           "only do this when that run is no longer running"], assume_yes):
        return 1
    store.unlock()
    console.done(f"released the state lock of {console.value(app)}")
    return 0


def destroy(store, app, assume_yes) -> int:
    from pdt import deploy

    fs = store.fs()
    with console.waiting(f"reading: objects under {console.value(f'{app}/')}"):
        objects = fs.find("")
    if not objects:
        console.say(f"no objects under {console.value(f'{app}/')}")
        return 0
    if not deploy.confirm([console.Markup(
            f"delete {len(objects)} object(s) under {console.value(f'{app}/')}")], assume_yes):
        return 1
    with console.waiting(f"deleting: {len(objects)} object(s) under {console.value(f'{app}/')}"):
        fs.rm(objects)
    console.done(f"deleted {len(objects)} object(s) under {console.value(f'{app}/')}")
    return 0


def run(store, app: dict, rest: list[str], assume_yes: bool, page: str = "",
        note: str = "", deployed: Callable[[], bool] | None = None) -> int:
    name = app["name"]
    if not app["storage"]:
        console.error(f"storage is turned off for {console.value(name)}; "
                      f"remove {console.value('storage: false')} from "
                      f"{console.value(f'{name}/{config.app_file(app['dir']).name}')}")
        return 1
    as_json = "--json" in rest
    recursive = "--recursive" in rest
    assume_yes = assume_yes or "--yes" in rest or "-y" in rest
    show = "--open" in rest
    rest = [arg for arg in rest if arg not in ("--json", "--recursive", "--yes", "-y", "--open")]
    if show and as_json:
        console.error("--open does not print JSON; leave out --json")
        return 1
    if show and not rest:
        return runs_cli.open_place(page, note)
    handlers = {
        "ls": (0, lambda args: ls(store, args[0] if args else "", as_json, recursive)),
        "get": (1, lambda args: get(store, args[0],
                                    Path(args[1] if len(args) > 1 else Path(args[0]).name),
                                    show)),
        "put": (1, lambda args: put(store, name, args[0],
                                    args[1] if len(args) > 1 else Path(args[0]).name, assume_yes,
                                    deployed or (lambda: store_exists(store)))),
        "query": (1, lambda args: query(store, args[0])),
        "unlock": (0, lambda args: unlock(store, name, assume_yes)),
        "destroy": (0, lambda args: destroy(store, name, assume_yes)),
    }
    subcommand, *args = rest or [""]
    if subcommand not in handlers:
        console.error(console.escape(USAGE))
        return 1
    if as_json and subcommand != "ls":
        console.error("--json works only with ls")
        return 1
    if show and subcommand != "get":
        console.error("--open works only with get, or with no subcommand")
        return 1
    needed, handler = handlers[subcommand]
    if len(args) < needed:
        console.error(console.escape(USAGE))
        return 1
    return handler(args)
