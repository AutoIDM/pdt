import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.text import Text

from pdt import console, deploy, deploy_common, deploy_google_cloud, google_oauth, watch

# verify/scripts holds the live verification framework. It ships with the
# user's project, not with the wheel, so it is not importable as a package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "verify" / "scripts"))


@pytest.fixture(autouse=True)
def console_on_stdout(monkeypatch):
    monkeypatch.setattr(console._console, "stderr", False)
    monkeypatch.setattr(console, "_warned", set())
    monkeypatch.setattr(console, "_queued", [])
    monkeypatch.setenv("PDT_CONFIG_YML_WARNED", "")


@pytest.fixture(autouse=True)
def google_knows_every_oauth_client(monkeypatch):
    """No test asks Google about an OAuth client: every client lists every redirect URI and
    every secret is right, unless a test says otherwise."""
    monkeypatch.setattr(google_oauth, "_location",
                        lambda url: "https://accounts.google.com/v3/signin/identifier?x=1")
    monkeypatch.setattr(google_oauth, "_token_error", lambda body: google_oauth.SECRET_RIGHT)


@pytest.fixture(autouse=True)
def no_provider_lookup(monkeypatch):
    monkeypatch.setattr(deploy, "deployed_at_provider", lambda app_name, stderr=None: False)


@pytest.fixture(autouse=True)
def price_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy_common, "PRICE_CACHE", tmp_path / "prices")
    return tmp_path / "prices"


@pytest.fixture(autouse=True)
def google_reads_through_gcloud(monkeypatch):
    def no_api(url, data=None, method=None):
        raise deploy_google_cloud.ApiReadError(url)

    monkeypatch.setattr(deploy_google_cloud, "api_json", no_api)
    monkeypatch.setattr(deploy_google_cloud, "ACCESS_TOKEN", ("ya29.test", time.monotonic()))
    monkeypatch.setattr(deploy_google_cloud, "GCLOUD_READY", True)


@pytest.fixture(autouse=True)
def google_audit_logs_already_on(monkeypatch):
    """Each Google Cloud deploy test runs in a project that already holds pdt's audit logs, so
    it reads and writes only what the test is about; tests/test_audit_logs.py covers them."""
    def held(project):
        audit = deploy_google_cloud.Audit(project, [], {}, None)
        audit.bucket = {"retentionDays": deploy_common.AUDIT_RETENTION_DAYS}
        audit.sink = {"destination": audit.destination, "filter": deploy_google_cloud.AUDIT_FILTER}
        return audit

    monkeypatch.setattr(deploy_google_cloud, "audit_state", held)


@pytest.fixture(autouse=True)
def error_watch_env(monkeypatch):
    for name in ("CI", watch.OFF_ENV, *watch.AGENT_ENVS):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def waits(monkeypatch):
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
    return [Text.from_markup(line).plain for line in lines]


def fake_azure_reads(monkeypatch, read):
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
    build(Path("stage"))
    return "f" * 32


def started(run):
    return lambda command, **kwargs: SimpleNamespace(
        wait=lambda: run(command, **kwargs).returncode)
