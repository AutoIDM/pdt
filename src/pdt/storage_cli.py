"""CLI helpers behind `pdt storage`, called by every provider's storage command.

Each function takes a `pdt.utils.storage.Store` already scoped to one app.
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path, PurePosixPath

from pdt import config, console, runs_cli
from pdt.utils import storage

USAGE = ("usage: pdt storage <app> ls [path] [--recursive] [--json] "
         "| get <path> [dest] [--yes] [--open] | get --run <number> [dest] [--yes] [--open] "
         "| query <sql> | unlock [--yes] | destroy [--yes] | --open; "
         "add --local for the files of `pdt run` on this computer")
READ_USAGE = "usage: pdt storage <app> ls [path] [--recursive] [--json] | get <path> [dest]"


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


def get(store, path, dest: Path | None, assume_yes: bool = False, show: bool = False) -> int:
    fs = store.fs()
    if fs.isdir(path):
        folder = path.rstrip("/")
        files = folder_files(fs, folder)
        if not files:
            console.say(f"nothing under {console.value(folder)}")
            return 0
        target = dest or Path(PurePosixPath(folder).name)
        if not download(fs, files, target, folder, assume_yes):
            return 1
        console.done(f"saved {console.value(len(files))} file(s) of {console.value(folder)} to "
                     f"{console.value(target)}")
        return runs_cli.open_place(str(target.resolve())) if show else 0
    dest = dest or Path(Path(path).name)
    saved = dest / Path(path).name if dest.is_dir() else dest
    with console.waiting(f"downloading: {console.value(path)}"):
        fs.get(path, str(dest))
    console.done(f"saved {console.value(path)} to {console.value(dest)}")
    return runs_cli.open_place(str(saved.resolve())) if show else 0


def folder_files(fs, folder: str) -> list[tuple[str, PurePosixPath]]:
    """Each file under `folder` and its path inside it. The `_done` marker of a run, and a
    name that leads outside the folder, stay out."""
    files = []
    for name in sorted(fs.find(folder)):
        if not name.startswith(folder + "/"):
            continue
        relative = PurePosixPath(name[len(folder) + 1:])
        if ".." in relative.parts or relative.name == storage.DONE:
            continue
        files.append((name, relative))
    return files


def download(fs, files: list[tuple[str, PurePosixPath]], target: Path, what: str,
             assume_yes: bool) -> bool:
    from pdt.deploy import proceed

    if target.exists():
        console.warn(f"{console.value(target)} already exists. pdt replaces each file in it "
                     "that has the same name.")
        if not proceed(assume_yes):
            console.warn("Aborted; nothing was written.")
            return False
    with console.waiting(f"downloading: {console.value(len(files))} file(s) of "
                         f"{console.value(what)}"):
        for name, relative in files:
            destination = target.joinpath(*relative.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            fs.get(name, str(destination))
    return True


def run_folder(fs, run_id: str) -> str | None:
    try:
        entries = fs.ls("runs", detail=True)
    except FileNotFoundError:
        return None
    for entry in entries:
        name = entry["name"].rstrip("/")
        if entry.get("type") == "directory" and name.endswith(f"-{run_id}"):
            return name
    return None


def get_run(store, list_runs, app_name: str, number: int, dest: Path | None, assume_yes: bool,
            show: bool) -> int:
    with console.waiting(f"reading: the runs of {console.value(app_name)}"):
        found = runs_cli.numbered(list_runs())
    if not 1 <= number <= len(found):
        console.error(f"pdt runs {console.value(app_name)} knows {console.value(len(found))} runs; "
                      f"pick a number from 1 to {console.value(len(found))}")
        return 1
    run = found[number - 1]
    fs = store.fs()
    with console.waiting(f"reading: the output of run {console.value(number)}"):
        folder = run_folder(fs, run.id)
        files = folder_files(fs, folder) if folder else []
    console.field("Run", f"{number}, started {runs_cli.started_text(run)}, {run.status}")
    if not files:
        console.say(f"run {console.value(number)} of {console.value(app_name)} "
                    "left no output files")
        return 0
    console.field("Stored in", folder)
    target = dest or Path(PurePosixPath(folder).name)
    if not download(fs, files, target, folder, assume_yes):
        return 1
    console.done(f"saved {console.value(len(files))} file(s) of run {console.value(number)} to "
                 f"{console.value(target)}")
    if show:
        return runs_cli.open_place(str(target.resolve()))
    console.next_steps([(f"pdt logs {app_name} {number}", "show the log of this run")])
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
            return ls(store, remote, as_json, recursive=True)
        dest = Path(args[1] if len(args) > 1 else Path(remote).name)
        return get(store, remote, dest)
    except ModuleNotFoundError as e:
        console.error(f"missing {console.value(e.name or str(e))}; install "
                      f"{console.value('pdt-cli[apps]')} in this container to read cloud storage")
        return 1
    except FileNotFoundError:
        console.error(f"{console.value(remote)} was not found in {console.value(other)}'s storage")
        return 1


def run(store, app: dict, rest: list[str], assume_yes: bool, page: str = "",
        note: str = "", list_runs=None, local: bool = False) -> int:
    name = app["name"]
    if not app["storage"]:
        console.error(f"storage is turned off for {console.value(name)}; "
                      f"remove {console.value('storage: false')} from "
                      f"{console.value(f'{name}/{config.app_file(app['dir']).name}')}")
        return 1
    number = None
    if "--run" in rest:
        at = rest.index("--run")
        given = rest[at + 1] if at + 1 < len(rest) else ""
        if not given.isdigit():
            console.error(f"--run takes the number of a run, as {console.value(f'pdt runs {name}')} "
                          "numbers runs")
            return 1
        number = int(given)
        rest = rest[:at] + rest[at + 2:]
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
        "get": (1, lambda args: get(store, args[0], Path(args[1]) if len(args) > 1 else None,
                                    assume_yes, show)),
        "query": (1, lambda args: query(store, args[0])),
        "unlock": (0, lambda args: unlock(store, name, assume_yes)),
        "destroy": (0, lambda args: destroy(store, page if local else name, assume_yes)),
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
    if number is not None:
        if subcommand != "get" or len(args) > 1:
            console.error(console.escape(USAGE))
            return 1
        return get_run(store, list_runs, name, number, Path(args[0]) if args else None,
                       assume_yes, show)
    needed, handler = handlers[subcommand]
    if len(args) < needed:
        console.error(console.escape(USAGE))
        return 1
    code = handler(args)
    if code == 0 and not as_json and not show and subcommand in ("ls", "get"):
        where = ["--local"] if local else []
        console.say()
        if subcommand == "ls":
            console.next_steps([(runs_cli.command_text(["pdt", "storage", name, *where, "--open"]),
                                 "open the storage in the cloud console" if page.startswith("https://")
                                 else "open the storage folder")])
        else:
            console.next_steps([(runs_cli.command_text(["pdt", "storage", name, "get", *args, *where,
                                                        "--open"]),
                                 "save the file again and open it")])
    return code
