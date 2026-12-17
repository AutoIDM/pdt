import copy
import io
import json
import urllib.error
import urllib.parse
import urllib.response

import pytest

from pdt import deploy_azure, sizes
from pdt import deploy_azure_container_apps as azure

SETTINGS = {"resource_group": "pdt", "subscription": "sub-1", "registry": "pdtregistry",
            "environment": deploy_azure.Environment("pdt-shared", "pdt-eastus2", True)}
JOB = "pdt-report-1234567"
IDENTITY = "/subscriptions/sub-1/resourceGroups/pdt/providers/Microsoft.ManagedIdentity/userAssignedIdentities/pdt-runner"
IMAGE = "pdtregistry.azurecr.io/report@sha256:aaa"
SECRET = "https://pdt-vault.vault.azure.net/secrets/pdt-report"
STORAGE = "abfs://pdt-data@pdtdata.dfs.core.windows.net/report/"
FINGERPRINT = "f" * 32

# A job as `az containerapp job show` returns it after a deploy: Azure's own forms of the
# values deploy sent (ids in lower case, "1Gi", 0.5, a space in the identity type).
CURRENT = {
    "identity": {
        "type": "SystemAssigned, UserAssigned",
        "principalId": "job-principal",
        "userAssignedIdentities": {IDENTITY.replace("resourceGroups", "resourcegroups"): {
            "clientId": "client", "principalId": "runner-principal"}},
    },
    "name": JOB,
    "tags": {"managed-by": "pdt", "pdt-app": "report", "pdt-build": FINGERPRINT},
    "properties": {
        "provisioningState": "Succeeded",
        "configuration": {
            "triggerType": "Schedule", "replicaTimeout": 1800, "replicaRetryLimit": 0,
            "manualTriggerConfig": None, "eventTriggerConfig": None,
            "scheduleTriggerConfig": {"cronExpression": "0 0 * * *", "parallelism": 1,
                                      "replicaCompletionCount": 1},
            "registries": [{"server": "pdtregistry.azurecr.io", "username": "",
                            "passwordSecretRef": "",
                            "identity": IDENTITY.replace("resourceGroups", "resourcegroups")}],
            "secrets": [{"name": "pdt-env", "keyVaultUrl": SECRET,
                         "identity": IDENTITY.replace("resourceGroups", "resourcegroups")}],
        },
        "template": {"containers": [{
            "name": JOB, "image": IMAGE,
            "env": [{"name": "PDT_ENV_JSON", "secretRef": "pdt-env"},
                    {"name": "PDT_ENV_SECRET_RESOURCE", "value": SECRET},
                    {"name": "PDT_STORAGE_URL", "value": STORAGE}],
            "resources": {"cpu": 0.5, "memory": "1Gi", "ephemeralStorage": ""},
        }], "initContainers": None, "volumes": None},
    },
}


def body(**changes):
    args = {"registry": "pdtregistry", "job": JOB, "image": IMAGE, "cron": "0 0 * * *",
            "identity_id": IDENTITY, "secret_uri": SECRET, "storage_url": STORAGE,
            "app_name": "report", "fingerprint": FINGERPRINT,
            "size": sizes.default("azure")} | changes
    return azure.job_body(**args)


def changed(path, value):
    current = copy.deepcopy(CURRENT)
    *parents, last = path
    target = current
    for key in parents:
        target = target[key]
    target[last] = value
    return current


CONFIG = ("properties", "configuration")
CONTAINER = ("properties", "template", "containers", 0)
OTHER_ID = IDENTITY.replace("pdt-runner", "someone-else")


class FakeAzure:
    def __init__(self, states=("InProgress", "Succeeded"), resource=None):
        self.calls = []
        self.states = iter(states)
        self.resource = resource

    def run_quiet(self, *args, **kwargs):
        self.calls.append(args)
        if args[:3] == ("rest", "--method", "get"):
            resource = copy.deepcopy(self.resource)
            resource["properties"]["provisioningState"] = next(self.states)
            return json.dumps(resource)
        return ""

    def writes(self):
        return [call for call in self.calls if call[:3] != ("rest", "--method", "get")]


def reconcile(monkeypatch, current, fake=None, **changes):
    fake = fake or FakeAzure(resource=body(**changes))
    monkeypatch.setattr(azure, "run_quiet", fake.run_quiet)
    monkeypatch.setattr(azure.time, "sleep", lambda seconds: None)
    args = {"image": IMAGE, "cron": "0 0 * * *", "identity_id": IDENTITY, "secret_uri": SECRET,
            "storage_url": STORAGE, "fingerprint": FINGERPRINT} | changes
    azure.reconcile_job(SETTINGS, JOB, args["image"], args["cron"], args["identity_id"],
                        args["secret_uri"], args["storage_url"], current, "report",
                        args["fingerprint"], sizes.default("azure"))
    return fake


def test_an_unchanged_job_is_not_written(monkeypatch, capsys):
    fake = reconcile(monkeypatch, CURRENT)
    assert fake.calls == []
    assert f"Container Apps Job {JOB} is unchanged; skipped the update." in capsys.readouterr().out


@pytest.mark.parametrize("path, value", [
    (CONTAINER + ("image",), "pdtregistry.azurecr.io/report@sha256:bbb"),
    (CONFIG + ("scheduleTriggerConfig", "cronExpression"), "0 7 * * *"),
    (CONTAINER + ("resources", "cpu"), 1.0),
    (CONTAINER + ("resources", "memory"), "2Gi"),
    (CONFIG + ("replicaTimeout",), 600),
    (CONFIG + ("replicaRetryLimit",), 1),
    (CONFIG + ("scheduleTriggerConfig", "parallelism"), 2),
    (CONFIG + ("scheduleTriggerConfig", "replicaCompletionCount"), 2),
    (CONTAINER + ("env",), [{"name": "PDT_STORAGE_URL", "value": STORAGE}]),
    (CONTAINER + ("env", 2, "value"), "abfs://other/"),
    (CONFIG + ("secrets", 0, "keyVaultUrl"), SECRET + "-old"),
    (CONFIG + ("secrets", 0, "identity"), OTHER_ID),
    (CONFIG + ("secrets",), None),
    (CONFIG + ("registries", 0, "server"), "other.azurecr.io"),
    (CONFIG + ("registries", 0, "identity"), OTHER_ID),
    (CONFIG + ("registries",), []),
    (("identity", "type"), "SystemAssigned"),
    (("identity", "userAssignedIdentities"), {OTHER_ID: {}}),
    (("tags", "pdt-build"), "0" * 32),
])
def test_a_changed_field_is_written_in_one_patch(monkeypatch, path, value):
    fake = reconcile(monkeypatch, changed(path, value))
    [write] = fake.writes()
    assert write[:5] == ("rest", "--method", "patch", "--url", azure.job_url(SETTINGS, JOB))
    assert json.loads(write[write.index("--body") + 1]) == body()


def test_a_removed_secret_is_written_with_no_secrets_and_no_secret_env(monkeypatch):
    fake = reconcile(monkeypatch, CURRENT, secret_uri=None)
    [write] = fake.writes()
    sent = json.loads(write[write.index("--body") + 1])
    assert sent["properties"]["configuration"]["secrets"] == []
    assert sent["properties"]["template"]["containers"][0]["env"] == [
        {"name": "PDT_STORAGE_URL", "value": STORAGE}]


@pytest.mark.parametrize("path, value", [
    (CONTAINER + ("resources", "cpu"), "0.5"),
    (CONTAINER + ("resources", "memory"), "1.0Gi"),
    (CONFIG + ("registries", 0, "identity"), IDENTITY.upper()),
    (("identity", "type"), "SystemAssigned,UserAssigned"),
    (CONTAINER + ("env", 0), {"name": "PDT_ENV_JSON", "secretRef": "pdt-env", "value": ""}),
    (("tags", "pdt-deploy"), "a" * 32),
])
def test_the_same_setting_in_another_form_is_not_written(monkeypatch, path, value):
    assert reconcile(monkeypatch, changed(path, value)).calls == []


@pytest.mark.parametrize("path, value", [
    (CONTAINER + ("resources", "memory"), "1024Mi"),
    (CONTAINER + ("resources", "cpu"), "half"),
    (CONTAINER + ("resources",), {}),
])
def test_a_form_pdt_cannot_read_is_written(monkeypatch, path, value):
    assert len(reconcile(monkeypatch, changed(path, value)).writes()) == 1


def test_a_failed_update_stops_the_deploy(monkeypatch):
    fake = FakeAzure(states=("Failed",), resource=body(cron="0 7 * * *"))
    with pytest.raises(SystemExit):
        reconcile(monkeypatch, CURRENT, fake, cron="0 7 * * *")


def test_an_update_azure_never_shows_stops_with_what_differs(monkeypatch, capsys):
    fake = FakeAzure(states=["Succeeded"] * azure.JOB_UPDATE_POLLS, resource=CURRENT)
    with pytest.raises(SystemExit):
        reconcile(monkeypatch, CURRENT, fake, cron="0 7 * * *")
    out = capsys.readouterr().out
    assert "settings that differ: schedule" in out
    assert "updated: " not in out


def test_a_new_job_is_created_with_the_cli(monkeypatch):
    fake = reconcile(monkeypatch, None)
    [create] = fake.calls
    assert create[:3] == ("containerapp", "job", "create")
    assert create[create.index("--image") + 1] == IMAGE
    assert create[create.index("--env-vars") + 1:] == (
        "PDT_ENV_JSON=secretref:pdt-env", f"PDT_ENV_SECRET_RESOURCE={SECRET}",
        f"PDT_STORAGE_URL={STORAGE}")
    tags = create[create.index("--tags") + 1:create.index("--environment")]
    assert tags == ("managed-by=pdt", "pdt-app=report", f"pdt-build={FINGERPRINT}")


def registry(monkeypatch, answers: dict) -> None:
    monkeypatch.setattr(azure, "registry_reader",
                        lambda settings, repository: lambda path: answers[path])


def test_the_job_runs_the_amd64_manifest_of_a_pushed_index(monkeypatch):
    index = {"manifests": [
        {"digest": "sha256:attestation", "platform": {"architecture": "unknown", "os": "unknown"}},
        {"digest": "sha256:amd64", "platform": {"architecture": "amd64", "os": "linux"}}]}
    registry(monkeypatch, {"/v2/report/manifests/latest": index})
    assert azure.pushed_image(SETTINGS, "report") == "pdtregistry.azurecr.io/report@sha256:amd64"


def test_the_job_runs_the_tag_digest_of_a_pushed_manifest(monkeypatch):
    registry(monkeypatch, {"/v2/report/manifests/latest": {"layers": []},
                           "/acr/v1/report/_tags/latest": {"tag": {"digest": "sha256:single"}}})
    assert azure.pushed_image(SETTINGS, "report") == "pdtregistry.azurecr.io/report@sha256:single"


def test_the_registry_reads_with_a_token_made_from_the_arm_token(monkeypatch):
    sent = []

    def open_url(request, timeout):
        sent.append(request)
        path = request.full_url.removeprefix("https://pdtregistry.azurecr.io")
        if path.endswith("/manifests/sha256:gone"):
            raise urllib.error.HTTPError(request.full_url, 404, "gone", {}, io.BytesIO(b"{}"))
        body = {"/oauth2/exchange": {"refresh_token": "refresh"},
                "/oauth2/token": {"access_token": "access"}}.get(path, {"layers": []})
        return urllib.response.addinfourl(io.BytesIO(json.dumps(body).encode()), {},
                                          request.full_url, 200)

    monkeypatch.setattr(deploy_azure.READ_OPENER, "open", open_url)
    read = azure.registry_reader(SETTINGS | {"token": "arm", "tenant": "tenant-1"}, "report")
    assert read("/v2/report/manifests/sha256:aaa") == {"layers": []}
    assert read("/v2/report/manifests/sha256:gone") is None
    exchange, token, *gets = sent
    assert urllib.parse.parse_qs(exchange.data.decode()) == {
        "service": ["pdtregistry.azurecr.io"], "grant_type": ["access_token"],
        "tenant": ["tenant-1"], "access_token": ["arm"]}
    assert urllib.parse.parse_qs(token.data.decode())["scope"] == [
        "repository:report:pull,metadata_read"]
    assert {request.get_header("Authorization") for request in gets} == {"Bearer access"}



def test_reconcile_returns_the_job_as_azure_holds_it_so_deploy_reads_it_no_more(monkeypatch):
    assert azure.reconcile_job(SETTINGS, JOB, IMAGE, "0 0 * * *", IDENTITY, SECRET, STORAGE,
                               CURRENT, "report", FINGERPRINT,
                               sizes.default("azure")) is CURRENT
    fake = FakeAzure(resource=body(cron="0 7 * * *"))
    monkeypatch.setattr(azure, "run_quiet", fake.run_quiet)
    monkeypatch.setattr(azure.time, "sleep", lambda seconds: None)
    updated = azure.reconcile_job(SETTINGS, JOB, IMAGE, "0 7 * * *", IDENTITY, SECRET, STORAGE,
                                  CURRENT, "report", FINGERPRINT,
                               sizes.default("azure"))
    assert updated["properties"]["provisioningState"] == "Succeeded"
    assert azure.normalized_job(updated) == azure.normalized_job(fake.resource)
    assert azure.reconcile_job(SETTINGS, JOB, IMAGE, "0 0 * * *", IDENTITY, SECRET, STORAGE,
                               None, "report", FINGERPRINT,
                               sizes.default("azure")) is None


def test_one_wait_line_shows_from_the_patch_through_the_poll(monkeypatch, capsys, waits):
    seen = []

    class Recording(FakeAzure):
        def run_quiet(self, *args, **kwargs):
            seen.append((args[2], list(waits), capsys.readouterr().err))
            return super().run_quiet(*args, **kwargs)

    reconcile(monkeypatch, CURRENT, Recording(resource=body(cron="0 7 * * *")), cron="0 7 * * *")
    wait = [f"updating: Container Apps Job [bold not dim]{JOB}[/]"]
    assert seen == [("patch", wait, f"updating: Container Apps Job {JOB}\n"),
                    ("get", wait, ""), ("get", wait, "")]


NOW = "2026-12-10T12:00:00.0000000Z"
MANIFESTS = {"manifests": [
    {"digest": "sha256:old-index", "tags": [], "createdTime": "2026-12-01T08:00:00.1234567Z"},
    {"digest": "sha256:old-amd64", "createdTime": "2026-12-01T08:00:00.1234567Z"},
    {"digest": "sha256:locked", "tags": [], "createdTime": "2026-12-01T08:00:00Z",
     "changeableAttributes": {"deleteEnabled": False}},
    {"digest": "sha256:amd64", "tags": [], "createdTime": "2026-12-02T08:00:00Z"},
    {"digest": "sha256:attestation", "tags": [], "createdTime": "2026-12-02T08:00:00Z"},
    {"digest": "sha256:job", "tags": [], "createdTime": "2026-12-02T08:00:00Z"},
    {"digest": "sha256:new", "tags": [], "createdTime": "2026-12-10T08:00:00Z"},
    {"digest": "sha256:index", "tags": ["latest"], "createdTime": "2026-12-02T08:00:00Z"}]}
INDEX = {"manifests": [{"digest": "sha256:attestation"}, {"digest": "sha256:amd64"}]}


def old_image_deletes(monkeypatch, fail_at: str = "") -> list[tuple[str, str, str]]:
    """Run delete_old_images on MANIFESTS at NOW: each (scope, method, path) of a delete."""
    registry(monkeypatch, {"/v2/report/manifests/latest": INDEX,
                           "/acr/v1/report/_manifests?orderby=timeasc": MANIFESTS})
    monkeypatch.setattr(azure, "registry_token",
                        lambda settings, repository, actions: f"{repository}:{actions}")

    class Clock(azure.datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(NOW[:19]).replace(tzinfo=tz)

    monkeypatch.setattr(azure.datetime, "datetime", Clock)
    sent = []

    def open_url(request, timeout):
        path = request.full_url.removeprefix("https://pdtregistry.azurecr.io")
        if path.endswith(fail_at or "never"):
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(b""))
        sent.append((request.get_header("Authorization"), request.get_method(), path))
        return urllib.response.addinfourl(io.BytesIO(b""), {}, request.full_url, 202)

    monkeypatch.setattr(deploy_azure.READ_OPENER, "open", open_url)
    azure.delete_old_images(SETTINGS, "report", "pdtregistry.azurecr.io/report@sha256:job")
    return sent


def test_only_old_manifests_that_no_tag_and_no_job_uses_are_deleted(monkeypatch):
    assert old_image_deletes(monkeypatch) == [
        ("Bearer report:delete", "DELETE", "/v2/report/manifests/sha256:old-index"),
        ("Bearer report:delete", "DELETE", "/v2/report/manifests/sha256:old-amd64")]


def test_a_refused_delete_stops_the_clean_up_and_not_the_deploy(monkeypatch, capsys):
    assert old_image_deletes(monkeypatch, fail_at="sha256:old-index") == []
    assert "kept the old images of report" in capsys.readouterr().out


def test_a_failed_registry_read_does_not_stop_the_deploy(monkeypatch, capsys):
    def refuse(settings, repository, actions):
        raise deploy_azure.ReadError(("acr", "manifest", "show"), "ERROR: 503 Unavailable")

    monkeypatch.setattr(azure, "registry_token", refuse)
    azure.delete_old_images(SETTINGS, "report", "pdtregistry.azurecr.io/report@sha256:job")
    assert "kept the old images of report" in capsys.readouterr().out


def test_a_repository_with_no_old_manifest_asks_for_no_delete_token(monkeypatch):
    monkeypatch.setitem(MANIFESTS, "manifests", MANIFESTS["manifests"][3:])
    assert old_image_deletes(monkeypatch) == []
    monkeypatch.setattr(azure, "registry_token", None)
    azure.delete_old_images(SETTINGS, "report", "pdtregistry.azurecr.io/report@sha256:job")
