"""A deploy keeps the AutoIDM cloud registration in an app's secret unless the provider
confirms the secret is not there; any other failed read stops the deploy before it writes."""

import io
import json
import urllib.error

import pytest
from botocore.exceptions import ClientError
from test_autoidm import folder  # noqa: F401
from test_aws_cloud_build import deploy as aws_deploy  # noqa: F401
from test_aws_cloud_build import labeled, written_tags
from test_azure_shared_locks import APP, EXISTING, fake_deploy
from test_cloud_registration import REGISTRATION, managed
from test_google_cloud_build import FakeGcloud, deploy_app, label_api, target_of

from pdt import (
    deploy_aws_batch, deploy_azure, deploy_azure_container_apps, deploy_google_cloud,
    managed_services)
from pdt.utils import autoidm

HELD = json.dumps({"TOKEN": "old", **REGISTRATION})
KEPT = {"TOKEN": "new", **REGISTRATION}


@pytest.fixture
def ci(project, folder, monkeypatch):
    """A CI runner, which has no registration of its own to make another one with."""
    managed(project)
    monkeypatch.setenv("CI", "true")


class Secrets:
    def __init__(self, error=None):
        self.error = error

    def get_secret_value(self, SecretId):
        if self.error:
            raise ClientError({"Error": {"Code": self.error, "Message": "no"}}, "GetSecretValue")
        return {"SecretString": HELD}


@pytest.fixture
def aws(ci, aws_deploy, monkeypatch):
    """Change one env value of a deployed job, and return the exit code and the secrets written."""
    monkeypatch.setattr(deploy_aws_batch, "gather_secrets", lambda app: {"TOKEN": "old"})
    tags = written_tags(aws_deploy)
    written = []
    monkeypatch.setattr(deploy_aws_batch, "gather_secrets", lambda app: {"TOKEN": "new"})
    monkeypatch.setattr(deploy_aws_batch, "resource_exists",
                        lambda client, operation, **kwargs: operation == "describe_secret")
    monkeypatch.setattr(deploy_aws_batch, "ensure_secret", lambda client, name, payload:
                        written.append(json.loads(payload)) or "arn:secret")

    def run(error=None):
        return aws_deploy(cloud=False, revisions=labeled(tags), secrets=Secrets(error))[0], written
    return run


def test_aws_keeps_the_registration_when_an_env_value_changes(aws):
    assert aws() == (0, [KEPT])


def test_aws_reads_a_missing_secret_as_none(aws):
    assert aws("ResourceNotFoundException") == (0, [{"TOKEN": "new"}])


def test_aws_stops_on_a_refused_secret_read(aws):
    with pytest.raises(ClientError, match="AccessDeniedException"):
        aws("AccessDeniedException")


def test_google_cloud_keeps_the_registration_when_an_env_value_changes(ci, project, monkeypatch):
    google = deploy_google_cloud
    fake = FakeGcloud(found={("secrets", "describe"): {"labels": {"managed-by": "pdt"}}})
    app = deploy_app(project, monkeypatch, fake, cloud=False)
    monkeypatch.setattr(google, "gather_secrets", lambda app: {"TOKEN": "new"})
    monkeypatch.setattr(google, "build_image", lambda *args: None)
    monkeypatch.setattr(google, "secret_value", lambda project, sid: HELD)
    written = []
    monkeypatch.setattr(google, "add_secret_version", lambda project, sid, payload:
                        written.append(json.loads(payload)))
    label_api(monkeypatch, fake, {"managed-by": "pdt", **target_of(app, {"TOKEN": "old"})})
    assert google.deploy(app, True) == 0
    assert written == [KEPT]


@pytest.mark.parametrize("message", [
    "Secret Version [latest] not found or has no versions.", "PERMISSION_DENIED: denied"])
def test_google_cloud_reads_only_a_missing_secret_as_none(ci, monkeypatch, message):
    code = "NOT_FOUND" if "not found" in message else "PERMISSION_DENIED"
    monkeypatch.setattr(deploy_google_cloud.subprocess, "run", lambda command, **kwargs:
                        deploy_google_cloud.subprocess.CompletedProcess(
                            command, 1, "", f"ERROR: {code}: {message}"))
    if code == "NOT_FOUND":
        assert deploy_google_cloud.secret_value("p", "pdt-report-env") is None
    else:
        with pytest.raises(SystemExit):
            deploy_google_cloud.secret_value("p", "pdt-report-env")


SETTINGS = {"vault": "pdtvault"}


def azure_answers(monkeypatch, statuses):
    def open_url(request, timeout):
        status = statuses.pop(0)
        if status == 200:
            return io.BytesIO(b'{"value": "{\\"A\\": \\"1\\"}"}')
        raise urllib.error.HTTPError(request.full_url, status, "no", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(deploy_azure, "access_token", lambda resource="": "t")
    monkeypatch.setattr(deploy_azure.READ_OPENER, "open", open_url)
    monkeypatch.setattr(deploy_azure.time, "sleep", lambda seconds: None)


@pytest.mark.parametrize(("statuses", "value"), [([403, 403, 200], '{"A": "1"}'), ([404], None)])
def test_azure_reads_the_secret_once_the_role_reaches_the_vault(monkeypatch, statuses, value):
    azure_answers(monkeypatch, statuses)
    assert deploy_azure.granted_secret_value(SETTINGS, "pdt-report") == value


def test_azure_stops_when_the_secret_stays_refused_and_names_the_role(monkeypatch, capsys):
    azure_answers(monkeypatch, [403, 403, 403, 403])
    with pytest.raises(SystemExit):
        deploy_azure.granted_secret_value(SETTINGS, "pdt-report")
    out = " ".join(capsys.readouterr().out.split())
    assert "needs the role Key Vault Secrets Officer on Key Vault pdtvault" in out


def test_azure_reads_a_secret_the_plan_could_not_read_again_and_keeps_the_registration(
        ci, monkeypatch):
    settings = managed_services.settings()
    module = deploy_azure_container_apps
    fake_deploy(monkeypatch, EXISTING)
    monkeypatch.setattr(managed_services, "settings", lambda: settings)
    written = []
    monkeypatch.setattr(module, "gather_secrets", lambda app: {"TOKEN": "new"})
    monkeypatch.setattr(module, "secret_state", lambda *args: (True, None))
    monkeypatch.setattr(module, "granted_secret_value", lambda settings, sid: HELD)
    monkeypatch.setattr(module, "ensure_secret",
                        lambda settings, sid, values, *args: written.append(values))
    assert module.deploy(APP, True) == 0
    assert written[0][autoidm.ID_ENV] == REGISTRATION[autoidm.ID_ENV]
    assert written[0]["TOKEN"] == "new"
