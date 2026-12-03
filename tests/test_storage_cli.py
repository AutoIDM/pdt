import io
import json
import sys

import pytest

from pdt import console, storage_cli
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


def test_ls_lists_the_folder(store, app, capsys):
    assert storage_cli.run(store, app, ["ls"], False) == 0
    assert "a.csv" in capsys.readouterr().out


def test_ls_json_lists_each_entry_with_its_type(store, app, capsys):
    assert storage_cli.run(store, app, ["ls", "--json"], False) == 0
    entries = json.loads(capsys.readouterr().out)
    assert [(entry["name"], entry["type"]) for entry in entries] == [("a.csv", "file")]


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


def test_no_subcommand_prints_the_usage(store, app, capsys):
    assert storage_cli.run(store, app, [], False) == 1
    assert storage_cli.USAGE in capsys.readouterr().out


def test_get_without_a_path_prints_the_usage(store, app, capsys):
    assert storage_cli.run(store, app, ["get"], False) == 1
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


@pytest.mark.parametrize("subcommand", [["unlock"], ["destroy"], ["put", "b.txt"]])
@pytest.mark.parametrize("yes", ["--yes", "-y"])
def test_yes_after_the_separator_skips_the_question(store, app, tmp_path, monkeypatch, subcommand,
                                                    yes):
    store.pull("state/", tmp_path / "local")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "b.txt").write_text("b")
    seen = []
    monkeypatch.setattr("pdt.deploy.confirm", lambda actions, assume_yes: seen.append(assume_yes))
    storage_cli.run(store, app, [*subcommand, yes], False)
    assert seen == [True]


def test_put_dash_writes_stdin_to_the_path(store, app, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"hello\n")))
    assert storage_cli.run(store, app, ["put", "state/token.txt", "-", "--yes"], False) == 0
    assert (tmp_path / "store" / "my-report" / "state" / "token.txt").read_bytes() == b"hello\n"
    assert "saved stdin to state/token.txt" in capsys.readouterr().out


def test_put_without_a_source_reads_the_local_file_named_like_the_path(store, app, tmp_path,
                                                                       monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "token.txt").write_text("local")
    assert storage_cli.run(store, app, ["put", "state/token.txt", "--yes"], False) == 0
    assert (tmp_path / "store" / "my-report" / "state" / "token.txt").read_text() == "local"
    assert "saved token.txt to state/token.txt" in capsys.readouterr().out


def test_put_declined_writes_nothing(store, app, tmp_path, monkeypatch):
    (tmp_path / "b.txt").write_text("b")
    monkeypatch.setattr("pdt.deploy.confirm", lambda actions, assume_yes: False)
    assert storage_cli.run(store, app, ["put", "b.txt", str(tmp_path / "b.txt")], False) == 1
    assert not (tmp_path / "store" / "my-report" / "b.txt").exists()


def test_put_to_an_app_that_is_not_deployed_notes_it_and_writes_nothing(app, tmp_path, capsys):
    (tmp_path / "b.txt").write_text("b")
    store = Store((tmp_path / "missing" / "my-report").as_uri() + "/")
    assert storage_cli.run(store, app, ["put", "b.txt", str(tmp_path / "b.txt"), "--yes"],
                           False) == 0
    assert "my-report is not deployed, so there is no storage to write to" in capsys.readouterr().out
    assert not (tmp_path / "missing").exists()


def test_put_refused_by_the_store_is_an_error(store, app, tmp_path, monkeypatch, capsys):
    (tmp_path / "b.txt").write_text("b")

    def refuse(self, path, data):
        raise PermissionError("AccessDenied")

    monkeypatch.setattr("pdt.utils.storage.Local.put", refuse)
    assert storage_cli.run(store, app, ["put", "b.txt", str(tmp_path / "b.txt"), "--yes"],
                           False) == 1
    assert ("pdt could not write b.txt to the storage of my-report: AccessDenied"
            in capsys.readouterr().out)
