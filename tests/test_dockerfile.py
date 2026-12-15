import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from conftest import add_app, plain
from pdt import __version__, deploy_common, powershell
from pdt.config import validate_app
from pdt.deploy_common import (
    DOCKERFILE, ENTRYPOINT, POWERSHELL_DOCKERFILE, image_action, local_pdt, run_build,
    write_dockerfile)

WHEEL = f"pdt_cli-{__version__}-py3-none-any.whl"
HEADER = ('# /// script\n# requires-python = ">=3.12"\n'
          f'# dependencies = ["pdt-cli[apps]=={__version__}", "requests"]\n# ///\n')


@pytest.fixture
def local_source(tmp_path, monkeypatch):
    """pdt runs from a source checkout; `uv build` writes a wheel and nothing else runs."""
    builds = []
    monkeypatch.setattr(deploy_common, "_LOCAL_WHEELS", {})

    def build(command, **kwargs):
        builds.append(command)
        out = Path(command[command.index("--out-dir") + 1])
        out.mkdir(parents=True, exist_ok=True)
        (out / WHEEL).write_bytes(b"wheel")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(deploy_common, "local_pdt",
                        lambda: (tmp_path / "pdt-source", "an editable install"))
    monkeypatch.setattr(deploy_common.subprocess, "run", build)
    return builds


def staged(tmp_path, name, own=None):
    app_dir = tmp_path / "project" / name
    app_dir.mkdir(parents=True)
    (app_dir / "run.py").write_text("def main():\n    return 0\n")
    if own is not None:
        (app_dir / "Dockerfile").write_text(own)
    stage = tmp_path / "stage"
    stage.mkdir()
    return {"name": name, "dir": app_dir}, stage


def test_an_app_without_a_dockerfile_gets_the_generated_one(tmp_path):
    app, stage = staged(tmp_path, "my-report")
    write_dockerfile(stage, app)
    assert (stage / "Dockerfile").read_text() == DOCKERFILE.format(app="my-report", pdt_copy="")
    assert not (stage / ".dockerignore").exists()
    assert image_action(app, "build image x") == "build image x with Docker on this computer"
    assert plain([image_action(app, "build image x", "Cloud Build")]) == [
        "build image x in the cloud with Cloud Build"]


def test_the_generated_dockerfile_installs_from_the_script_header_before_the_rest(tmp_path):
    app, stage = staged(tmp_path, "my-report")
    header = '# /// script\n# dependencies = ["pdt-cli==0.1.9"]\n# ///\n'
    (app["dir"] / "run.py").write_text(header + "def main():\n    return 0\n")
    (app["dir"] / "run.py.lock").write_text("lock\n")
    (app["dir"] / "pdt_cli-0.1.11-py3-none-any.whl").write_text("wheel\n")
    write_dockerfile(stage, app)
    assert (stage / ".pdt-script" / "run.py").read_text() == header
    assert (stage / ".pdt-script" / "run.py.lock").read_text() == "lock\n"
    assert (stage / ".pdt-script" / "pdt_cli-0.1.11-py3-none-any.whl").read_text() == "wheel\n"
    text = (stage / "Dockerfile").read_text()
    assert (text.index("USER pdt\n") < text.index("WORKDIR /workspace/my-report\n")
            < text.index("COPY --chown=pdt:pdt .pdt-script .\n")
            < text.index('RUN uv sync --script run.py && rm -rf "$(uv python dir)"/*/lib/python*/'
                         'site-packages/pip*\n') < text.index("COPY --chown=pdt:pdt . /workspace\n"))


def test_a_run_py_without_a_script_header_is_staged_whole(tmp_path):
    app, stage = staged(tmp_path, "my-report")
    write_dockerfile(stage, app)
    assert sorted(path.name for path in (stage / ".pdt-script").iterdir()) == ["run.py"]
    assert (stage / ".pdt-script" / "run.py").read_text() == "def main():\n    return 0\n"


def test_an_app_dockerfile_is_used_as_is_at_the_context_root(tmp_path):
    own = "FROM python:3.12-slim\nCOPY . /workspace\n"
    app, stage = staged(tmp_path, "my-report", own)
    write_dockerfile(stage, app)
    assert (stage / "Dockerfile").read_text() == own
    assert not (stage / ".pdt-script").exists()
    assert plain([image_action(app, "build image x")]) == [
        "build image x with Docker on this computer (from my-report/Dockerfile)"]


def test_a_leftover_runtime_key_is_told_to_go(project):
    (project / "pdt.yml").write_text("platform:\n  provider: azure\n  runtime: container_apps\n")
    add_app(project, "my-report", "schedule: daily\n")
    assert validate_app("my-report") == [
        "pdt.yml: platform: 'runtime' is no longer a setting: AWS always runs jobs on "
        "Fargate and Azure on Container Apps Jobs; remove the key"]


def test_an_app_dockerignore_is_moved_to_the_context_root(tmp_path):
    app, stage = staged(tmp_path, "my-report", "FROM python:3.12-slim\n")
    (app["dir"] / ".dockerignore").write_text("# local state\n.meltano\n/output\n!output/keep\n\n")
    write_dockerfile(stage, app)
    expected = "# local state\nmy-report/.meltano\nmy-report/output\n!my-report/output/keep\n\n"
    assert (stage / ".dockerignore").read_text() == expected


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")
def test_the_entrypoint_runs_the_app_in_lifecycle_and_ends_the_log_with_the_exit_code(tmp_path):
    (tmp_path / "uv").write_text("#!/bin/sh\necho \"uv $*\"\nexit 3\n")
    (tmp_path / "uv").chmod(0o755)
    line = next(line for line in DOCKERFILE.format(app="report", pdt_copy="").splitlines()
                if line.startswith("ENTRYPOINT "))
    command = json.loads(line.removeprefix("ENTRYPOINT "))
    proc = subprocess.run(command, capture_output=True, text=True,
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    assert proc.stdout == ("uv run --script /opt/pdt-lifecycle/pdt/lifecycle.py -- "
                           "uv run --script run.py\npdt: exit 3\n")
    assert proc.returncode == 3



@pytest.mark.skipif(os.name == "nt" or shutil.which("sh") is None, reason="needs a POSIX shell")
def test_the_entrypoint_passes_sigterm_on_and_still_ends_the_log_with_the_exit_code(tmp_path):
    ready = tmp_path / "ready"
    (tmp_path / "uv").write_text(
        f"#!/bin/sh\ntrap 'echo stopped; exit 143' TERM\ntouch {ready}\nwhile :; do sleep 0.1; done\n")
    (tmp_path / "uv").chmod(0o755)
    line = next(line for line in DOCKERFILE.format(app="report", pdt_copy="").splitlines()
                if line.startswith("ENTRYPOINT "))
    proc = subprocess.Popen(json.loads(line.removeprefix("ENTRYPOINT ")), stdout=subprocess.PIPE,
                            text=True, env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    while not ready.exists():
        time.sleep(0.05)
    proc.terminate()
    assert proc.communicate(timeout=10)[0] == "stopped\npdt: exit 143\n"
    assert proc.returncode == 143

@pytest.fixture
def powershell_app(tmp_path, monkeypatch):
    scans = []

    def scan(app, provider):
        scans.append(provider)
        return powershell.ScriptScan(["report.ps1"], [], list(app["modules"]), [])

    monkeypatch.setattr(powershell, "scan", scan)
    app_dir = tmp_path / "project" / "my-report"
    app_dir.mkdir(parents=True)
    (app_dir / "report.ps1").write_text("Write-Output hi\n")
    stage = tmp_path / "stage"
    stage.mkdir()
    app = {"name": "my-report", "dir": app_dir, "platform": {"provider": "aws"}, "modules": []}
    return app, stage, scans


def test_a_powershell_app_gets_the_powershell_dockerfile_with_its_modules(powershell_app):
    app, stage, scans = powershell_app
    app["modules"] = [powershell.ModuleNeed("ImportExcel", "7.8.6", "#Requires in report.ps1")]
    write_dockerfile(stage, app)
    text = (stage / "Dockerfile").read_text()
    command = powershell.install_command(app["modules"])
    install = f'RUN {json.dumps(["pwsh", "-NoProfile", "-Command", command])}\n'
    assert text == POWERSHELL_DOCKERFILE.format(
        app="my-report", modules=install, sync="", pdt_copy="",
        pdt_requirement=f"pdt-cli[apps]=={__version__}",
        start="/opt/pdt/bin/python -m pdt.run_powershell .")
    assert scans == ["aws"]
    pdt_line = f'RUN uv venv /opt/pdt && uv pip install --python /opt/pdt "pdt-cli[apps]=={__version__}"\n'
    pwsh_line = 'RUN pwsh="$(XDG_DATA_HOME=/opt/pwsh-data /opt/pdt/bin/python -m pdt.pwsh)" && ln -s "$pwsh" /usr/local/bin/pwsh'
    assert text.index(pdt_line) < text.index(pwsh_line) < text.index(install)
    assert "curl" not in text


def test_a_powershell_app_without_modules_has_no_empty_install_step(powershell_app):
    app, stage, _scans = powershell_app
    write_dockerfile(stage, app)
    text = (stage / "Dockerfile").read_text()
    assert "-Command" not in text
    assert all(line.strip() != "RUN" for line in text.splitlines())
    assert "\nUSER pdt\n" in text and "\nCOPY --chown=pdt:pdt . /workspace\n" in text


def test_a_powershell_app_with_its_own_run_py_runs_it_after_installing_its_modules(powershell_app):
    app, stage, _scans = powershell_app
    app["modules"] = [powershell.ModuleNeed("ImportExcel", "7.8.6", "requirements.psd1")]
    (app["dir"] / "run.py").write_text("")
    (app["dir"] / "requirements.psd1").write_text("@{ 'ImportExcel' = '7.8.6' }\n")
    write_dockerfile(stage, app)
    text = (stage / "Dockerfile").read_text()
    tail = ("WORKDIR /workspace/my-report\nCOPY --chown=pdt:pdt .pdt-script .\nRUN uv sync --script run.py"
            ' && rm -rf "$(uv python dir)"/*/lib/python*/site-packages/pip*\nCOPY --chown=pdt:pdt . /workspace\n' + ENTRYPOINT.replace("{start}", "uv run --script run.py").format())
    assert text.endswith(tail)
    assert text.index("Install-PSResource") < text.index("RUN uv sync")
    assert "pdt.run_powershell" not in text


@pytest.mark.skipif(os.name == "nt" or shutil.which("sh") is None,
                    reason="runs a Linux image's entrypoint with POSIX paths")
def test_the_powershell_entrypoint_runs_the_app_in_lifecycle_with_its_exit_code(
        tmp_path, powershell_app):
    app, stage, _scans = powershell_app
    write_dockerfile(stage, app)
    python = tmp_path / "opt" / "pdt" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\necho \"args: $*\"\nexit 4\n")
    python.chmod(0o755)
    uv = tmp_path / "uv"
    uv.write_text("#!/bin/sh\necho \"uv $*\"\nwhile [ \"$1\" != -- ]; do shift; done\nshift\nexec \"$@\"\n")
    uv.chmod(0o755)
    text = (stage / "Dockerfile").read_text()
    line = next(line for line in text.splitlines() if line.startswith("ENTRYPOINT "))
    command = json.loads(line.removeprefix("ENTRYPOINT "))
    command[-1] = command[-1].replace("/opt/pdt/bin/python", str(python))
    proc = subprocess.run(command, capture_output=True, text=True,
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    assert proc.stdout == (f"uv run --script /opt/pdt-lifecycle/pdt/lifecycle.py -- {python} "
                           "-m pdt.run_powershell .\nargs: -m pdt.run_powershell .\npdt: exit 4\n")
    assert proc.returncode == 4


def test_python_writes_each_line_as_it_prints_it_in_every_image():
    for dockerfile in (DOCKERFILE, POWERSHELL_DOCKERFILE):
        env = next(line for line in dockerfile.splitlines() if line.startswith("ENV "))
        assert "PYTHONUNBUFFERED=1" in env.split()


def test_a_failed_build_that_streamed_its_output_stops_with_the_command(monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1))
    with pytest.raises(SystemExit):
        run_build(["docker", "build", "."])
    assert "docker build . failed" in capsys.readouterr().out


def test_a_wheel_link_to_an_excluded_file_stays_a_link(tmp_path):
    app, stage = staged(tmp_path, "my-report")
    (app["dir"] / "credentials.json").write_text("secret\n")
    (app["dir"] / "x-1-py3-none-any.whl").symlink_to(app["dir"] / "credentials.json")
    write_dockerfile(stage, app)
    assert (stage / ".pdt-script" / "x-1-py3-none-any.whl").is_symlink()


def test_two_docker_logins_at_once_run_one_after_the_other(monkeypatch):
    running = []
    overlapped = []

    def login(*args, **kwargs):
        running.append(1)
        overlapped.append(len(running) > 1)
        time.sleep(0.2)
        running.pop()
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", login)
    logins = [threading.Thread(target=run_build, args=(["docker", "login", "registry"],))
              for _ in range(2)]
    for thread in logins:
        thread.start()
    for thread in logins:
        thread.join()
    assert overlapped == [False, False]


def test_a_python_app_installs_the_local_pdt_in_place_of_the_release(tmp_path, local_source):
    app, stage = staged(tmp_path, "my-report")
    body = 'NOTE = "pdt-cli==0.1.0"\ndef main():\n    return 0\n'
    for folder in (app["dir"], stage / "my-report"):
        folder.mkdir(exist_ok=True)
        (folder / "run.py").write_text(HEADER + body)
        (folder / "run.py.lock").write_text("pdt-cli 0.0.1\n")
    write_dockerfile(stage, app)
    [build] = local_source
    assert build[:3] == ["uv", "build", "--wheel"] and build[-1] == str(tmp_path / "pdt-source")
    assert "COPY .pdt-wheel /opt/pdt-wheel\nCOPY --chown=pdt:pdt .pdt-script ." in (
        stage / "Dockerfile").read_text()
    for script in (stage / ".pdt-script" / "run.py", stage / "my-report" / "run.py"):
        assert (f'# dependencies = ["pdt-cli[apps] @ file:///opt/pdt-wheel/{WHEEL}", "requests"]'
                in script.read_text())
        assert not script.with_name("run.py.lock").exists()
    assert 'NOTE = "pdt-cli==0.1.0"' in (stage / "my-report" / "run.py").read_text()
    # A second stage in the same process reuses the cached wheel instead of rebuilding.
    stage2 = tmp_path / "stage2"
    stage2.mkdir()
    (stage2 / "my-report").mkdir()
    (stage2 / "my-report" / "run.py").write_text(HEADER + body)
    write_dockerfile(stage2, app)
    assert len(local_source) == 1
    assert (stage2 / ".pdt-wheel" / WHEEL).read_bytes() == b"wheel"
    assert plain([image_action(app, "build image x")]) == [
        "build image x with Docker on this computer, using local pdt from "
        f"{tmp_path / 'pdt-source'} (an editable install)"]


def test_a_powershell_app_installs_the_local_pdt_in_place_of_the_release(powershell_app,
                                                                        local_source):
    app, stage, _scans = powershell_app
    write_dockerfile(stage, app)
    text = (stage / "Dockerfile").read_text()
    assert (f'COPY .pdt-wheel /opt/pdt-wheel\nRUN uv venv /opt/pdt && uv pip install --python '
            f'/opt/pdt "pdt-cli[apps] @ file:///opt/pdt-wheel/{WHEEL}"') in text
    assert f"pdt-cli[apps]=={__version__}" not in text


@pytest.mark.parametrize("direct,why", [
    ({"url": "file:///src/pdt", "dir_info": {"editable": True}}, "an editable install"),
    ({"url": "file:///src/pdt", "dir_info": {}}, "an install from a local folder"),
])
def test_an_install_from_a_folder_names_that_folder(monkeypatch, direct, why):
    class Distribution:
        def read_text(self, name):
            return json.dumps(direct) if name == "direct_url.json" else None

    monkeypatch.setattr("importlib.metadata.distribution", lambda name: Distribution())
    assert local_pdt() == (Path("/src/pdt"), why)
