import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import add_app
from pdt.utils import storage
from pdt.utils.storage import LOCK, Lease, Store, StorageConflict, StorageLocked, root


@pytest.fixture
def store(tmp_path):
    folder = tmp_path / "store" / "my-report"
    folder.mkdir(parents=True)
    return Store(folder.as_uri() + "/")


def write(store, path, text):
    file = store.backend().folder / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    return file


def test_pull_then_push_round_trip(store, tmp_path):
    write(store, "state/meltano.db", "v1")
    local = tmp_path / "local"
    lease = store.pull("state/", local)
    assert (local / "meltano.db").read_text() == "v1"
    assert set(lease.versions) == {"state/meltano.db"}
    (local / "meltano.db").write_text("v2")
    (local / "new.txt").write_text("hello")
    store.push(local, "state/", lease)
    assert store.open("state/meltano.db").read() == b"v2"
    assert store.open("state/new.txt").read() == b"hello"
    assert LOCK not in store.ls("state")


def test_a_second_pull_within_the_ttl_is_refused(store, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "RUN_ID", "run1")
    store.pull("state/", tmp_path / "a")
    monkeypatch.setattr(storage, "RUN_ID", "run2")
    monkeypatch.chdir(store.backend().folder)
    with pytest.raises(StorageLocked) as caught:
        store.pull("state/", tmp_path / "b")
    assert "another run of my-report started at" in str(caught.value)


def test_a_stale_lock_is_taken_over(store, tmp_path, monkeypatch):
    stale = datetime.now(timezone.utc) - timedelta(hours=1)
    write(store, LOCK, json.dumps({"run": "old", "started": stale.isoformat()}))
    monkeypatch.setattr(storage, "RUN_ID", "run2")
    lease = store.pull("state/", tmp_path / "a")
    assert lease.lock["run"] == "run2"
    assert json.loads(store.open(LOCK).read())["run"] == "run2"


def test_push_refuses_a_file_changed_after_the_pull(store, tmp_path):
    write(store, "state/meltano.db", "v1")
    local = tmp_path / "local"
    lease = store.pull("state/", local)
    write(store, "state/meltano.db", "someone else")
    with pytest.raises(StorageConflict) as caught:
        store.push(local, "state/", lease)
    assert "state/meltano.db" in str(caught.value)


def test_push_refuses_a_change_that_kept_the_modification_time(store, tmp_path):
    remote = write(store, "state/meltano.db", "v1")
    stamp = remote.stat().st_mtime_ns
    lease = store.pull("state/", tmp_path / "local")
    remote.write_text("someone else")
    os.utime(remote, ns=(stamp, stamp))
    with pytest.raises(StorageConflict):
        store.push(tmp_path / "local", "state/", lease)


def test_done_is_written_last(store, tmp_path, monkeypatch):
    local = tmp_path / "artifacts"
    local.mkdir()
    (local / "b.csv").write_text("b")
    (local / "a.csv").write_text("a")
    order = []
    monkeypatch.setattr(storage.Local, "put", lambda self, path, data: order.append(path))
    store.push(local, "runs/20260101T000000Z-abc/")
    assert order[-1] == "runs/20260101T000000Z-abc/_done"
    assert len(order) == 3


def test_pull_does_not_copy_the_lock(store, tmp_path):
    write(store, "state/x", "x")
    store.pull("state/", tmp_path / "local")
    assert sorted(p.name for p in (tmp_path / "local").iterdir()) == ["x"]


def test_root_falls_back_to_the_project_storage_folder(project, monkeypatch):
    app = add_app(project, "my-report")
    monkeypatch.chdir(app)
    monkeypatch.delenv("PDT_STORAGE_URL", raising=False)
    assert root() == (project / ".pdt" / "storage" / "my-report").as_uri() + "/"
    monkeypatch.setenv("PDT_STORAGE_URL", "s3://pdt-data-abc/my-report/")
    assert root() == "s3://pdt-data-abc/my-report/"


@pytest.fixture
def report(project, monkeypatch):
    monkeypatch.chdir(add_app(project, "report", "storage:\n  read: [client1]\n"))
    monkeypatch.delenv("PDT_STORAGE_URL", raising=False)
    return project


def test_another_apps_folder_is_the_one_next_to_this_apps_folder(report, monkeypatch):
    project = report
    assert root("client1") == (project / ".pdt" / "storage" / "client1").as_uri() + "/"
    monkeypatch.setenv("PDT_STORAGE_URL", "abfs://pdt-data-abc@pdtdataabc.dfs.core.windows.net/report/")
    assert root("client1") == "abfs://pdt-data-abc@pdtdataabc.dfs.core.windows.net/client1/"


@pytest.mark.parametrize("name", ["client2", "../..", "", "report"])
def test_a_name_the_read_list_does_not_hold_is_refused(report, monkeypatch, name):
    with pytest.raises(ValueError) as caught:
        storage.store(app=name)
    assert str(caught.value) == (f"{name!r} is not in the storage: read: list of "
                                 "report/pdt.yml; add it there to read its folder")
    monkeypatch.setenv("PDT_STORAGE_URL", "abfs://pdt-data-abc@pdtdataabc.dfs.core.windows.net/report/")
    with pytest.raises(ValueError):
        root(name)


@pytest.mark.parametrize("storage_key", ["", "storage:\n  read: []\n", "storage: false\n"])
def test_an_app_with_no_read_list_opens_no_other_folder(project, monkeypatch, storage_key):
    monkeypatch.chdir(add_app(project, "report", "schedule: daily\n" + storage_key))
    with pytest.raises(ValueError):
        storage.store(app="client1")


def test_another_apps_folder_can_be_read(report):
    project = report
    folder = project / ".pdt" / "storage" / "client1"
    (folder / "runs").mkdir(parents=True)
    (folder / "runs" / "data.csv").write_bytes(b"a,b\n")
    other = storage.store(app="client1")
    assert other.open("runs/data.csv", "rb").read() == b"a,b\n"
    assert other.fs().cat_file("runs/data.csv") == b"a,b\n"
    assert [Path(path).name for path in other.ls("runs")] == ["data.csv"]


def test_another_apps_folder_refuses_a_write(report, tmp_path):
    project = report
    other = storage.store(app="client1")
    with pytest.raises(PermissionError) as caught:
        other.open("data.csv", "wb")
    assert "opened read-only" in str(caught.value)
    for mode in ("w", "r+", "r+b", "a", "ab", "x", "xb"):
        with pytest.raises(PermissionError):
            other.open("data.csv", mode)
    with pytest.raises(PermissionError):
        other.abort(Lease({}, {}))
    with pytest.raises(PermissionError):
        with other.sync(tmp_path / "run"):
            pass
    with pytest.raises(PermissionError):
        other.push(tmp_path, "runs/x/")
    with pytest.raises(PermissionError):
        other.pull("state/", tmp_path / "state")
    with pytest.raises(PermissionError):
        other.unlock()
    assert not (project / ".pdt" / "storage" / "client1").exists()
    assert storage.store().read_only is False


def test_pull_creates_the_local_folder_on_the_first_run(store, tmp_path):
    lease = store.pull("state/", tmp_path / "fresh")
    assert (tmp_path / "fresh").is_dir()
    assert lease.versions == {}


def test_held_lock_returns_only_a_fresh_lock(store):
    assert store.held_lock() is None
    started = datetime.now(timezone.utc) - timedelta(minutes=5)
    write(store, LOCK, json.dumps({"run": "abc", "started": started.isoformat()}))
    assert store.held_lock()["run"] == "abc"
    stale = datetime.now(timezone.utc) - timedelta(hours=1)
    write(store, LOCK, json.dumps({"run": "old", "started": stale.isoformat()}))
    assert store.held_lock() is None
    write(store, LOCK, "not json")
    assert store.held_lock() is None


def test_usage_counts_files_and_bytes(store):
    assert store.usage() == (0, 0)
    write(store, "runs/a/report.csv", "abc")
    write(store, "state/count.txt", "12")
    assert store.usage() == (2, 5)


def test_a_folder_with_spaces_is_not_percent_encoded(tmp_path):
    folder = tmp_path / "OneDrive - Contoso" / "project" / "my-report"
    folder.mkdir(parents=True)
    store = Store(folder.as_uri() + "/")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "report.csv").write_text("a\n")
    store.push(tmp_path / "out", "runs/first-abc/")
    assert (folder / "runs" / "first-abc" / "report.csv").read_text() == "a\n"
    assert store.ls("runs/first-abc") != []
    assert not any("%20" in path.name for path in tmp_path.rglob("*"))


def test_gcs_filesystem_does_not_read_the_bucket_layout():
    extended = pytest.importorskip("gcsfs.extended_gcsfs")
    fs = storage.GCS("gs://pdt-data-x/my-report/", "anon").filesystem()
    assert not isinstance(fs, extended.ExtendedGcsFileSystem)


def test_abort_leaves_a_lock_another_run_took_over(store, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "RUN_ID", "run1")
    lease = store.pull("state/", tmp_path / "a")
    monkeypatch.setattr(storage, "RUN_ID", "run2")
    store.pull("state/", tmp_path / "b", lock_ttl=timedelta(0))
    store.abort(lease)
    assert json.loads(store.open(LOCK).read())["run"] == "run2"


def test_push_leaves_a_lock_another_run_took_over(store, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "RUN_ID", "run1")
    lease = store.pull("state/", tmp_path / "a")
    monkeypatch.setattr(storage, "RUN_ID", "run2")
    store.pull("state/", tmp_path / "b", lock_ttl=timedelta(0))
    store.push(tmp_path / "a", "state/", lease)
    assert json.loads(store.open(LOCK).read())["run"] == "run2"


def test_a_lock_from_the_same_run_id_is_taken_over_at_once(store, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "RUN_ID", "retry")
    store.pull("state/", tmp_path / "a")
    lease = store.pull("state/", tmp_path / "b")
    assert lease.lock["run"] == "retry"


def test_a_lock_from_a_dead_process_on_this_machine_is_taken_over(store, tmp_path, monkeypatch):
    fresh = datetime.now(timezone.utc).isoformat()
    write(store, LOCK, json.dumps({"run": "old", "host": storage.HOST, "boot": storage.BOOT_ID,
                                   "pid": 4_000_000, "started": fresh}))
    monkeypatch.setattr(storage, "_process_alive", lambda pid: False)
    monkeypatch.setattr(storage, "RUN_ID", "run2")
    lease = store.pull("state/", tmp_path / "a")
    assert lease.lock["run"] == "run2"


def test_a_lock_from_a_live_process_on_this_machine_is_refused(store, tmp_path, monkeypatch):
    fresh = datetime.now(timezone.utc).isoformat()
    write(store, LOCK, json.dumps({"run": "old", "host": storage.HOST, "boot": storage.BOOT_ID,
                                   "pid": os.getpid(), "started": fresh}))
    monkeypatch.setattr(storage, "RUN_ID", "run2")
    monkeypatch.chdir(store.backend().folder)
    with pytest.raises(StorageLocked) as caught:
        store.pull("state/", tmp_path / "a")
    assert f"on {storage.HOST}" in str(caught.value)
    assert "pdt storage my-report unlock" in str(caught.value)


def test_a_lock_from_another_machine_is_refused_even_when_the_pid_is_dead(
        store, tmp_path, monkeypatch):
    fresh = datetime.now(timezone.utc).isoformat()
    write(store, LOCK, json.dumps({"run": "old", "host": "elsewhere", "boot": "",
                                   "pid": 4_000_000, "started": fresh}))
    monkeypatch.setattr(storage, "_process_alive", lambda pid: False)
    with pytest.raises(StorageLocked):
        store.pull("state/", tmp_path / "a")


def test_a_lock_with_no_machine_details_is_refused_until_the_ttl(store, tmp_path, monkeypatch):
    fresh = datetime.now(timezone.utc).isoformat()
    write(store, LOCK, json.dumps({"run": "old", "started": fresh}))
    monkeypatch.setattr(storage, "RUN_ID", "run2")
    with pytest.raises(StorageLocked):
        store.pull("state/", tmp_path / "a")


def test_process_alive_sees_this_process_and_not_a_missing_one():
    assert storage._process_alive(os.getpid())
    assert not storage._process_alive(4_000_000)


def test_pull_releases_the_lock_when_the_download_fails(store, tmp_path, monkeypatch):
    write(store, "state/x", "x")
    monkeypatch.setattr("fsspec.implementations.dirfs.DirFileSystem.get_file",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("network")))
    with pytest.raises(OSError):
        store.pull("state/", tmp_path / "a")
    assert LOCK not in store.ls("state")


def test_unlock_removes_any_lock(store):
    store.unlock()
    write(store, LOCK, json.dumps({"run": "old", "started": "2020-01-01T00:00:00+00:00"}))
    store.unlock()
    assert LOCK not in store.ls("state")


def test_sync_pushes_output_and_state_and_releases_the_lock(store, tmp_path, monkeypatch):
    write(store, "state/count.txt", "1")
    monkeypatch.setattr(storage, "RUN_ID", "run1")
    with store.sync(tmp_path / "run") as run:
        assert run.store is store
        assert (run.state / "count.txt").read_text() == "1"
        assert run.output.is_dir()
        assert run.folder.startswith("runs/") and run.folder.endswith("-run1/")
        (run.state / "count.txt").write_text("2")
        (run.output / "report.csv").write_bytes(b"a,b\n")
        assert LOCK in store.ls("state")
    assert store.open("state/count.txt").read() == b"2"
    assert store.open(run.folder + "report.csv").read() == b"a,b\n"
    assert store.open(run.folder + storage.DONE).read() == b""
    assert LOCK not in store.ls("state")


def test_sync_on_error_keeps_state_saves_output_and_releases_the_lock(store, tmp_path):
    write(store, "state/count.txt", "1")
    with pytest.raises(RuntimeError, match="boom"):
        with store.sync(tmp_path / "run") as run:
            (run.state / "count.txt").write_text("2")
            (run.output / "partial.csv").write_bytes(b"a\n")
            raise RuntimeError("boom")
    assert store.open("state/count.txt").read() == b"1"
    assert store.open(run.folder + "partial.csv").read() == b"a\n"
    assert LOCK not in store.ls("state")


def test_sync_releases_the_lock_on_keyboard_interrupt(store, tmp_path):
    with pytest.raises(KeyboardInterrupt):
        with store.sync(tmp_path / "run"):
            raise KeyboardInterrupt
    assert LOCK not in store.ls("state")


def test_sync_with_no_output_creates_no_run_folder(store, tmp_path):
    with store.sync(tmp_path / "run"):
        pass
    assert not store.fs().exists("runs")


def test_sync_defaults_to_a_run_folder_under_dot_pdt(project, monkeypatch):
    app = add_app(project, "my-report")
    monkeypatch.chdir(app)
    monkeypatch.delenv("PDT_STORAGE_URL", raising=False)
    monkeypatch.setattr(storage, "RUN_ID", "run1")
    with storage.sync() as run:
        assert run.state == app / ".pdt" / "runs" / "run1" / "state"
        assert run.store.url == root()
    assert (app / ".pdt" / "runs" / "run1" / "output").is_dir()


def test_sync_can_push_state_on_error(store, tmp_path):
    write(store, "state/token.enc", "old")
    with pytest.raises(RuntimeError):
        with store.sync(tmp_path / "run", push_state_on_error=True) as run:
            (run.state / "token.enc").write_text("rotated")
            raise RuntimeError("load failed")
    assert store.open("state/token.enc").read() == b"rotated"
    assert LOCK not in store.ls("state")


def test_sync_releases_the_lock_when_the_final_push_fails(store, tmp_path):
    write(store, "state/count.txt", "1")
    with pytest.raises(StorageConflict):
        with store.sync(tmp_path / "run") as run:
            write(store, "state/count.txt", "someone else")
            (run.state / "count.txt").write_text("2")
    assert LOCK not in store.ls("state")
    assert store.open("state/count.txt").read() == b"someone else"


def test_the_cloud_names_the_run(monkeypatch):
    for name in ("CLOUD_RUN_EXECUTION", "CONTAINER_APP_JOB_EXECUTION_NAME",
                 "AWS_BATCH_JOB_ID"):
        monkeypatch.delenv(name, raising=False)
    assert storage.cloud_run_id() == ""
    monkeypatch.setenv("AWS_BATCH_JOB_ID", "6c3f2b1a-0000-4c2e-9a7d-000000000001")
    assert storage.cloud_run_id() == "6c3f2b1a-0000-4c2e-9a7d-000000000001"
    monkeypatch.setenv("CONTAINER_APP_JOB_EXECUTION_NAME", "pdt-my-report-abc12")
    assert storage.cloud_run_id() == "pdt-my-report-abc12"
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "pdt-my-report-xyz")
    assert storage.cloud_run_id() == "pdt-my-report-xyz"


class AzureRefusal(Exception):
    """The attributes of azure.core's HttpResponseError for a role that Azure has not applied."""
    status_code = 403
    error_code = "AuthorizationPermissionMismatch"


class GoogleForbidden(Exception):
    code = 403


def aws_access_denied():
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")


def refusing(store, monkeypatch, error, times):
    calls = []
    real = type(store.backend()).create_if_absent

    def create_if_absent(backend, path, data):
        calls.append(path)
        if len(calls) <= times:
            raise error
        return real(backend, path, data)

    monkeypatch.setattr(type(store.backend()), "create_if_absent", create_if_absent)
    monkeypatch.setattr(storage.time, "sleep", lambda seconds: None)
    return calls


@pytest.mark.parametrize("error", [AzureRefusal(), GoogleForbidden(), aws_access_denied(),
                                   PermissionError("wrapped")], ids=["azure", "google", "aws",
                                                                     "fsspec"])
def test_the_first_pull_after_a_deploy_waits_until_the_store_grants_access(
        store, tmp_path, monkeypatch, capsys, error):
    if isinstance(error, PermissionError):
        error.__cause__ = AzureRefusal()
    write(store, "state/x", "x")
    calls = refusing(store, monkeypatch, error, times=2)
    lease = store.pull("state/", tmp_path / "local")
    assert (tmp_path / "local" / "x").read_text() == "x"
    assert len(calls) == 3 and lease.lock
    assert capsys.readouterr().err.count("storage access was refused") == 2


def test_a_refusal_that_lasts_past_the_wait_stops_the_run(store, tmp_path, monkeypatch):
    calls = refusing(store, monkeypatch, AzureRefusal(), times=1000)
    clock = iter(range(0, 100_000, 60))
    monkeypatch.setattr(storage.time, "monotonic", lambda: next(clock))
    with pytest.raises(AzureRefusal):
        store.pull("state/", tmp_path / "local")
    assert len(calls) == storage._ACCESS_WAIT.total_seconds() // 60


def test_web_apps_cap_the_access_wait_at_30_seconds(store, tmp_path, monkeypatch):
    monkeypatch.setenv("PDT_PORT", "8080")
    calls = refusing(store, monkeypatch, AzureRefusal(), times=1000)
    waits = []
    clock = [0.0]

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(storage.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(storage.time, "sleep", sleep)
    with pytest.raises(AzureRefusal):
        store.pull("state/", tmp_path / "local")
    assert waits == [5, 10, 15]
    assert len(calls) == 4


def test_push_also_waits_for_new_access(store, tmp_path, monkeypatch):
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "report.csv").write_text("a,b\n")
    calls = []
    real = type(store.backend()).put

    def put(backend, path, data):
        calls.append(path)
        if len(calls) == 1:
            raise AzureRefusal()
        return real(backend, path, data)

    monkeypatch.setattr(type(store.backend()), "put", put)
    monkeypatch.setattr(storage.time, "sleep", lambda seconds: None)
    store.push(out_dir, "runs/1/")
    assert len(calls) == 3  # report.csv (refused), report.csv (ok), _complete


def test_an_error_that_is_not_a_refusal_is_not_tried_again(store, tmp_path, monkeypatch):
    calls = refusing(store, monkeypatch, PermissionError("read-only"), times=1)
    with pytest.raises(PermissionError):
        store.pull("state/", tmp_path / "local")
    assert len(calls) == 1
