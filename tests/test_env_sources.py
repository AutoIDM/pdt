import base64
import json
import os
import subprocess
import sys

import pytest
from dotenv import dotenv_values

from conftest import add_app
from pdt import cli, config, deploy, deploy_common
from pdt.utils import email_auth
from pdt.utils.send_email import auth_env_file

APP_YAML = """\
env:
  required: [PDT_TOKEN]
  one_of:
    - [PDT_SECRET]
    - [PDT_KEY_B64]
  optional: [PDT_NOTE]
"""

VALUES = {"PDT_TOKEN": "t-1", "PDT_SECRET": "s-1", "PDT_NOTE": "n-1"}
NAMES = ("PDT_TOKEN", "PDT_SECRET", "PDT_KEY_B64", "PDT_NOTE", "PDT_ENV_JSON",
         "PDT_KEY_PATH", "PDT_OUT_PATH")


@pytest.fixture(autouse=True)
def restore_environ():
    # python-dotenv writes straight into os.environ, past monkeypatch.
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def clear(monkeypatch):
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)


def test_an_app_with_no_values_set_reports_both_problems(project, monkeypatch):
    folder = add_app(project, "my-report", APP_YAML)
    clear(monkeypatch)
    config.load_env(folder)
    assert config.check_env(config.merged_app("my-report")["env"]) == [
        "missing required env var PDT_TOKEN",
        "set one of: PDT_SECRET or PDT_KEY_B64",
    ]


def test_a_dot_env_file_the_environment_and_env_json_agree(project, monkeypatch):
    folder = add_app(project, "my-report", APP_YAML)
    spec = config.merged_app("my-report")["env"]

    clear(monkeypatch)
    (folder / ".env").write_text("".join(f"{k}={v}\n" for k, v in VALUES.items()))
    config.load_env(folder)
    from_file = config.check_env(spec)

    clear(monkeypatch)
    (folder / ".env").unlink()
    for name, value in VALUES.items():
        monkeypatch.setenv(name, value)
    config.load_env(folder)
    from_environment = config.check_env(spec)

    clear(monkeypatch)
    monkeypatch.setenv("PDT_ENV_JSON", json.dumps(VALUES))
    config.load_env(folder)
    from_json = config.check_env(spec)

    assert from_file == from_environment == from_json == []


def test_the_environment_beats_a_dot_env_file_that_sets_the_same_name(project, monkeypatch):
    folder = add_app(project, "my-report", APP_YAML)
    clear(monkeypatch)
    (folder / ".env").write_text("PDT_TOKEN=from-file\n")
    monkeypatch.setenv("PDT_TOKEN", "from-environment")
    config.load_env(folder)
    assert os.environ["PDT_TOKEN"] == "from-environment"


def test_a_dot_env_file_with_a_byte_order_mark_sets_its_first_name(project, monkeypatch):
    folder = add_app(project, "my-report", APP_YAML)
    clear(monkeypatch)
    (folder / ".env").write_bytes(b"\xef\xbb\xbfPDT_TOKEN=t-1\nPDT_SECRET=s-1\n")
    config.load_env(folder)
    assert os.environ["PDT_TOKEN"] == "t-1"
    assert config.check_env(config.merged_app("my-report")["env"]) == []


DEPLOY_YAML = "schedule: '0 6 * * *'\nenv:\n  required: [PDT_TOKEN]\n"


@pytest.mark.parametrize("first_env, first_token", [
    ("PDT_TOKEN=from-alerts\n", "from-alerts"),
    (None, "from-root"),
])
def test_deploy_all_gives_each_app_its_own_dot_env(project, monkeypatch, first_env, first_token):
    clear(monkeypatch)
    (project / ".env").write_text("PDT_TOKEN=from-root\n")
    first = add_app(project, "alerts", DEPLOY_YAML)
    if first_env is not None:
        (first / ".env").write_text(first_env)
    vendor = add_app(project, "vendor_status_alerts", DEPLOY_YAML)
    (vendor / ".env").write_text("PDT_TOKEN=from-vendor\n")
    deployed = {}

    def fake_dispatch(provider, command, app_name, assume_yes, extra=None, rebuild=False,
                      platform=None, force=False):
        deployed[app_name] = os.environ.get("PDT_TOKEN")
        return 0

    def child_process(app_name, args, env):
        # The `pdt deploy APP` process of a parallel deploy starts with the environment pdt
        # started with, not with the .env of the app deployed before it.
        assert "PDT_TOKEN" not in env
        os.environ.clear()
        os.environ.update(env)
        return deploy.deploy(app_name, assume_yes="--yes" in args), ""

    monkeypatch.setattr(deploy, "dispatch", fake_dispatch)
    monkeypatch.setattr(deploy, "deploy_process", child_process)
    monkeypatch.setattr("sys.argv", ["pdt", "deploy", "--all", "--yes"])
    assert cli.main() == 0
    assert deployed == {"alerts": first_token, "vendor_status_alerts": "from-vendor"}


RUN_REPORT = """\
import json
import os
import subprocess
import sys
from pathlib import Path

from pdt.config import load_env

load_env(Path(__file__).resolve().parent)
Path(sys.argv[1]).write_text(json.dumps({"token": os.environ.get("PDT_TOKEN")}))
"""


def test_pdt_run_from_the_project_root_reads_the_app_dot_env(project, monkeypatch, tmp_path):
    clear(monkeypatch)
    (project / ".env").write_text("PDT_TOKEN=from-root\n")
    vendor = add_app(project, "vendor_status_alerts", run_body=RUN_REPORT)
    (vendor / ".env").write_text("PDT_TOKEN=from-vendor\n")
    report = tmp_path / "report.json"
    real_popen = subprocess.Popen

    def popen_without_uv(args, **kwargs):
        assert args == ["uv", "run", "--script", "run.py"]
        return real_popen([sys.executable, "run.py", str(report)], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen_without_uv)
    monkeypatch.setattr("sys.argv", ["pdt", "run", "vendor_status_alerts"])
    assert cli.main() == 0
    assert json.loads(report.read_text()) == {"token": "from-vendor"}


ROTATE_TOKEN = """\
import json
import subprocess
import sys
from pathlib import Path

from pdt.utils import env_secret, storage

commands = []


def record(command, **kwargs):
    commands.append(command)
    return subprocess.CompletedProcess(command, 0, "", "")


env_secret.subprocess.run = record
env_secret.update("PDT_TOKEN", "rotated")
Path(sys.argv[1]).write_text(json.dumps({
    "secrets_app": commands[0][4],
    "storage": storage.root(),
}))
"""


def test_a_run_py_started_from_the_project_root_uses_its_own_app_folder(project, monkeypatch,
                                                                         tmp_path):
    clear(monkeypatch)
    monkeypatch.delenv("PDT_ENV_SECRET_RESOURCE", raising=False)
    monkeypatch.delenv("PDT_STORAGE_URL", raising=False)
    (project / ".env").write_text("PDT_TOKEN=from-root\n")
    vendor = add_app(project, "vendor_status_alerts", run_body=ROTATE_TOKEN)
    (vendor / ".env").write_text("PDT_TOKEN=from-vendor\n")
    report = tmp_path / "report.json"
    subprocess.run([sys.executable, "vendor_status_alerts/run.py", str(report)], check=True)
    assert dotenv_values(vendor / ".env") == {"PDT_TOKEN": "rotated"}
    assert dotenv_values(project / ".env") == {"PDT_TOKEN": "from-root"}
    assert json.loads(report.read_text()) == {
        "secrets_app": "vendor_status_alerts",
        "storage": (project / ".pdt" / "storage" / "vendor_status_alerts").as_uri() + "/",
    }


def test_gather_secrets_is_the_same_from_a_file_and_from_the_environment(project, monkeypatch):
    folder = add_app(project, "my-report", APP_YAML)
    app = config.merged_app("my-report")

    clear(monkeypatch)
    (folder / ".env").write_text("".join(f"{k}={v}\n" for k, v in VALUES.items()))
    config.load_env(folder)
    from_file = deploy_common.gather_secrets(app)

    clear(monkeypatch)
    (folder / ".env").unlink()
    for name, value in VALUES.items():
        monkeypatch.setenv(name, value)
    config.load_env(folder)
    from_environment = deploy_common.gather_secrets(app)

    assert from_file == from_environment == VALUES


def test_auth_env_file_uses_an_existing_dot_env_even_without_a_terminal(project):
    folder = add_app(project, "my-report")
    (folder / ".env").write_text("PDT_TOKEN=t-1\n")
    assert auth_env_file(folder, interactive=False) == (folder / ".env").resolve()


def test_auth_env_file_names_a_new_dot_env_when_pdt_can_ask(project):
    folder = add_app(project, "my-report")
    assert auth_env_file(folder, interactive=True) == folder / ".env"


def test_saving_authorization_creates_no_file_in_a_ci_checkout(project, monkeypatch):
    folder = add_app(project, "my-report")
    clear(monkeypatch)
    monkeypatch.delenv("PDT_ENV_SECRET_RESOURCE", raising=False)
    monkeypatch.delenv(email_auth.CACHE_ENV, raising=False)
    before = sorted(path.name for path in folder.iterdir())

    env_file = auth_env_file(folder, interactive=False)
    assert env_file is None
    email_auth._save_cache(env_file, {"client_id": "abc"})

    assert sorted(path.name for path in folder.iterdir()) == before
    assert not (folder / ".env").exists()
    cached = json.loads(base64.b64decode(os.environ[email_auth.CACHE_ENV]))
    assert cached == {"client_id": "abc"}


def refuse_input(prompt=""):
    raise AssertionError("confirm asked a question with no one to answer")


def test_confirm_says_how_to_proceed_when_there_is_no_terminal(monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", refuse_input)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert deploy.confirm(["do a thing"], assume_yes=False) is False
    assert "--yes" in capsys.readouterr().out


def test_confirm_asks_nothing_on_a_build_server_with_a_terminal(monkeypatch, capsys):
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr("builtins.input", refuse_input)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    assert deploy.confirm(["do a thing"], assume_yes=False) is False
    assert "--yes" in capsys.readouterr().out


def test_confirm_treats_a_person_pressing_ctrl_d_as_no_without_advice(monkeypatch, capsys, press):
    def raise_eof(prompt=""):
        raise EOFError

    monkeypatch.delenv("CI", raising=False)
    # Windows reads the line with input(); macOS and Linux read it key by key.
    monkeypatch.setattr("builtins.input", raise_eof)
    press("eof")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    assert deploy.confirm(["do a thing"], assume_yes=False) is False
    assert "--yes" not in capsys.readouterr().out


def test_a_build_server_with_a_terminal_still_gets_no_dot_env(project, monkeypatch):
    folder = add_app(project, "my-report")
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    assert auth_env_file(folder) is None


PATH_YAML = """\
env:
  required: [PDT_KEY_PATH]
  optional: [PDT_OUT_PATH]
"""


def test_a_path_var_that_names_a_file_becomes_its_base64(project, monkeypatch):
    folder = add_app(project, "my-report", PATH_YAML)
    (folder / "key.pem").write_bytes(b"secret")
    clear(monkeypatch)
    monkeypatch.setenv("PDT_KEY_PATH", "key.pem")
    monkeypatch.setenv("PDT_OUT_PATH", "out/")
    config.load_env(folder)
    assert deploy_common.gather_secrets(config.merged_app("my-report")) == {
        "PDT_KEY_B64": base64.b64encode(b"secret").decode("ascii"),
        "PDT_OUT_PATH": "out/",
    }


def test_a_path_var_with_no_file_is_a_plain_value(project, monkeypatch, capsys):
    folder = add_app(project, "my-report", PATH_YAML)
    (folder / "key.pem").write_bytes(b"secret")
    clear(monkeypatch)
    monkeypatch.setenv("PDT_KEY_PATH", "key.pem")
    monkeypatch.setenv("PDT_OUT_PATH", ".pdt/db.duckdb")
    config.load_env(folder)
    values = deploy_common.gather_secrets(config.merged_app("my-report"))
    assert values["PDT_OUT_PATH"] == ".pdt/db.duckdb"
    assert "PDT_OUT_PATH is not a file here" in capsys.readouterr().out


def test_the_bundle_is_checked_against_the_spec_after_conversion(project, monkeypatch):
    folder = add_app(project, "my-report", PATH_YAML)
    clear(monkeypatch)
    monkeypatch.setenv("PDT_KEY_PATH", "key.pem")
    config.load_env(folder)
    values = deploy_common.gather_secrets(config.merged_app("my-report"))
    assert values == {"PDT_KEY_PATH": "key.pem"}


def test_check_env_accepts_b64_in_place_of_path():
    spec = {"required": ["PDT_KEY_PATH"], "one_of": [["PDT_CERT_PATH"]]}
    assert config.check_env(spec, {"PDT_KEY_B64": "x", "PDT_CERT_B64": "y"}) == []
    assert config.check_env(spec, {}) == [
        "missing required env var PDT_KEY_PATH",
        "set one of: PDT_CERT_PATH",
    ]


def test_missing_env_names_each_var_where_pdt_looked_and_the_fix(project, monkeypatch):
    folder = add_app(project, "my-report", APP_YAML)
    clear(monkeypatch)
    monkeypatch.delenv("PDT_ENV_SECRET_RESOURCE", raising=False)
    app = config.merged_app("my-report")
    assert config.missing_env(app) == (
        "missing required env var PDT_TOKEN; set one of: PDT_SECRET or PDT_KEY_B64. "
        f"pdt looked in the environment; there is no .env file in {folder} or a folder above it. "
        f"To fix it, add each one as NAME=value to {project / '.env'}, then run the command again.")

    (project / ".env").write_text("PDT_SECRET=s\n")
    config.load_env(folder)
    assert config.missing_env(app) == (
        f"missing required env var PDT_TOKEN. pdt looked in {project / '.env'} and the "
        f"environment. To fix it, add each one as NAME=value to {project / '.env'}, "
        "then run the command again.")

    monkeypatch.setenv("PDT_ENV_SECRET_RESOURCE", "https://vault.example/secrets/pdt-env")
    assert config.missing_env(app) == (
        "missing required env var PDT_TOKEN. pdt looked in the app's cloud secret "
        "https://vault.example/secrets/pdt-env. To fix it, add each one as NAME=value to the "
        ".env file in your pdt project, then run `pdt secrets my-report save`.")

    monkeypatch.setenv("PDT_TOKEN", "t")
    assert config.missing_env(app) == ""


def test_run_reports_a_missing_env_var_before_the_app_starts(project, monkeypatch, capsys):
    add_app(project, "my-report", APP_YAML)
    clear(monkeypatch)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("the app started"))
    monkeypatch.setattr("sys.argv", ["pdt", "run", "my-report"])
    assert cli.main() == 1
    out = capsys.readouterr().out
    assert "my-report: missing required env var PDT_TOKEN; set one of" in out
    assert "To fix it, add each one as NAME=value to" in out


@pytest.mark.parametrize("action", ["diff", "save"])
def test_secrets_says_the_terminal_value_hides_the_dot_env_value(project, monkeypatch, capsys,
                                                                 action):
    folder = add_app(project, "my-report", APP_YAML)
    clear(monkeypatch)
    (folder / ".env").write_text("PDT_TOKEN=new\nPDT_SECRET=s-1\n")
    monkeypatch.setenv("PDT_TOKEN", "old")
    monkeypatch.setattr(deploy, "dispatch", lambda *args: 0)
    assert deploy.secrets("my-report", action) == 0
    assert ("this terminal already sets PDT_TOKEN, so pdt uses that value and not the one "
            "in .env") in " ".join(capsys.readouterr().out.split())
