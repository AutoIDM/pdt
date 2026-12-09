"""The web profile on Azure: a Container App behind built-in authentication, with the storage
sidecar. No test needs Azure or the network: every az call is patched."""

import argparse
import datetime
import json

import pytest

from pdt import config, deploy_azure, deploy_azure_web as web_az
from pdt.profiles import web

SETTINGS = {
    "subscription": "sub-1", "resource_group": "pdt", "region": "eastus", "suffix": "abc1234def",
    "registry": "pdtabc1234def", "identity": "pdt-runner", "vault": "pdt-abc1234def",
    "workspace": "pdt-logs", "tenant": "tenant-1",
    "environment": deploy_azure.Environment("pdt-shared", "pdt-eastus", True), "token": "t",
}
IDENTITY = ("/subscriptions/sub-1/resourceGroups/pdt/providers/Microsoft.ManagedIdentity"
            "/userAssignedIdentities/pdt-runner")
STORE = deploy_azure.store_settings(SETTINGS)
WEB_APP = """\
app_profile: web
web:
  port: 80
auth:
  provider: microsoft
  allowed_domains: [example.com]
storage:
  enabled: false
  read: [github-data]
"""


@pytest.fixture
def site(project):
    from conftest import add_app
    add_app(project, "github-data", "schedule: hourly\n")
    folder = project / "site"
    folder.mkdir()
    (folder / "Dockerfile").write_text("FROM nginx:alpine\n")
    (folder / "config.yml").write_text(WEB_APP)
    return project


def site_app(text=WEB_APP):
    (config.find_project() / "site" / "config.yml").write_text(text)
    return config.merged_app("site")


def body_for(app, auth_secret="s3cret", sync="pdtabc1234def.azurecr.io/pdt-storage-sync@sha256:aa"):
    return web_az.app_body(SETTINGS, app, "pdt-site-1234567", "pdtabc1234def.azurecr.io/site@sha256:bb",
                           sync, IDENTITY, "https://vault/secrets/pdt-site-env/v1", STORE,
                           "f" * 32, "e" * 32, "https://pdt-site-1234567.nice.eastus.azurecontainerapps.io/",
                           auth_secret)


def test_the_app_body_has_the_app_the_sidecar_and_the_shared_volume(site):
    body = body_for(site_app())
    props = body["properties"]
    assert props["configuration"]["ingress"] == {"external": True, "targetPort": 80,
                                                 "transport": "auto", "allowInsecure": False}
    assert props["configuration"]["activeRevisionsMode"] == "Single"
    assert body["identity"]["type"] == "SystemAssigned,UserAssigned"
    assert IDENTITY in body["identity"]["userAssignedIdentities"]
    assert body["tags"] == {"managed-by": "pdt", "pdt-app": "site", "pdt-build": "f" * 32,
                            "pdt-sync-build": "e" * 32}
    assert [secret["name"] for secret in props["configuration"]["secrets"]] == [
        "pdt-env", "microsoft-provider-authentication-secret"]
    app_container, sidecar = props["template"]["containers"]
    env = {var["name"]: var.get("value", f"secret:{var.get('secretRef')}")
           for var in app_container["env"]}
    assert env["PDT_PORT"] == "80"
    assert env["PDT_URL"] == "https://pdt-site-1234567.nice.eastus.azurecontainerapps.io/"
    assert env["PDT_ENV_JSON"] == "secret:pdt-env"
    assert env["PDT_STORAGE_READ_DIR"] == "/pdt/storage"
    assert json.loads(env["PDT_STORAGE_READ_URLS"]) == {
        "github-data": deploy_azure.store_url(STORE, "github-data")}
    assert "PDT_STORAGE_URL" not in env
    assert app_container["probes"][0]["httpGet"] == {"path": "/", "port": 80}
    assert app_container["volumeMounts"] == sidecar["volumeMounts"] == [
        {"volumeName": "pdt-storage", "mountPath": "/pdt/storage"}]
    assert sidecar["name"] == "storage-sync" and sidecar["image"].endswith("pdt-storage-sync@sha256:aa")
    assert sidecar["resources"] == {"cpu": 0.25, "memory": "0.5Gi"}
    assert app_container["resources"] == {"cpu": 0.5, "memory": "1Gi"}
    assert props["template"]["volumes"] == [{"name": "pdt-storage", "storageType": "EmptyDir"}]
    assert props["template"]["scale"] == {"minReplicas": 0, "maxReplicas": 2}


def test_a_public_app_without_storage_read_has_one_container_and_no_auth_secret(site):
    app = site_app("app_profile: web\nauth: public\n")
    body = web_az.app_body(SETTINGS, app, "pdt-site-1234567", "img", None, IDENTITY, None, STORE,
                           "f" * 32, "", "https://x/", None)
    props = body["properties"]
    assert len(props["template"]["containers"]) == 1
    assert props["configuration"]["secrets"] == [] and props["template"]["volumes"] == []
    assert "pdt-sync-build" not in body["tags"]
    env = {var["name"]: var["value"] for var in props["template"]["containers"][0]["env"]}
    assert env == {"PDT_PORT": "8080", "PDT_URL": "https://x/", "PDT_STORAGE_URL":
                   deploy_azure.store_url(STORE, "site")}
    lines = [str(line) for line in web_az.auth_plan(app, "https://x/", "pdt-site-1234567")]
    assert len(lines) == 1 and "to everyone" in lines[0]


def test_azure_s_own_shape_of_the_body_compares_equal(site):
    body = body_for(site_app())
    returned = json.loads(json.dumps(body))
    returned["identity"]["type"] = "SystemAssigned, UserAssigned"
    returned["identity"]["userAssignedIdentities"] = {IDENTITY.lower(): {"clientId": "c"}}
    returned["properties"]["template"]["containers"][0]["resources"]["memory"] = "1.0Gi"
    returned["properties"]["template"]["containers"][0]["resources"]["cpu"] = "0.5"
    returned["properties"]["configuration"]["secrets"][1] = {
        "name": "microsoft-provider-authentication-secret"}
    returned["properties"]["provisioningState"] = "Succeeded"
    returned["tags"]["extra"] = "ignored"
    assert web_az.normalized_app(returned) == web_az.normalized_app(body)
    returned["properties"]["configuration"]["ingress"]["targetPort"] = 81
    assert web_az.normalized_app(returned) != web_az.normalized_app(body)


def test_microsoft_sign_in_registers_the_app_and_points_easy_auth_at_it(site, monkeypatch):
    app = site_app()
    calls = []
    monkeypatch.setattr(web_az, "run_quiet", lambda *args, **kw: calls.append(args) or "")
    monkeypatch.setattr(web_az, "az_tsv", lambda *args: calls.append(args) or "new-secret")
    answers = {("ad", "app", "list"): [], ("ad", "app", "create"): {"appId": "app-1"},
               ("ad", "sp", "show"): None}
    monkeypatch.setattr(web_az, "az_json", lambda *args: calls.append(args) or answers[args[:3]])
    url = "https://pdt-site-1234567.nice.eastus.azurecontainerapps.io/"
    assert web_az.ensure_registration("pdt-site-1234567", url) == ("app-1", "new-secret")
    web_az.configure_auth(SETTINGS, app, "pdt-site-1234567", "app-1")
    heads = [call[:4] for call in calls]
    assert heads == [
        ("ad", "app", "list", "--display-name"),
        ("ad", "app", "create", "--display-name"),
        ("ad", "sp", "show", "--id"),
        ("ad", "sp", "create", "--id"),
        ("ad", "app", "credential", "reset"),
        ("containerapp", "auth", "microsoft", "update"),
        ("containerapp", "auth", "update", "--name"),
    ]
    create = calls[1]
    assert create[create.index("--web-redirect-uris") + 1] == url + ".auth/login/aad/callback"
    assert "AzureADMyOrg" in create
    microsoft = calls[5]
    assert microsoft[microsoft.index("--client-secret-name") + 1] == \
        "microsoft-provider-authentication-secret"
    assert microsoft[microsoft.index("--tenant-id") + 1] == "tenant-1"
    update = calls[6]
    assert update[update.index("--redirect-provider") + 1] == "azureactivedirectory"
    assert update[update.index("--unauthenticated-client-action") + 1] == "RedirectToLoginPage"
    assert update[update.index("--enabled") + 1] == "true"


def test_an_existing_registration_is_reused_and_its_redirect_uri_refreshed(site, monkeypatch):
    calls = []
    monkeypatch.setattr(web_az, "run_quiet", lambda *args, **kw: calls.append(args) or "")
    monkeypatch.setattr(web_az, "az_tsv", lambda *args: "s")
    answers = {("ad", "app", "list"): [{"appId": "app-9"}], ("ad", "sp", "show"): {"id": "sp"}}
    monkeypatch.setattr(web_az, "az_json", lambda *args: answers[args[:3]])
    assert web_az.ensure_registration("pdt-site-1234567", "https://x/") == ("app-9", "s")
    assert [call[:3] for call in calls] == [("ad", "app", "update")]


def test_google_sign_in_uses_the_oauth_client_from_the_env(site, monkeypatch):
    app = site_app(WEB_APP.replace("provider: microsoft", "provider: google"))
    monkeypatch.setenv("PDT_AUTH_CLIENT_ID", "client-id")
    monkeypatch.setenv("PDT_AUTH_CLIENT_SECRET", "client-secret")
    calls = []
    monkeypatch.setattr(web_az, "run_quiet", lambda *args, **kw: calls.append(args) or "")
    web_az.configure_auth(SETTINGS, app, "pdt-site-1234567", None)
    assert [call[:4] for call in calls] == [("containerapp", "auth", "google", "update"),
                                           ("containerapp", "auth", "update", "--name")]
    google = calls[0]
    assert google[google.index("--client-id") + 1] == "client-id"
    assert google[google.index("--client-secret-name") + 1] == "google-provider-authentication-secret"
    assert calls[1][calls[1].index("--redirect-provider") + 1] == "google"
    body = body_for(app, auth_secret="client-secret")
    assert body["properties"]["configuration"]["secrets"][1] == {
        "name": "google-provider-authentication-secret", "value": "client-secret"}
    lines = [str(line) for line in web_az.auth_plan(app, "https://x/", "pdt-site-1234567")]
    assert "https://x/.auth/login/google/callback" in lines[0]
    assert any("allowed_domains" in line and "not enforced" in line for line in lines)


def test_a_public_app_turns_the_gate_off(site, monkeypatch):
    app = site_app("app_profile: web\nauth: public\n")
    calls = []
    monkeypatch.setattr(web_az, "run_quiet", lambda *args, **kw: calls.append(args) or "")
    web_az.configure_auth(SETTINGS, app, "pdt-site-1234567", None)
    assert calls == [("containerapp", "auth", "update", "--name", "pdt-site-1234567",
                      "--resource-group", "pdt", "--enabled", "false", "--yes")]


def test_run_command_hands_a_web_app_to_the_web_module(site, monkeypatch):
    app = site_app()
    calls = []
    monkeypatch.setattr(web_az, "command",
                        lambda app, name, rest, yes, plan: calls.append((app["name"], name, plan)) or 0)
    args = argparse.Namespace(command="deploy", app="site", rest=[], yes=False, plan=True)
    assert deploy_azure.run_command(app, args) == 0
    assert calls == [("site", "deploy", True)]


def test_pause_disables_the_ingress_and_unpause_enables_it(site, monkeypatch, capsys):
    app = site_app()
    calls = []
    monkeypatch.setattr(web_az, "run_quiet", lambda *args, **kw: calls.append(args) or "")
    monkeypatch.setattr(web_az, "app_resource", lambda settings, name: {"name": name})
    name = web_az.job_name(SETTINGS, "site")
    assert web_az.pause(app, SETTINGS, True) == 0
    assert calls[-1] == ("containerapp", "ingress", "disable", "--name", name,
                         "--resource-group", "pdt")
    assert "Paused site" in capsys.readouterr().out
    assert web_az.pause(app, SETTINGS, False) == 0
    assert calls[-1][:3] == ("containerapp", "ingress", "enable")
    assert calls[-1][calls[-1].index("--target-port") + 1] == "80"


def test_the_url_and_the_redirect_uri_come_from_the_environment_domain():
    environment = {"properties": {"defaultDomain": "nicepond-1234.eastus.azurecontainerapps.io"}}
    assert web_az.default_domain(environment) == "nicepond-1234.eastus.azurecontainerapps.io"
    assert web_az.default_domain(None) == ""
    url = web_az.site_url("pdt-site-1234567", web_az.default_domain(environment))
    assert url == "https://pdt-site-1234567.nicepond-1234.eastus.azurecontainerapps.io/"
    assert web_az.site_url("pdt-site-1234567", "") == ""
    assert web_az.redirect_uri(url, "microsoft") == url + ".auth/login/aad/callback"
    assert web_az.redirect_uri(url, "google") == url + ".auth/login/google/callback"


def test_the_read_condition_names_every_folder():
    condition = web_az.read_condition(["a", "b"])
    assert "StringStartsWith 'a/'" in condition and "StringStartsWith 'b/'" in condition
    assert "write" not in condition


def test_revisions_are_the_runs_and_the_active_one_is_running():
    active = {"name": "pdt-site--r2", "properties": {"createdTime": "2026-11-12T10:00:00+00:00",
                                                     "active": True, "runningState": "Running"}}
    old = {"name": "pdt-site--r1", "properties": {"createdTime": "2026-11-11T10:00:00+00:00",
                                                  "active": False, "runningState": "Stopped"}}
    bad = {"name": "pdt-site--r3", "properties": {"createdTime": "2026-11-12T11:00:00+00:00",
                                                  "active": True, "runningState": "Failed"}}
    assert web_az.revision_run(active).status == "running"
    assert web_az.revision_run(active).ended is None
    assert web_az.revision_run(old).status == "succeeded"
    assert web_az.revision_run(old).ended == datetime.datetime.fromisoformat("2026-11-11T10:00:00+00:00")
    assert web_az.revision_run(bad).status == "failed"


def test_the_gate_env_is_required_for_google_sign_in_on_azure(site):
    app = site_app(WEB_APP.replace("provider: microsoft", "provider: google"))
    assert web.required_env(app) == ["PDT_AUTH_CLIENT_ID", "PDT_AUTH_CLIENT_SECRET"]
    assert web.required_env(site_app()) == []
    assert config.validate_app("site") == []
