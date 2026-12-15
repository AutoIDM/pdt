"""Files that outlive a run: one folder per app in a store pdt created.

Used as a library (`from pdt.utils import storage`).

PDT_STORAGE_URL names the app folder (every deployed job, including a
Windows scheduled task, gets it set). Without it the folder is
<project>/.pdt/storage/<app>/, so `pdt run` on the user's own computer
behaves the same as a deployed job.

Inside the folder pdt reserves `runs/` and `state/`. `state/lock` is
the lock that pull takes and push or abort releases. A `runs/<time>-<id>/`
folder ends with the run's id: PDT_RUN_ID when set, else the id the cloud
gave the run (the one `pdt runs` lists), else a random one.

    from pdt.utils import storage
    with storage.sync() as run:
        ... read and write files under run.state, write results to run.output ...

sync pulls state/ under the lock, uploads run.output to this run's folder,
and pushes state/ back when the block ends without error. An exception
uploads run.output, releases the lock without touching state/, and
propagates. The same steps by hand:

    s = storage.store()
    lease = s.pull("state/", Path(".pdt-state"))
    try:
        ... work ...
    except BaseException:
        s.abort(lease)
        raise
    s.push(Path(".pdt-state"), "state/", lease)
    s.push(Path("artifacts"), s.run_folder() + "artifacts/")

A run that dies without releasing the lock blocks the next run until the
lock's TTL passes, unless the next run can tell the holder is gone: it
carries the same run id, or it started on this same machine and its
process no longer exists. `pdt storage <app> unlock` releases a lock by hand.

`storage.store(app="other")` opens the folder of another app of the project,
read-only: the folder next to this app's own. A deployed job can read it when
this app's pdt.yml names the other app under `storage: read:`.

An app that lists another app under `storage: read:` in its config reads
that app's files without a lock, one file at a time, only when the file
changed since the last copy:

    storage.read_only("vicinity-warehouse").fetch(
        "state/warehouse.duckdb", Path(".cache/warehouse.duckdb"))

Every write to a `file:` store lands through a temporary file and a rename,
so a reader never sees a half-written file.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cached_property
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

from pdt import config

LOCK = "state/lock"
DONE = "_done"
LOCK_TTL = timedelta(minutes=30)
# JSON {app name: folder url} of the other apps' storage this app may read (`storage.read` in
# its config). The deployed job and `pdt run` set it; `read_only(app)` reads it.
READ_URLS_ENV = "PDT_STORAGE_READ_URLS"
# A cloud applies the access that a deploy grants some minutes later, so the first run after a
# deploy can start before it: Azure role assignments take up to 10 minutes
# (https://learn.microsoft.com/azure/role-based-access-control/troubleshooting), Google Cloud
# IAM changes about 7 (https://cloud.google.com/iam/docs/access-change-propagation), and AWS IAM
# is eventually consistent (https://docs.aws.amazon.com/IAM/latest/UserGuide/troubleshoot_general.html).
_ACCESS_WAIT = timedelta(minutes=10)
_WEB_ACCESS_WAIT = timedelta(seconds=30)
_ACCESS_RETRY_BASE = 5
_ACCESS_RETRY_MAX = 30
_REFUSED_CODES = {"AuthorizationPermissionMismatch", "AuthorizationFailure", "AccessDenied"}


class StorageLocked(Exception):
    pass


class StorageConflict(Exception):
    pass


@dataclass(frozen=True)
class Lease:
    versions: dict[str, str]
    lock: dict


@dataclass(frozen=True)
class Run:
    """What `sync` hands the app: the local folders for this run, the remote
    folder its output lands in, and the store and lease behind them."""

    store: Store
    state: Path
    output: Path
    folder: str
    lease: Lease


def cloud_run_id() -> str:
    """The id the cloud gave this run, so a runs/ folder ends with the id `pdt runs` shows.

    Google Cloud, Azure, and AWS Batch each name the run in an env var.
    """
    for name in ("CLOUD_RUN_EXECUTION", "CONTAINER_APP_JOB_EXECUTION_NAME",
                 "AWS_BATCH_JOB_ID"):
        value = os.environ.get(name, "").strip()
        if value != "":
            return value
    return ""


RUN_ID = (os.environ.get("PDT_RUN_ID", "").strip() or cloud_run_id()
          or uuid.uuid4().hex[:8])
HOST = socket.gethostname()


def _boot_id() -> str:
    """Tells apart two machines that share a hostname, where the OS offers it."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


BOOT_ID = _boot_id()


def _process_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.GetLastError() == 5  # ERROR_ACCESS_DENIED: exists, not ours
        code = ctypes.c_ulong()
        try:
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def reclaimable(held: dict) -> bool:
    """Whether the run that wrote this lock body is known to be gone: it is
    this same run started again, or it ran on this machine and its process
    has ended."""
    if held.get("run") == RUN_ID:
        return True
    same_machine = held.get("host") == HOST and held.get("boot", "") == BOOT_ID
    pid = held.get("pid")
    return same_machine and isinstance(pid, int) and not _process_alive(pid)


def _access_refused(error: BaseException) -> bool:
    """Whether the store refused this identity (HTTP 403), in the form of any cloud SDK or of
    the fsspec error that wraps one."""
    while error is not None:
        response = getattr(error, "response", None)
        code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
        if (getattr(error, "error_code", None) in _REFUSED_CODES or code in _REFUSED_CODES
                or getattr(error, "status_code", None) == 403
                or getattr(error, "code", None) == 403):
            return True
        error = error.__cause__ or error.__context__
    return False


def _access_wait() -> timedelta:
    return _WEB_ACCESS_WAIT if os.environ.get("PDT_PORT") else _ACCESS_WAIT


def _until_access(action):
    """Run `action()`, retrying with backoff while the store refuses access."""
    give_up = time.monotonic() + _access_wait().total_seconds()
    delay = _ACCESS_RETRY_BASE
    while True:
        try:
            return action()
        except Exception as error:
            remaining = give_up - time.monotonic()
            if not _access_refused(error) or remaining <= 0:
                raise
            wait = min(delay, remaining)
            sys.stderr.write(
                "pdt: storage access was refused; new deploy permissions can take a few minutes "
                f"to apply — retrying in {round(wait)}s\n")
            sys.stderr.flush()
            time.sleep(wait)
            delay = min(delay * 2, _ACCESS_RETRY_MAX)


def root(app: str | None = None) -> str:
    if app is not None:
        own = config.running_app_dir().name
        if app not in config.storage_read(config.merged_app(own)):
            raise ValueError(f"{app!r} is not in the storage: read: list of "
                             f"{own}/{config.APP_FILE}; add it there to read its folder")
    url = os.environ.get("PDT_STORAGE_URL", "").strip()
    if url != "":
        if app is None:
            return url
        return url.rstrip("/").rsplit("/", 1)[0] + f"/{app}/"
    folder = config.find_project() / ".pdt" / "storage" / (app or config.running_app_dir().name)
    return folder.as_uri() + "/"


def store(credentials=None, app: str | None = None) -> Store:
    """This app's folder. With `app`, the folder of another app of the project,
    read-only; this app's pdt.yml names it under `storage: read:`."""
    return Store(root(app), credentials, read_only=app is not None)


def read_only(app_name: str, credentials=None) -> Store:
    """The store of another app that this app's config lists under `storage: read:`.

    A deployed app finds the folder in READ_URLS_ENV. Without that variable the
    folder is <project>/.pdt/storage/<app>/, the same place `pdt run` keeps it.
    """
    urls = json.loads(os.environ.get(READ_URLS_ENV, "").strip() or "{}")
    if urls and app_name not in urls:
        raise KeyError(f"this app may not read the storage of {app_name!r}; list it under "
                       f"storage: read: in the app's {config.APP_FILE} and deploy again")
    if app_name in urls:
        return Store(urls[app_name], credentials, read_only=True)
    return store(credentials, app=app_name)


def sync(local: Path | None = None, lock_ttl: timedelta = LOCK_TTL,
         push_state_on_error: bool = False):
    """`store().sync(...)`: the one call most apps need. See Store.sync."""
    return store().sync(local, lock_ttl, push_state_on_error)


class Backend:
    """Native calls of one URL scheme. The url is the app folder with a
    trailing slash; every path is relative to it."""

    def __init__(self, url: str, credentials):
        self.url = url
        self.credentials = credentials
        self.host, self.prefix = url.split("://", 1)[1].split("/", 1)

    def key(self, path: str) -> str:
        return self.prefix + path

    def filesystem(self):
        raise NotImplementedError

    def dirfs(self):
        """An fsspec filesystem whose paths are relative to the app folder."""
        from fsspec.implementations.dirfs import DirFileSystem
        fs = self.filesystem()
        return DirFileSystem(path=fs._strip_protocol(self.url).rstrip("/"), fs=fs)

    def create_if_absent(self, path: str, data: bytes) -> bool:
        try:
            self.put_if_version(path, data, None)
        except StorageConflict:
            return False
        return True

    def versions(self, prefix: str) -> dict[str, str]:
        raise NotImplementedError

    def put_if_version(self, path: str, data: bytes, version: str | None) -> None:
        raise NotImplementedError

    def put(self, path: str, data: bytes) -> None:
        """Write the file whatever is there."""
        self.dirfs().pipe_file(path, data)

    def delete(self, path: str) -> None:
        raise NotImplementedError

    def usage(self) -> tuple[int, int]:
        files = [entry for entry in self.dirfs().find("", detail=True).values()
                 if entry.get("type") == "file"]
        return len(files), sum(entry.get("size") or 0 for entry in files)


class Local(Backend):
    def __init__(self, url: str, credentials):
        super().__init__(url, credentials)
        self.folder = Path(url2pathname(urlparse(url).path))

    def filesystem(self):
        import fsspec
        return fsspec.filesystem("file", auto_mkdir=True)

    def dirfs(self):
        # fsspec keeps %20 in a file URI's path, so a space in a folder name
        # would become a new folder named with %20. Use the decoded path.
        from fsspec.implementations.dirfs import DirFileSystem
        return DirFileSystem(path=str(self.folder), fs=self.filesystem())

    def file(self, path: str) -> Path:
        return self.folder / path

    def create_if_absent(self, path: str, data: bytes) -> bool:
        self.file(path).parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.file(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return True

    def versions(self, prefix: str) -> dict[str, str]:
        out = {}
        for file in self.folder.rglob("*"):
            rel = file.relative_to(self.folder).as_posix()
            if file.is_file() and rel.startswith(prefix):
                out[rel] = hashlib.sha256(file.read_bytes()).hexdigest()
        return out

    def put_if_version(self, path: str, data: bytes, version: str | None) -> None:
        if version is None:
            if not self.create_if_absent(path, data):
                raise StorageConflict(f"{path} was created by another run")
            return
        file = self.file(path)
        if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != version:
            raise StorageConflict(f"{path} changed since it was pulled")
        self.put(path, data)

    def put(self, path: str, data: bytes) -> None:
        # A reader of this folder (another app's `fetch`) must never see a part of a file,
        # so the bytes land in a temporary file next to it, and a rename replaces it whole.
        file = self.file(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        temporary = file.with_name(f"{file.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            temporary.write_bytes(data)
            os.replace(temporary, file)
        finally:
            temporary.unlink(missing_ok=True)

    def delete(self, path: str) -> None:
        self.file(path).unlink(missing_ok=True)


class S3(Backend):
    @cached_property
    def client(self):
        import boto3
        return (self.credentials or boto3.Session()).client("s3")

    def filesystem(self):
        import fsspec
        options = {}
        if self.credentials is not None:
            creds = self.credentials.get_credentials().get_frozen_credentials()
            options = {"key": creds.access_key, "secret": creds.secret_key, "token": creds.token}
        return fsspec.filesystem("s3", **options)

    def versions(self, prefix: str) -> dict[str, str]:
        out = {}
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.host, Prefix=self.key(prefix))
        for page in pages:
            for obj in page.get("Contents", []):
                out[obj["Key"][len(self.prefix):]] = obj["ETag"]
        return out

    def put_if_version(self, path: str, data: bytes, version: str | None) -> None:
        from botocore.exceptions import ClientError
        condition = {"IfNoneMatch": "*"} if version is None else {"IfMatch": version}
        try:
            self.client.put_object(Bucket=self.host, Key=self.key(path), Body=data, **condition)
        except ClientError as e:
            if e.response["Error"]["Code"] in ("PreconditionFailed", "ConditionalRequestConflict"):
                raise StorageConflict(f"{path} changed since it was pulled")
            raise

    def delete(self, path: str) -> None:
        self.client.delete_object(Bucket=self.host, Key=self.key(path))


class GCS(Backend):
    @cached_property
    def bucket(self):
        from google.cloud import storage
        return storage.Client(credentials=self.credentials).bucket(self.host)

    def filesystem(self):
        # fsspec's "gs" is gcsfs's ExtendedGcsFileSystem, which asks for the bucket's
        # storage layout. That needs storage.objects.list on the whole bucket, and the
        # runner may list only its app folder.
        from gcsfs.core import GCSFileSystem
        return GCSFileSystem(token=self.credentials)

    def versions(self, prefix: str) -> dict[str, str]:
        blobs = self.bucket.list_blobs(prefix=self.key(prefix))
        return {blob.name[len(self.prefix):]: str(blob.generation) for blob in blobs}

    def put_if_version(self, path: str, data: bytes, version: str | None) -> None:
        from google.api_core.exceptions import PreconditionFailed
        generation = 0 if version is None else int(version)
        try:
            self.bucket.blob(self.key(path)).upload_from_string(
                data, if_generation_match=generation)
        except PreconditionFailed:
            raise StorageConflict(f"{path} changed since it was pulled")

    def delete(self, path: str) -> None:
        self.bucket.blob(self.key(path)).delete()


class Azure(Backend):
    def __init__(self, url: str, credentials):
        super().__init__(url, credentials)
        self.container, self.account_host = self.host.split("@", 1)

    @cached_property
    def credential(self):
        if self.credentials is not None:
            return self.credentials
        from azure.identity import DefaultAzureCredential
        return DefaultAzureCredential()

    @cached_property
    def client(self):
        from azure.storage.blob import BlobServiceClient
        account_url = "https://" + self.account_host.replace(".dfs.", ".blob.", 1)
        return BlobServiceClient(account_url, self.credential).get_container_client(self.container)

    def filesystem(self):
        import fsspec
        return fsspec.filesystem("abfs", account_name=self.account_host.split(".", 1)[0],
                                 credential=self.credential)

    def versions(self, prefix: str) -> dict[str, str]:
        blobs = self.client.list_blobs(name_starts_with=self.key(prefix))
        return {blob.name[len(self.prefix):]: blob.etag for blob in blobs}

    def put_if_version(self, path: str, data: bytes, version: str | None) -> None:
        from azure.core import MatchConditions
        from azure.core.exceptions import ResourceExistsError, ResourceModifiedError
        if version is None:
            condition = {"overwrite": False}
        else:
            condition = {"overwrite": True, "etag": version,
                         "match_condition": MatchConditions.IfNotModified}
        try:
            self.client.upload_blob(self.key(path), data, **condition)
        except (ResourceExistsError, ResourceModifiedError):
            raise StorageConflict(f"{path} changed since it was pulled")

    def delete(self, path: str) -> None:
        self.client.delete_blob(self.key(path))

    def usage(self) -> tuple[int, int]:
        """Count and sum blobs via the Blob REST API, fanning out across subfolders in parallel."""
        from urllib.parse import quote
        host = self.account_host.replace(".dfs.", ".blob.", 1)
        token = self.credential.get_token("https://storage.azure.com/.default").token
        headers = {"Authorization": f"Bearer {token}", "x-ms-version": "2020-10-02"}

        def list_page(conn: http.client.HTTPSConnection, prefix: str,
                      delimiter: str = "", marker: str = "") -> ET.Element:
            query = f"restype=container&comp=list&prefix={quote(prefix, safe='/')}&maxresults=5000"
            if delimiter:
                query += f"&delimiter={quote(delimiter, safe='')}"
            if marker:
                query += f"&marker={quote(marker, safe='')}"
            conn.request("GET", f"/{self.container}?{query}", headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}: {body.decode(errors='replace')}")
            return ET.fromstring(body)

        def page_totals(root: ET.Element) -> tuple[int, int]:
            count, size = 0, 0
            for blob in root.findall(".//Blob"):
                count += 1
                length = blob.find("Properties/Content-Length")
                if length is not None and length.text:
                    size += int(length.text)
            return count, size

        def list_flat(prefix: str) -> tuple[int, int]:
            conn = http.client.HTTPSConnection(host, timeout=30)
            count, size, marker = 0, 0, ""
            try:
                while True:
                    root = list_page(conn, prefix, marker=marker)
                    c, s = page_totals(root)
                    count += c
                    size += s
                    next_marker = root.find("NextMarker")
                    if next_marker is None or not next_marker.text:
                        return count, size
                    marker = next_marker.text
            finally:
                conn.close()

        def list_subtree(prefix: str) -> tuple[int, int]:
            conn = http.client.HTTPSConnection(host, timeout=30)
            try:
                root = list_page(conn, prefix, delimiter="/")
                next_marker = root.find("NextMarker")
                if next_marker is not None and next_marker.text:
                    return list_flat(prefix)
                count, size = page_totals(root)
                dirs = [node.text for node in root.findall(".//BlobPrefix/Name") if node.text]
            finally:
                conn.close()
            if not dirs:
                return count, size
            if len(dirs) <= 20:
                buckets = dirs
            else:
                max_len = max(len(d) for d in dirs)
                buckets = dirs
                for width in range(1, max_len - len(prefix) + 1):
                    buckets = sorted({d[:len(prefix) + width] for d in dirs})
                    if len(buckets) >= 12:
                        break
            with ThreadPoolExecutor(min(12, len(buckets))) as pool:
                for c, s in pool.map(list_flat, buckets):
                    count += c
                    size += s
            return count, size

        conn = http.client.HTTPSConnection(host, timeout=30)
        try:
            root = list_page(conn, self.prefix, delimiter="/")
            next_marker = root.find("NextMarker")
            if next_marker is not None and next_marker.text:
                return list_flat(self.prefix)
            count, size = page_totals(root)
            prefixes = [node.text for node in root.findall(".//BlobPrefix/Name") if node.text]
        finally:
            conn.close()
        if not prefixes:
            return count, size
        with ThreadPoolExecutor(min(12, len(prefixes))) as pool:
            for c, s in pool.map(list_subtree, prefixes):
                count += c
                size += s
        return count, size


BACKENDS: dict[str, type[Backend]] = {
    "file": Local,
    "s3": S3,
    "gs": GCS,
    "abfs": Azure,
}


@dataclass(frozen=True)
class Store:
    url: str
    credentials: object | None = None
    read_only: bool = False

    def backend(self) -> Backend:
        scheme = self.url.split("://", 1)[0]
        return BACKENDS[scheme](self.url, self.credentials)

    def fs(self):
        return self.backend().dirfs()

    def _refuse_write(self) -> None:
        if self.read_only:
            raise PermissionError(f"{self.url} is the folder of another app, opened read-only; "
                                  "write to this app's own folder with storage.store()")

    def open(self, path: str, mode: str = "rb"):
        if mode.strip("bt") != "r":
            self._refuse_write()
        return _until_access(lambda: self.fs().open(path, mode))

    def ls(self, path: str = "") -> list[str]:
        return _until_access(lambda: self.fs().ls(path, detail=False))

    def run_folder(self) -> str:
        return f"runs/{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{RUN_ID}/"

    def usage(self) -> tuple[int, int]:
        """Object count and total bytes under the app folder."""
        return self.backend().usage()

    def read_lock(self) -> dict | None:
        """The lock body as written, however old, or None when there is none."""
        try:
            with self.fs().open(LOCK, "rb") as f:
                held = json.loads(f.read())
            datetime.fromisoformat(held["started"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return held

    def held_lock(self, ttl: timedelta = LOCK_TTL) -> dict | None:
        """The lock body while a run younger than ttl still holds the state."""
        held = self.read_lock()
        if held is None:
            return None
        if datetime.now(timezone.utc) - datetime.fromisoformat(held["started"]) >= ttl:
            return None
        return held

    def unlock(self) -> None:
        """Release the state lock whoever holds it. For a person who knows the
        run is dead; a run releases its own lock with push or abort."""
        self._refuse_write()
        if self.read_lock() is not None:
            self.backend().delete(LOCK)

    def pull(self, remote: str, local: Path, lock_ttl: timedelta = LOCK_TTL) -> Lease:
        return _until_access(lambda: self._pull_once(remote, local, lock_ttl))

    def _pull_once(self, remote: str, local: Path, lock_ttl: timedelta) -> Lease:
        backend = self.backend()
        lock = self._take_lock(backend, lock_ttl) if remote.startswith("state") else {}
        try:
            versions = backend.versions(remote)
            versions.pop(LOCK, None)
            local.mkdir(parents=True, exist_ok=True)
            fs = backend.dirfs()
            for path in versions:
                target = local / path[len(remote):]
                target.parent.mkdir(parents=True, exist_ok=True)
                fs.get_file(path, str(target))
        except BaseException:
            self._release_lock(backend, Lease({}, lock))
            raise
        return Lease(versions, lock)

    def push(self, local: Path, remote: str, lease: Lease | None = None) -> None:
        self._refuse_write()
        backend = self.backend()
        files = [(remote + file.relative_to(local).as_posix(), file.read_bytes())
                 for file in sorted(local.rglob("*")) if file.is_file()]
        if remote.startswith("runs/"):
            files.append((remote + DONE, b""))
        for path, data in files:
            if lease is None:
                _until_access(lambda p=path, d=data: backend.put(p, d))
            else:
                _until_access(
                    lambda p=path, d=data: backend.put_if_version(p, d, lease.versions.get(p)))
        if lease is not None:
            self._release_lock(backend, lease)

    def fetch(self, remote: str, local: Path) -> Path | None:
        """Copy one remote file to `local` when it changed since the last copy; no lock.

        A sidecar `<local>.version` remembers the version copied. Returns `local`
        when the file is there afterwards, or None when the store has no such file.
        """
        backend = self.backend()
        version = _until_access(lambda: backend.versions(remote)).get(remote)
        if version is None:
            return local if local.is_file() else None
        marker = local.with_name(local.name + ".version")
        if local.is_file() and marker.is_file() and marker.read_text() == version:
            return local
        local.parent.mkdir(parents=True, exist_ok=True)
        temporary = local.with_name(f"{local.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            _until_access(lambda: backend.dirfs().get_file(remote, str(temporary)))
            os.replace(temporary, local)
        finally:
            temporary.unlink(missing_ok=True)
        marker.write_text(version)
        return local

    def abort(self, lease: Lease) -> None:
        """Give up a pull without pushing: release the lock and leave the
        remote files as they were."""
        self._refuse_write()
        self._release_lock(self.backend(), lease)

    @contextmanager
    def sync(self, local: Path | None = None, lock_ttl: timedelta = LOCK_TTL,
             push_state_on_error: bool = False):
        """Pull state/ into local/state under the lock and yield a Run.

        When the block ends, files under local/output go to this run's
        folder, then state/ goes back and the lock is released. When the
        block raises, output still goes up, the lock is released, and the
        exception propagates; state/ is left as it was, so the next run
        starts from the last good state. An app whose state is safe to
        keep at any point (a Meltano bookmark, a rotated OAuth token) sets
        push_state_on_error so a failed run keeps what it saved. local
        defaults to .pdt/runs/<run id>/ in the app folder, and is kept.
        """
        local = (Path(local) if local is not None
                 else config.running_app_dir() / ".pdt" / "runs" / RUN_ID)
        state, output = local / "state", local / "output"
        lease = self.pull("state/", state, lock_ttl)
        run = Run(self, state, output, self.run_folder(), lease)
        output.mkdir(parents=True, exist_ok=True)
        try:
            yield run
        except BaseException:
            self._end(run, push_state_on_error)
            raise
        self._end(run, True)

    def _end(self, run: Run, push_state: bool) -> None:
        """Upload the run's output, then push state/ or abort. The lock is
        released on every path, and a failed upload propagates."""
        try:
            if any(file.is_file() for file in run.output.rglob("*")):
                self.push(run.output, run.folder)
            if push_state:
                self.push(run.state, "state/", run.lease)
        except BaseException:
            self.abort(run.lease)
            raise
        if not push_state:
            self.abort(run.lease)

    def _take_lock(self, backend: Backend, ttl: timedelta) -> dict:
        self._refuse_write()
        lock = {"run": RUN_ID, "host": HOST, "boot": BOOT_ID, "pid": os.getpid(),
                "started": datetime.now(timezone.utc).isoformat()}
        data = json.dumps(lock).encode()
        if backend.create_if_absent(LOCK, data):
            return lock
        held = self.held_lock(ttl)
        if held is not None and not reclaimable(held):
            # The URL does not always end in the app name (Windows adds storage/).
            app = config.running_app_dir().name
            where = f" on {held['host']}" if held.get("host") else ""
            raise StorageLocked(
                f"another run of {app} started at {held['started']}{where} still holds "
                f"the state; if that run is dead, release it with: pdt storage {app} unlock")
        backend.put_if_version(LOCK, data, backend.versions(LOCK)[LOCK])
        return lock

    def _release_lock(self, backend: Backend, lease: Lease) -> None:
        """Delete the lock only while it is still the one this lease took. A
        lock another run took over after the TTL passed stays with that run."""
        if not lease.lock:
            return
        held = self.read_lock()
        if held is not None and (held.get("run"), held.get("started")) == (
                lease.lock["run"], lease.lock["started"]):
            backend.delete(LOCK)
