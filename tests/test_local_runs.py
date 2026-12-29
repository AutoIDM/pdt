import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import add_app
from pdt import cli, console, deploy, local_runs, local_storage, run_files, runs_cli
from pdt.runs_cli import Line, Run, RunHistory

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 9, 23, 10, 0, 0, tzinfo=timezone.utc)
DEPLOYED = Run("cloud-1", NOW - timedelta(hours=1), NOW, "succeeded", 0)
CLOUD = RunHistory(
    lambda: [DEPLOYED], lambda run, since: [Line(NOW, "", "from the cloud")],
    store="Cloud Logging", place=runs_cli.LogPlace(
        "Cloud log", "group", "Stream", lambda runs: [f"stream-{run.id}" for run in runs],
        lambda: "https://cloud", lambda item: f"https://cloud/{item}"))


def record(app, script):
    return local_runs.recorded(app, lambda popen: popen([sys.executable, "-c", script]).wait())


def messages(app, run):
    return [line.message for line in local_runs.history(app).read_lines(run, None)]


def old_log(app, started, run_id, text="2026-09-23T10:00:00.000Z hello\npdt: exit 0\n"):
    folder = local_runs.folder(app)
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"{started:{run_files.START_FORM}}-{run_id}.log"
    file.write_bytes(text.encode())
    return file


def last_json(capsys):
    return json.loads(capsys.readouterr().out.splitlines()[-1])


def test_a_run_keeps_what_the_app_and_pdt_print_and_its_exit_code(project, capfd):
    def run(popen):
        console.event("Run of report started")
        script = ("import sys; print('\\x1b[31mred\\x1b[0m'); print('10%\\r90%\\rdone'); print(); "
                  "print('\\u00e9 end', end=''); print('oops', file=sys.stderr); sys.exit(3)")
        return popen([sys.executable, "-X", "utf8", "-c", script]).wait()

    assert local_runs.recorded("report", run) == 3

    (found,) = local_runs.list_runs("report")
    assert (found.status, found.exit_code) == ("failed", 3)
    lines = messages("report", found)
    assert lines[0] == "[alert] Run of report started"
    assert [line for line in lines[1:] if line != "oops"] == ["red", "done", "", "\u00e9 end",
                                                              "pdt: exit 3"]
    assert "oops" in lines
    shown = capfd.readouterr()
    assert "\x1b[31mred\x1b[0m" in shown.out and "oops" in shown.err


@pytest.mark.skipif(os.name == "nt", reason="Windows gives the app a pipe")
def test_an_app_run_at_a_terminal_still_writes_to_one(project):
    import pty
    script = textwrap.dedent("""
        import sys
        from pdt import local_runs
        app = "import sys; print(sys.stdout.isatty(), sys.stderr.isatty())"
        local_runs.recorded("report", lambda popen: popen([sys.executable, "-c", app]).wait())
    """)
    terminal, end = pty.openpty()
    env = {**os.environ, "XDG_STATE_HOME": str(project / "state"), "PYTHONPATH": str(ROOT / "src")}
    subprocess.run([sys.executable, "-c", script], stdout=end, stderr=end, env=env, check=True)
    assert b"True True" in os.read(terminal, 1000)
    os.close(terminal)
    os.close(end)


def test_a_run_ends_when_a_process_it_left_behind_holds_its_output(project, monkeypatch):
    monkeypatch.setattr(local_runs, "DRAIN_SECONDS", 0.2)
    start = time.monotonic()
    script = ("import subprocess, sys; print('started', flush=True); "
              "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'])")
    assert record("report", script) == 0
    assert time.monotonic() - start < 6
    (found,) = local_runs.list_runs("report")
    assert messages("report", found) == ["started", "pdt: exit 0"]


def test_a_run_shows_as_running_until_it_ends(project):
    seen = []

    def run(popen):
        seen.extend(local_runs.list_runs("report"))
        return 0

    local_runs.recorded("report", run)
    assert [found.status for found in seen] == ["running"]
    assert [found.status for found in local_runs.list_runs("report")] == ["succeeded"]


def test_a_killed_run_is_failed(project):
    old_log("report", NOW, "dead", "2026-09-23T10:00:00.000Z hello\n")
    (found,) = local_runs.list_runs("report")
    assert (found.status, found.exit_code, found.ended) == ("failed", None, None)


def test_runs_shows_the_good_logs_beside_files_someone_changed(project, capsys):
    good = old_log("report", NOW, "good")
    old_log("report", NOW - timedelta(hours=1), "badtime",
            "2026-99-99T10:00:00.000Z hello\n2026-99-99T10:00:00.000Z pdt: exit 0\n")
    old_log("report", NOW - timedelta(hours=2), "empty", "")
    (good.parent / "notes.log").write_text("my notes")
    (good.parent / "20260923T110000Z-folder.log").mkdir()
    assert runs_cli.runs(CLOUD, "report", ["--include-local", "--json"]) == 0
    assert [(row["id"], row["status"]) for row in last_json(capsys)] == [
        ("good", "succeeded"), ("cloud-1", "succeeded"), ("badtime", "failed"), ("empty", "failed")]
    assert read_logs(["--id", "badtime"]) == 1
    assert "2026-99-99T10:00:00.000Z hello" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a file mode that refuses")
def test_runs_leaves_out_a_log_it_may_not_read_and_says_so(project, capsys):
    old_log("report", NOW, "good")
    old_log("report", NOW - timedelta(hours=2), "secret").chmod(0)
    assert runs_cli.runs(CLOUD, "report", ["--include-local"]) == 0
    out = capsys.readouterr().out
    assert "good" in out and "pdt leaves out a run whose log it cannot read" in out


def test_runs_shows_deployed_runs_when_the_logs_folder_is_not_a_folder(project, capsys):
    home = local_runs.folder("report")
    home.parent.mkdir(parents=True)
    home.write_text("")
    assert runs_cli.runs(CLOUD, "report", ["--include-local"]) == 0
    out = capsys.readouterr().out
    assert "cloud-1" in out and "pdt cannot read the logs folder" in out


def test_a_ctrl_c_ends_the_log_with_exit_130(project):
    def run(popen):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        local_runs.recorded("report", run)
    (found,) = local_runs.list_runs("report")
    assert found.exit_code == 130


def test_an_app_runs_when_its_log_cannot_be_written(project, monkeypatch, capsys):
    blocked = project / "file"
    blocked.write_text("")
    monkeypatch.setattr(local_runs, "logs_home", lambda: blocked)
    assert record("report", "raise SystemExit(4)") == 4
    assert "pdt cannot keep this run's log" in capsys.readouterr().out


def test_two_projects_with_one_name_keep_their_runs_apart(tmp_path, monkeypatch):
    folders = []
    for parent in ("a", "b"):
        root = tmp_path / parent / "jobs"
        root.mkdir(parents=True)
        (root / "pdt.yml").write_text("platform: {}\n")
        monkeypatch.chdir(root)
        folders.append(local_runs.folder("report"))
    assert folders[0] != folders[1]


def test_clean_up_deletes_logs_older_than_the_deployed_ones_live(project):
    old, kept = old_log("report", NOW, "old"), old_log("other", NOW, "kept")
    day = 24 * 3600
    limit = time.time() - runs_cli.LOG_RETENTION_DAYS * day
    os.utime(old, (limit - day, limit - day))
    os.utime(kept, (limit + day, limit + day))
    local_runs._delete_old()
    assert (old.exists(), kept.exists()) == (False, True)


def test_clean_up_keeps_the_log_of_a_quiet_run_that_still_goes(project):
    def run(popen):
        (file,) = local_runs.folder("report").glob("*.log")
        os.utime(file, (0, 0))
        local_runs._delete_old()
        assert file.exists()
        return 0

    assert local_runs.recorded("report", run) == 0


def test_a_command_cleans_up_old_logs(project, monkeypatch):
    add_app(project, "report")
    called = threading.Event()
    monkeypatch.setattr(local_runs, "_delete_old", called.set)
    monkeypatch.setattr(sys, "argv", ["pdt", "list"])
    cli.run()
    assert called.wait(5)


def test_runs_numbers_deployed_and_local_runs_in_one_list(project, capsys):
    old_log("report", NOW, "new")
    old_log("report", NOW - timedelta(hours=2), "old")
    assert runs_cli.runs(CLOUD, "report", ["--include-local", "--json"]) == 0
    assert [(row["number"], row["id"], row["local"]) for row in last_json(capsys)] == [
        (1, "new", True), (2, "cloud-1", False), (3, "old", True)]

    runs_cli.runs(CLOUD, "report", ["--include-local"])
    table = [line for line in capsys.readouterr().out.splitlines() if line[:1] in ("#", "1", "2", "3")]
    assert [line.split()[-1] for line in table] == ["Where", "local", "deployed", "local"]


def test_runs_leaves_local_runs_out_without_the_flag(project, capsys):
    old_log("report", NOW, "new")
    runs_cli.runs(CLOUD, "report", ["--json"])
    (row,) = last_json(capsys)
    assert row["id"] == "cloud-1" and "local" not in row


def read_logs(rest):
    return runs_cli.logs(CLOUD, "report", ["--include-local", *rest])


def test_logs_reads_each_number_where_its_run_ran(project, capsys):
    old_log("report", NOW, "new")
    assert read_logs(["1"]) == 0
    out = capsys.readouterr().out
    assert "run 1 of report (local)" in out and "hello" in out
    assert "pdt logs report 1 --include-local --open  open the log file" in out
    assert read_logs(["2"]) == 0
    out = capsys.readouterr().out
    assert "run 2 of report: started" in out and "from the cloud" in out
    assert "open the log in the cloud console" in out


def test_logs_reads_a_local_and_a_deployed_run_together(project, capsys):
    old_log("report", NOW, "new")
    read_logs(["--id", "new", "--id", "cloud-1", "--json"])
    answer = last_json(capsys)
    assert answer["new"][0]["message"] == "hello"
    assert answer["cloud-1"][0]["message"] == "from the cloud"


def test_logs_list_names_the_place_of_each_log(project, capsys):
    file = old_log("report", NOW, "new")
    read_logs(["--list", "--json"])
    local, deployed = last_json(capsys)
    assert (local["file"], local["local"]) == (str(file), True)
    assert (deployed["location"], deployed["local"], "file" in deployed) == (
        "stream-cloud-1", False, False)
    read_logs(["--list"])
    out = capsys.readouterr().out
    assert "Cloud log: group" in out and f"Local logs folder: {file.parent}" in out


def test_follow_of_a_local_run_ends_with_its_exit_line(project, monkeypatch, capsys):
    file = old_log("report", datetime.now(timezone.utc), "now", "2026-09-23T10:00:00.000Z hello\n")
    monkeypatch.setattr(local_runs, "is_running", lambda file: True)

    def app_ends(seconds):
        with file.open("ab") as out:
            out.write(b"2026-09-23T10:00:01.000Z bye\n2026-09-23T10:00:01.000Z pdt: exit 0\n")

    monkeypatch.setattr(run_files.time, "sleep", app_ends)
    assert read_logs(["1", "--follow"]) == 0
    out = capsys.readouterr().out
    assert "bye" in out and "the run succeeded" in out


@pytest.mark.parametrize("command", ["runs", "logs"])
def test_an_app_with_no_provider_shows_its_local_runs(project, capsys, command):
    (project / "pdt.yml").write_text("platform: {}\n")
    add_app(project, "report")
    old_log("report", NOW, "new")
    assert getattr(deploy, command)("report", ["--include-local", "--json"]) == 0
    assert len(last_json(capsys)) > 0
    assert getattr(deploy, command)("report", ["--json"]) == 1


def test_together_reads_at_the_same_time():
    both = threading.Barrier(2, timeout=5)
    assert runs_cli.together(lambda: both.wait() >= 0, lambda: both.wait() >= 0) == (True, True)


def test_together_runs_a_read_that_needs_the_main_thread_again_there():
    def ask():
        if threading.current_thread() is not threading.main_thread():
            raise SystemExit(1)
        return "answer"

    assert runs_cli.together(lambda: "list", ask) == ("list", "answer")


def test_storage_local_goes_to_the_local_folder_and_not_to_the_provider(project, monkeypatch):
    add_app(project, "report")
    called = []
    monkeypatch.setattr(deploy, "storage", lambda *args: pytest.fail("asked the provider"))
    monkeypatch.setattr(deploy, "run_provider", lambda command, env: called.append(command)
                        or subprocess.CompletedProcess(command, 0))
    monkeypatch.setattr(sys, "argv", ["pdt", "storage", "report", "ls", "runs/", "--local"])
    assert cli.run() == 0
    assert called[0][-3:] == ["report", "ls", "runs/"]
    assert Path(called[0][-4]).name == "local_storage.py"


def test_storage_local_lists_the_files_of_pdt_run(project, capsys):
    add_app(project, "report")
    folder = project / ".pdt" / "storage" / "report"
    folder.mkdir(parents=True)
    (folder / "kept.csv").write_text("a\n")
    assert local_storage.main("report", ["ls"]) == 0
    out = capsys.readouterr().out
    assert "kept.csv" in out and "pdt storage report --local --open" in out
