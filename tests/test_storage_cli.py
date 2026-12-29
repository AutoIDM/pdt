import json
import shlex
import sys
from datetime import datetime, timezone

import pytest

from pdt import console, runs_cli, storage_cli
from pdt.utils.storage import Store


@pytest.fixture
def store(tmp_path):
    folder = tmp_path / "store" / "my-report"
    folder.mkdir(parents=True)
    (folder / "a.csv").write_text("a")
    return Store(folder.as_uri() + "/")


@pytest.fixture
def app():
    return {"name": "my-report", "storage": True}


def test_ls_recursive_lists_every_file_under_the_folder(store, app, capsys, tmp_path):
    nested = tmp_path / "store" / "my-report" / "runs" / "r1" / "more"
    nested.mkdir(parents=True)
    (nested / "b.txt").write_text("b")
    (nested.parent / "a.csv").write_text("a")
    assert storage_cli.run(store, app, ["ls", "runs/", "--recursive", "--json"], False) == 0
    entries = json.loads(capsys.readouterr().out)
    assert [entry["name"] for entry in entries] == ["runs/r1/a.csv", "runs/r1/more/b.txt"]
    assert all(entry["type"] == "file" for entry in entries)


@pytest.mark.parametrize("subcommand", [["get", "a.csv"], ["query", "select 1"], ["unlock"]])
def test_json_works_only_with_ls(store, app, capsys, subcommand):
    assert storage_cli.run(store, app, [*subcommand, "--json"], False) == 1
    captured = capsys.readouterr().out
    assert "--json works only with ls" in captured


@pytest.mark.parametrize("args", [[], ["get"]])
def test_no_subcommand_or_a_get_without_a_path_prints_the_usage(store, app, capsys, args):
    assert storage_cli.run(store, app, args, False) == 1
    assert storage_cli.USAGE in capsys.readouterr().out


def test_storage_turned_off_is_refused(store, tmp_path, capsys):
    app = {"name": "my-report", "storage": False, "dir": tmp_path / "my-report"}
    assert storage_cli.run(store, app, ["ls"], False) == 1
    out = capsys.readouterr().out
    assert "storage is turned off for my-report" in out
    assert "remove storage: false from my-report/pdt.yml" in out


def test_unlock_with_no_lock_says_so(store, app, capsys):
    assert storage_cli.run(store, app, ["unlock"], False) == 0
    assert "nothing to unlock" in capsys.readouterr().out


def test_unlock_asks_then_releases_the_lock(store, app, tmp_path, capsys, monkeypatch):
    store.pull("state/", tmp_path / "local")
    monkeypatch.setattr("pdt.deploy.confirm", lambda actions, assume_yes: True)
    assert storage_cli.run(store, app, ["unlock"], False) == 0
    out = capsys.readouterr().out
    assert "released the state lock of my-report" in out
    assert store.read_lock() is None


def test_unlock_refused_keeps_the_lock(store, app, tmp_path, capsys, monkeypatch):
    store.pull("state/", tmp_path / "local")
    seen = []
    monkeypatch.setattr("pdt.deploy.confirm", lambda actions, assume_yes: seen.append(actions) or False)
    assert storage_cli.run(store, app, ["unlock"], False) == 1
    assert store.read_lock() is not None
    assert any("release the state lock held by run" in line for line in seen[0])


@pytest.mark.parametrize(("subcommand", "yes"), [("unlock", "--yes"), ("destroy", "-y")])
def test_yes_after_the_separator_skips_the_question(store, app, tmp_path, monkeypatch, subcommand,
                                                    yes):
    store.pull("state/", tmp_path / "local")
    seen = []
    monkeypatch.setattr("pdt.deploy.confirm", lambda actions, assume_yes: seen.append(assume_yes))
    storage_cli.run(store, app, [subcommand, yes], False)
    assert seen == [True]


def test_ls_counts_the_files_and_bytes_under_each_folder(store, app, capsys, tmp_path):
    runs = tmp_path / "store" / "my-report" / "runs"
    (runs / "r1" / "more").mkdir(parents=True)
    (runs / "r1" / "a.csv").write_text("abc")
    (runs / "r1" / "more" / "b.txt").write_text("de")
    (runs / "r2").mkdir()
    (runs / "r2" / "c.txt").write_text("f")
    (runs / "empty").mkdir()
    assert storage_cli.run(store, app, ["ls", "--json"], False) == 0
    entries = json.loads(capsys.readouterr().out)
    assert [(entry["name"], entry["files"], entry["size"]) for entry in entries] == [
        ("a.csv", 1, 1), ("runs", 3, 6)]
    assert storage_cli.run(store, app, ["ls", "runs/", "--json"], False) == 0
    entries = json.loads(capsys.readouterr().out)
    assert [(entry["name"], entry["files"], entry["size"]) for entry in entries] == [
        ("runs/empty", 0, 0), ("runs/r1", 2, 5), ("runs/r2", 1, 1)]
    assert storage_cli.run(store, app, ["ls", "runs"], False) == 0
    out, err = capsys.readouterr()
    assert err == "reading: runs\n"
    lines = out.splitlines()
    assert lines[0].split() == ["Path", "Files", "Size"]
    assert lines[2].split() == ["runs/r1", "2", "5", "B"]


def test_size_prints_bytes_until_kb_and_so_on_up_to_tb():
    assert [console.size(count) for count in (0, 2048, 1536 * 1024, 3 * 1024 ** 3,
                                              5000 * 1024 ** 4)] == [
        "0 B", "2.0 KB", "1.5 MB", "3.0 GB", "5000.0 TB"]


def test_open_with_no_subcommand_opens_the_storage_page(store, app, monkeypatch):
    opened = []
    monkeypatch.setattr(storage_cli.runs_cli, "open_place",
                        lambda target, note="": opened.append(target) or 0)
    assert storage_cli.run(store, app, ["--open"], False, "https://console.example/bucket") == 0
    assert opened == ["https://console.example/bucket"]


@pytest.mark.parametrize(("page", "step"), [
    ("https://console.example/bucket",
     "pdt storage my-report --open  open the storage in the cloud console"),
    ("C:\\pdt\\storage", "pdt storage my-report --open  open the storage folder")])
def test_ls_ends_with_the_open_command(store, app, capsys, page, step):
    assert storage_cli.run(store, app, ["ls"], False, page) == 0
    assert capsys.readouterr().out.splitlines()[-2:] == ["Next steps:", f"  {step}"]


def test_get_suggests_the_command_that_opens_the_same_file(store, app, monkeypatch, capsys,
                                                           tmp_path):
    opened = []
    monkeypatch.setattr(storage_cli.runs_cli, "open_place",
                        lambda target, note="": opened.append(target) or 0)
    dest = tmp_path / "saved dir" / "a copy.csv"
    dest.parent.mkdir()
    assert storage_cli.run(store, app, ["get", "a.csv", str(dest)], False) == 0
    step = capsys.readouterr().out.split("Next steps:\n")[1].split("save the file")[0]
    command = shlex.split(step)
    assert command[:3] == ["pdt", "storage", "my-report"]
    assert storage_cli.run(store, app, command[3:], False) == 0
    assert opened == [str(dest)]


def test_open_with_another_subcommand_is_an_error(store, app, capsys):
    assert storage_cli.run(store, app, ["ls", "--open"], False) == 1
    assert "--open works only with get" in capsys.readouterr().out


def test_open_with_json_is_an_error(store, app, monkeypatch, capsys):
    monkeypatch.setattr(storage_cli.runs_cli, "open_place", lambda *args: pytest.fail("opened"))
    assert storage_cli.run(store, app, ["--open", "--json"], False, "https://console.example/b") == 1
    assert "--open does not print JSON; leave out --json" in capsys.readouterr().out


def test_ls_counts_a_subfolder_of_a_backslash_path(store, app, monkeypatch, capsys, tmp_path):
    nested = tmp_path / "store" / "my-report" / "runs" / "r1" / "more"
    nested.mkdir(parents=True)
    (nested / "b.txt").write_text("bb")
    fs = store.fs()
    monkeypatch.setattr(Store, "fs", lambda self: type("Windows", (), {
        "ls": lambda self, path, detail: fs.ls(path.replace("\\", "/"), detail=detail),
        "find": lambda self, path, detail: fs.find(path.replace("\\", "/"), detail=detail),
    })())
    assert storage_cli.run(store, app, ["ls", "runs\\r1", "--json"], False) == 0
    assert [(entry["files"], entry["size"]) for entry in json.loads(capsys.readouterr().out)] == [
        (1, 2)]


def test_get_open_into_a_folder_opens_the_saved_file(store, app, monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(storage_cli.runs_cli, "open_place",
                        lambda target, note="": opened.append(target) or 0)
    folder = tmp_path / "downloads"
    folder.mkdir()
    assert storage_cli.run(store, app, ["get", "a.csv", str(folder), "--open"], False) == 0
    assert opened == [str((folder / "a.csv").resolve())]
    assert (folder / "a.csv").read_text() == "a"


def test_destroy_reads_inside_a_wait_that_ends_before_the_question(store, app, monkeypatch,
                                                                   waits):
    fs = store.fs()
    seen = []
    monkeypatch.setattr(Store, "fs", lambda self: type("Fs", (), {
        "find": lambda self, path: seen.append(("find", list(waits))) or fs.find(path)})())
    monkeypatch.setattr("pdt.deploy.confirm",
                        lambda actions, assume_yes: seen.append(("confirm", list(waits))) or False)
    assert storage_cli.run(store, app, ["destroy"], False) == 1
    assert seen == [("find", ["reading: objects under [bold not dim]my-report/[/]"]),
                    ("confirm", [])]


RUN_FOLDER = "runs/20261105T182955Z-run1"


@pytest.fixture
def run_output(tmp_path):
    folder = tmp_path / "store" / "my-report" / RUN_FOLDER
    (folder / "output").mkdir(parents=True)
    (folder / "_done").write_text("")
    (folder / "accounts.csv").write_text("a")
    (folder / "output" / "_done").write_text("")
    (folder / "output" / "summary.txt").write_text("s")
    return folder


def two_runs():
    started = datetime(2026, 11, 5, 18, 29, 55, tzinfo=timezone.utc)
    return [runs_cli.Run("run2", started, None, "running"),
            runs_cli.Run("run1", started, started, "succeeded", 0)]


def saved(folder):
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*")
                  if path.is_file())


def test_get_run_saves_the_run_folder_without_its_done_markers(store, app, run_output, tmp_path,
                                                                monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert storage_cli.run(store, app, ["get", "--run", "2"], False, list_runs=two_runs) == 0
    target = tmp_path / "20261105T182955Z-run1"
    assert saved(target) == ["accounts.csv", "output/summary.txt"]
    out = capsys.readouterr().out
    assert f"Stored in: {RUN_FOLDER}" in out
    assert "saved 2 file(s) of run 2 to 20261105T182955Z-run1" in out
    assert "pdt logs my-report 2" in out


def test_get_run_with_no_output_says_so(store, app, capsys):
    assert storage_cli.run(store, app, ["get", "--run", "1"], False, list_runs=two_runs) == 0
    assert "run 1 of my-report left no output files" in capsys.readouterr().out


def test_get_run_refuses_a_number_past_the_last_run(store, app, capsys):
    assert storage_cli.run(store, app, ["get", "--run", "3"], False, list_runs=two_runs) == 1
    assert "pick a number from 1 to 2" in capsys.readouterr().out


@pytest.mark.parametrize("rest", [["get", "--run"], ["get", "--run", "x"], ["ls", "--run", "1"],
                                  ["get", "--run", "1", "a", "b"]])
def test_get_run_needs_a_number_and_get(store, app, rest):
    assert storage_cli.run(store, app, rest, False, list_runs=two_runs) == 1


def test_get_run_into_an_existing_folder_needs_yes(store, app, run_output, tmp_path, monkeypatch,
                                                   capsys):
    target = tmp_path / "out"
    target.mkdir()
    monkeypatch.setattr("pdt.deploy.can_prompt", lambda interactive: False)
    assert storage_cli.run(store, app, ["get", "--run", "2", str(target)], False,
                           list_runs=two_runs) == 1
    assert saved(target) == []
    assert "already exists" in capsys.readouterr().out
    assert storage_cli.run(store, app, ["get", "--run", "2", str(target), "--yes"], False,
                           list_runs=two_runs) == 0
    assert saved(target) == ["accounts.csv", "output/summary.txt"]


def test_get_of_a_folder_saves_every_file_under_it(store, app, run_output, tmp_path):
    target = tmp_path / "out"
    assert storage_cli.run(store, app, ["get", RUN_FOLDER + "/", str(target)], False) == 0
    assert saved(target) == ["accounts.csv", "output/summary.txt"]


def test_folder_files_leaves_out_names_outside_the_folder():
    fs = type("Fs", (), {"find": lambda self, path: [
        "runs/r1/a.csv", "runs/r1/../secret.txt", "runs/r10/b.csv", "elsewhere/c.csv"]})()
    assert [name for name, _ in storage_cli.folder_files(fs, "runs/r1")] == ["runs/r1/a.csv"]


def test_query_reads_the_matching_objects_inside_a_wait(store, app, monkeypatch, waits):
    monkeypatch.setitem(sys.modules, "duckdb", type(sys)("duckdb"))
    seen = []
    monkeypatch.setattr(Store, "fs", lambda self: type("Fs", (), {
        "glob": lambda self, pattern: seen.append(list(waits)) or []})())
    assert storage_cli.run(store, app, ["query", "select * from 'none.csv'"], False) == 1
    assert seen == [["reading: objects that match [bold not dim]none.csv[/]"]]
