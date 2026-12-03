import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.text import Text

from pdt import console, deploy, deploy_common, deploy_google_cloud, watch

# verify/scripts holds the live verification framework. It ships with the
# user's project, not with the wheel, so it is not importable as a package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "verify" / "scripts"))


@pytest.fixture(autouse=True)
def console_on_stdout(monkeypatch):
    # A --json command moves pdt.console to stderr for the rest of the process.
    monkeypatch.setattr(console._console, "stderr", False)
    monkeypatch.setattr(console, "_warned", set())
    monkeypatch.setenv("PDT_CONFIG_YML_WARNED", "")


@pytest.fixture(autouse=True)
def no_provider_lookup(monkeypatch):
    # An app with no .pdt/state record is looked up through its provider script, so no test
    # reads a cloud: the lookup finds nothing unless a test says otherwise.
    monkeypatch.setattr(deploy, "deployed_at_provider", lambda app_name, stderr=None: False)


@pytest.fixture(autouse=True)
def price_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy_common, "PRICE_CACHE", tmp_path / "prices")
    return tmp_path / "prices"


@pytest.fixture(autouse=True)
def google_reads_through_gcloud(monkeypatch):
    # Each Google API read fails and takes its gcloud fallback, which a test fakes, so no test
    # reads the network.
    def no_api(url, data=None, method=None):
        raise deploy_google_cloud.ApiReadError(url)

    monkeypatch.setattr(deploy_google_cloud, "api_json", no_api)
    monkeypatch.setattr(deploy_google_cloud, "ACCESS_TOKEN", ("ya29.test", time.monotonic()))
    monkeypatch.setattr(deploy_google_cloud, "GCLOUD_READY", True)


@pytest.fixture(autouse=True)
def error_watch_env(monkeypatch):
    for name in ("CI", watch.OFF_ENV, *watch.AGENT_ENVS):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def waits(monkeypatch):
    """The first argument of each `console.waiting` and `console.wait_on` still open."""
    open_waits = []

    def watch(real):
        @contextmanager
        def wrapper(*args, **kwargs):
            open_waits.append(args[0])
            try:
                with real(*args, **kwargs) as wait:
                    yield wait
            finally:
                open_waits.remove(args[0])
        return wrapper

    monkeypatch.setattr(console, "waiting", watch(console.waiting))
    monkeypatch.setattr(console, "wait_on", watch(console.wait_on))
    return open_waits


@pytest.fixture
def press(monkeypatch):
    """`press("down", "space", "enter")` gives those keys, in order, to the menus of a test."""
    def give(*pressed):
        queue = list(pressed)

        @contextmanager
        def keys():
            yield lambda: queue.pop(0)

        monkeypatch.setattr(console, "can_menu", lambda: True)
        monkeypatch.setattr(console, "keys", keys)
        return queue

    return give


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.delenv("PDT_PROJECT", raising=False)
    (tmp_path / "pdt.yml").write_text("platform:\n  provider: azure\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def plain(lines):
    """Each marked-up line as a terminal shows it, with no styling."""
    return [Text.from_markup(line).plain for line in lines]


def fake_azure_reads(monkeypatch, read):
    """Azure reads that `read` answers by az command, role checks that read one at a time, and
    a deploy target that no job's tag holds, so a deploy never skips."""
    from pdt import deploy_azure, deploy_azure_container_apps

    def get(token, url, az_command, missing=(404,)):
        return read(*az_command)

    for module in (deploy_azure, deploy_azure_container_apps):
        monkeypatch.setattr(module, "arm_get", get)
        monkeypatch.setattr(module, "arm_list", get)
        monkeypatch.setattr(module, "access_token", lambda resource="": "token")
    monkeypatch.setattr(deploy_azure_container_apps, "registry_reader",
                        lambda settings, repository: lambda path: read("acr", "manifest", path))
    monkeypatch.setattr(deploy_azure_container_apps, "read_held_roles", lambda *args: None)
    monkeypatch.setattr(deploy_azure_container_apps, "place_values", lambda settings: {})
    monkeypatch.setattr(deploy_azure_container_apps, "target_labels",
                        lambda *args: {deploy_common.DEPLOY_TAG: "target"})
    monkeypatch.setattr(deploy_azure_container_apps, "price_list",
                        lambda region, currency, secrets, storage: (
                            {"vCPU": 1.0, "memory": 1.0, "registry": 1.0, "Key Vault": 1.0,
                             "storage": 1.0}, "USD", ""))


def add_app(root, name, config_text="", run_body="def main():\n    return 0\n"):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "run.py").write_text(run_body)
    if config_text:
        (folder / "pdt.yml").write_text(config_text)
    return folder


def built_image(app, image, image_platform, cloud_builder, deployed, current, build):
    """deploy_common.ensure_image for a deploy test with no app folder: it always builds."""
    build(Path("stage"))
    return "f" * 32


def started(run):
    """A subprocess.Popen for lifecycle.run_job that calls `run` as if it were subprocess.run."""
    return lambda command, **kwargs: SimpleNamespace(
        wait=lambda: run(command, **kwargs).returncode)
