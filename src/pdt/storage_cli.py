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
READ_USAGE = "usage: pdt storage <app> ls [path] [--recursive] [--json] | get <path> [dest]"


def ls(store, path, as_json: bool = False, recursive: bool = False, retry: bool = False) -> int:
    call = storage._until_access if retry else (lambda fn: fn())
    with console.waiting(f"reading: {console.value(path or '/')}"):
        fs = store.fs()
        try:
            if recursive:
                entries = [dict(entry, name=name) for name, entry in
                           sorted(call(lambda: fs.find(path, detail=True)).items())]
            else:
                entries = sorted(call(lambda: fs.ls(path, detail=True)),
                                 key=lambda entry: entry["name"])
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


def get(store, path, dest: Path, show: bool = False, retry: bool = False) -> int:
    saved = dest / Path(path).name if dest.is_dir() else dest
    call = storage._until_access if retry else (lambda fn: fn())
    with console.waiting(f"downloading: {console.value(path)}"):
        call(lambda: store.fs().get(path, str(dest)))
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


def _safe_remote_path(path: str) -> bool:
    if not path:
        return True
    parts = Path(path.replace("\\", "/")).parts
    return not path.startswith(("/", "\\")) and ".." not in parts


def read_app(other: str | None, rest: list[str]) -> int:
    """`pdt storage <other> ls|get` inside a running app (`PDT_STORAGE_READ_URLS` or
    `PDT_STORAGE_URL` set): reads an app listed under `storage: read:` as the app itself, so
    deployed containers in any language use the standard `pdt storage` command."""
    if not other or not rest or rest[0] not in ("ls", "get"):
        console.error(console.escape(READ_USAGE))
        return 1
    subcommand, *raw = rest
    as_json = False
    args: list[str] = []
    for arg in raw:
        if arg == "--json" and subcommand == "ls":
            as_json = True
        elif arg == "--recursive" and subcommand == "ls":
            continue
        elif arg.startswith("-"):
            console.error(f"unknown option {console.value(arg)}\n{console.escape(READ_USAGE)}")
            return 1
        else:
            args.append(arg)
    if (subcommand == "ls" and len(args) > 1) or (subcommand == "get" and len(args) not in (1, 2)):
        console.error(console.escape(READ_USAGE))
        return 1
    remote = args[0] if args else ""
    if (subcommand == "get" and not remote) or not _safe_remote_path(remote):
        console.error(f"invalid path {console.value(remote)}: path must stay inside the app folder")
        return 1
    try:
        store = storage.read_only(other)
    except (KeyError, ValueError, config.ConfigError) as e:
        console.error(console.escape(str(e.args[0])))
        return 1
    try:
        if subcommand == "ls":
            # Azure's Blob ABAC rule permits listing by folder prefix (recursive find) and refuses
            # a non-recursive directory check.
            return ls(store, remote, as_json, recursive=True, retry=True)
        dest = Path(args[1] if len(args) > 1 else Path(remote).name)
        return get(store, remote, dest, retry=True)
    except ModuleNotFoundError as e:
        console.error(f"missing {console.value(e.name or str(e))}; install "
                      f"{console.value('pdt-cli[apps]')} in this container to read cloud storage")
        return 1
    except FileNotFoundError:
        console.error(f"{console.value(remote)} was not found in {console.value(other)}'s storage")
        return 1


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
