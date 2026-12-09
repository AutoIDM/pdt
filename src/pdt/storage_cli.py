"""CLI helpers behind `pdt storage`, called by every provider's storage command.

Each function takes a `pdt.utils.storage.Store` already scoped to one app.
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

from pdt import config, console, runs_cli
from pdt.utils import storage

USAGE = ("usage: pdt storage <app> ls [path] [--recursive] [--json] | get <path> [dest] [--open] "
         "| query <sql> | unlock [--yes] | destroy [--yes] | --open")
READ_USAGE = "usage: pdt storage read <other app> ls [path] [--json] | get <path> [dest]"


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


def read(rest: list[str]) -> int:
    """`pdt storage read OTHER ls|get`: the folder of an app that the app of the working
    folder lists under `storage: read:`, read as the process itself, so a deployed app in
    any language can start it."""
    as_json = "--json" in rest
    rest = [arg for arg in rest if arg != "--json"]
    if len(rest) < 2 or rest[1] not in ("ls", "get") or (rest[1] == "get" and len(rest) < 3):
        console.error(console.escape(READ_USAGE))
        return 1
    other, subcommand, *args = rest
    if as_json and subcommand != "ls":
        console.error("--json works only with ls")
        return 1
    try:
        store = storage.read_only(other)
    except (KeyError, ValueError) as e:
        console.error(console.escape(str(e.args[0])))
        return 1
    if subcommand == "ls":
        # Every file under the path: the access rule of a deployed Azure app permits a list
        # by folder prefix, which is what a recursive list sends, and refuses a plain ls.
        return ls(store, args[0] if args else "", as_json, recursive=True)
    return get(store, args[0], Path(args[1] if len(args) > 1 else Path(args[0]).name))


def run(store, app: dict, rest: list[str], assume_yes: bool, page: str = "",
        note: str = "") -> int:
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
    code = handler(args)
    if code == 0 and not as_json and not show and subcommand in ("ls", "get"):
        console.say()
        if subcommand == "ls":
            console.next_steps([(f"pdt storage {name} --open",
                                 "open the storage in the cloud console" if page.startswith("https://")
                                 else "open the storage folder")])
        else:
            console.next_steps([(runs_cli.command_text(["pdt", "storage", name, "get", *args, "--open"]),
                                 "save the file again and open it")])
    return code
