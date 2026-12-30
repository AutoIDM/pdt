import base64
import hashlib
import json
import os
import subprocess
import urllib.error
from datetime import datetime, timezone

import pytest
from rich.text import Text

from conftest import add_app, built_image
from pdt import config, deploy, deploy_google_cloud as gc, deploy_google_cloud_web as gweb
from pdt.deploy_common import (
    BUILD_TAG, DEPLOY_TAG, FORCE_ENV, MAX_COST_ENV, OVER_COST, OWNER_TAG, REBUILD_ENV, SECRET_TAG,
    CostEstimate, encode_owner, target_labels)

PROJECT = "my-project"
REGION = "us-central1"
NUMBER = "123456789"
WEB_APP = """\
app_profile: web
web:
  port: 8050
  health_path: /healthz
  auth:
    provider: google
    allowed_domains: [example.com]
    allowed_groups: [sales@example.com]
storage:
  read: [warehouse]
env:
  required: [TOKEN]
"""
IMAGE = f"{REGION}-docker.pkg.dev/{PROJECT}/pdt/dashboard:latest"
AGENT = f"service-{NUMBER}@gcp-sa-iap.iam.gserviceaccount.com"
SA = f"pdt-web-dashboard@{PROJECT}.iam.gserviceaccount.com"


class FakeCloud:
    def __init__(self, found=None, pushed=(), members=()):
        self.found = found or {}
        self.pushed = set(pushed)
        self.members = list(members)
        self.calls = []
        self.apis = ()

    def run_quiet(self, *args, data=None, slow="", transient=None):
        self.calls.append(args)
        if args[:2] == ("projects", "describe"):
            return f"{NUMBER}\n"
        if args[:2] == ("auth", "print-access-token"):
            return "ya29.token\n"
        return ""

    def answer(self, args):
        for prefix, found in self.found.items():
            if args[:len(prefix)] == prefix:
                return found
        if args[:3] == ("iap", "web", "get-iam-policy"):
            return {"bindings": [{"role": gweb.IAP_ROLE, "members": self.members}]}
        return None

    def read_json_or_none(self, *args):
        self.calls.append(args)
        return self.answer(args)

    def describe_json(self, *args):
        self.calls.append(args)
        return self.answer(args)

    def gcloud(self, *args, data=None, slow=""):
        self.calls.append(args)
        found = self.answer(args)
        if found is None and args[2:3] == ("create",):
            return subprocess.CompletedProcess(args, 0, "", "")
        if found is None:
            return subprocess.CompletedProcess(args, 1, "", "ERROR: NOT_FOUND")
        return subprocess.CompletedProcess(args, 0, json.dumps(found), "")

    def pushed_image(self, image, project):
        return f"{image.rsplit(':', 1)[0]}@sha256:{'ab' * 4}" if image in self.pushed else None

    def ran(self, *prefix):
        return [call for call in self.calls if call[:len(prefix)] == prefix]


class FakeStore:
    url = "gs://pdt-data-x/dashboard/"

    def usage(self):
        return (0, 0)


@pytest.fixture
def google(project, monkeypatch):
    (project / "pdt.yml").write_text(
        f"platform:\n  provider: google-cloud\n  project: {PROJECT}\n  region: {REGION}\n")
    add_app(project, "warehouse", "schedule: hourly\n")
    monkeypatch.setenv("TOKEN", "secret")
    monkeypatch.delenv("PDT_ARTIFACT_REGISTRY_REPO", raising=False)
    monkeypatch.delenv("PDT_CLOUD_RUN_SERVICE_ACCOUNT", raising=False)
    monkeypatch.delenv(gweb.ENV_OAUTH_CLIENT_ID, raising=False)
    monkeypatch.delenv(gweb.ENV_OAUTH_CLIENT_SECRET, raising=False)
    return project


def fake_cloud(monkeypatch, fake: FakeCloud, secrets=None):
    monkeypatch.setattr(gc, "run_quiet", fake.run_quiet)
    monkeypatch.setattr(gc, "read_json_or_none", fake.read_json_or_none)
    monkeypatch.setattr(gc, "describe_json", fake.describe_json)
    monkeypatch.setattr(gc, "gcloud", fake.gcloud)
    monkeypatch.setattr(gc, "pushed_image", fake.pushed_image)
    monkeypatch.setattr(gc, "preflight", lambda app, project, assume_yes: PROJECT)
    monkeypatch.setattr(gc, "ensure_apis", lambda project, yes, apis: setattr(fake, "apis", apis))
    monkeypatch.setattr(gc, "service_accounts", lambda project: [])
    monkeypatch.setattr(gc, "deployer_store", lambda project, name: FakeStore())
    monkeypatch.setattr(gc, "build_image", lambda stage, image, region:
                        fake.calls.append(("docker", "build", image)) or fake.pushed.add(image))
    monkeypatch.setattr(gc, "list_json", lambda *args: [])
    monkeypatch.setattr(gc, "cloud_run_list", lambda project, kind: ([], [], ""))
    monkeypatch.setattr(gweb, "build_in_cloud", lambda app, builder, platform: False)
    monkeypatch.setattr(gweb, "ensure_image", built_image)
    monkeypatch.setattr(gweb, "gather_secrets", lambda app: {"TOKEN": "secret"}
                        if secrets is None else secrets)
    monkeypatch.setattr(gweb, "confirm", lambda actions, assume_yes, cost=None: True)
    monkeypatch.setattr(gweb, "fetch_json", lambda request, open_url=None: {"email": AGENT})
    monkeypatch.setattr(gweb.regions, "local_currency", lambda: "USD")
    monkeypatch.setattr(gweb, "CATALOG_WAITS", ())
    monkeypatch.setattr(gweb, "organization",
                        lambda project: gweb.Organization("example.com", {"example.com"}, True))
    return fake


def web_app(project, text=WEB_APP):
    add_app(project, "dashboard", text)
    return config.merged_app("dashboard")


def flag(args, name):
    return args[args.index(name) + 1]


def env_of(value: str) -> dict[str, str]:
    assert value.startswith("^|^")
    return dict(part.split("=", 1) for part in value[3:].split("|"))


def label_api(monkeypatch, fake, labels):
    puts = []

    def api(url, data=None, method=None):
        if url != gc.run_url("services", "pdt-dashboard", REGION, PROJECT):
            raise gc.ApiReadError(url)
        if method == "PUT":
            puts.append((json.loads(data)["metadata"]["labels"], [*fake.calls]))
            return {}
        return {"metadata": {"name": "pdt-dashboard", "labels": labels}}

    monkeypatch.setattr(gc, "api_json", api)
    monkeypatch.delenv(FORCE_ENV, raising=False)
    monkeypatch.delenv(REBUILD_ENV, raising=False)
    return puts


def target_of(app):
    return target_labels(app, "linux/amd64", {"TOKEN": "secret"},
                         {"project": PROJECT, "region": REGION, "repo": "pdt"})


def test_an_unchanged_web_app_reads_one_service_and_writes_nothing(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    app = web_app(google)
    monkeypatch.setattr(gweb, "build_in_cloud", lambda *args: pytest.fail("checked Docker"))
    monkeypatch.setattr(gc, "ensure_apis", lambda *args: pytest.fail("read the APIs"))
    puts = label_api(monkeypatch, fake, {"managed-by": "pdt", **target_of(app)})
    assert gweb.deploy(app, True) == 0
    assert fake.calls == [] and puts == []
    out = " ".join(capsys.readouterr().out.split())
    assert "dashboard is unchanged since its last deploy; nothing was changed." in out


def test_a_web_deploy_writes_the_label_after_the_sign_in_grants(google, monkeypatch):
    fake = fake_cloud(monkeypatch, FakeCloud())
    app = web_app(google)
    puts = label_api(monkeypatch, fake, {"managed-by": "pdt"})
    assert gweb.deploy(app, True) == 0
    [(written, before)] = puts
    assert written == {"managed-by": "pdt", **target_of(app)}
    assert list(before[-1][:3]) == ["iap", "web", "add-iam-policy-binding"]


def test_a_web_app_whose_env_values_changed_gets_the_full_deploy(google, monkeypatch):
    fake = fake_cloud(monkeypatch, FakeCloud())
    app = web_app(google)
    puts = label_api(monkeypatch, fake,
                     {"managed-by": "pdt", **target_of(app), SECRET_TAG: "0" * 32})
    assert gweb.deploy(app, True) == 0
    [(removed, _), (written, _)] = puts
    assert DEPLOY_TAG not in removed and SECRET_TAG not in removed
    assert written[SECRET_TAG] == target_of(app)[SECRET_TAG]
    assert [call for call in fake.calls if list(call[:3]) == ["run", "deploy", "pdt-dashboard"]]


def test_deploy_builds_the_service_behind_iap_with_a_mounted_read_folder(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    app = web_app(google)
    assert gweb.deploy(app, True) == 0
    assert gweb.IAP_API in fake.apis and gweb.RESOURCE_MANAGER_API in fake.apis
    assert "cloudscheduler.googleapis.com" not in fake.apis
    [deploy] = fake.ran("run", "deploy")
    assert deploy[2] == "pdt-dashboard"
    assert "--iap" in deploy and "--no-allow-unauthenticated" in deploy
    assert "--container" not in deploy and "--depends-on" not in deploy
    assert flag(deploy, "--execution-environment") == "gen2"
    assert flag(deploy, "--ingress") == "all" and flag(deploy, "--min-instances") == "0"
    assert flag(deploy, "--labels").startswith(f"managed-by=pdt,{BUILD_TAG}=")
    assert "--clear-volumes" in deploy and "--clear-volume-mounts" in deploy
    volume = flag(deploy, "--add-volume")
    assert volume.startswith("name=read-warehouse,type=cloud-storage,bucket=pdt-data-")
    assert volume.endswith(",readonly=true,mount-options=only-dir=warehouse")
    assert flag(deploy, "--add-volume-mount") == "volume=read-warehouse,mount-path=/pdt/storage/warehouse"
    assert flag(deploy, "--port") == "8050"
    assert (flag(deploy, "--cpu"), flag(deploy, "--memory"), flag(deploy, "--max-instances"),
            flag(deploy, "--concurrency"), flag(deploy, "--timeout")) == \
        ("1", "512Mi", "3", "80", "300")
    assert flag(deploy, "--image").startswith(IMAGE.rsplit(":", 1)[0] + "@sha256:")
    assert flag(deploy, "--startup-probe") == (
        "httpGet.path=/healthz,httpGet.port=8050,periodSeconds=5,timeoutSeconds=5,failureThreshold=18")
    assert flag(deploy, "--service-account") == SA
    [create] = fake.ran("iam", "service-accounts", "create")
    assert create[3] == "pdt-web-dashboard" and flag(create, "--display-name") == "pdt web app dashboard"
    grants = fake.ran("storage", "managed-folders", "add-iam-policy-binding")
    grants += fake.ran("secrets", "add-iam-policy-binding")
    assert grants and all(flag(c, "--member") == f"serviceAccount:{SA}" for c in grants)
    assert flag(deploy, "--set-secrets") == "PDT_ENV_JSON=pdt-dashboard-env:latest"
    env = env_of(flag(deploy, "--set-env-vars"))
    assert env["PDT_PORT"] == "8050"
    assert env["PDT_URL"] == f"https://pdt-dashboard-{NUMBER}.{REGION}.run.app/"
    assert env["PDT_STORAGE_READ_DIR"] == "/pdt/storage"
    [(other, folder)] = json.loads(env["PDT_STORAGE_READ_URLS"]).items()
    assert other == "warehouse" and folder.startswith("gs://pdt-data-") and folder.endswith("/warehouse/")
    assert env["PDT_ENV_SECRET_RESOURCE"] == f"projects/{PROJECT}/secrets/pdt-dashboard-env"
    assert "PDT_STORAGE_URL" in env
    assert [call[2] for call in fake.ran("docker", "build")] == [IMAGE]
    reads = [c for c in fake.ran("storage", "managed-folders", "add-iam-policy-binding")
             if "/warehouse/" in c[3]]
    assert reads and flag(reads[0], "--role") == gc.READ_ROLE
    assert fake.ran("projects", "set-iam-policy") == []
    [invoker] = fake.ran("run", "services", "add-iam-policy-binding")
    assert flag(invoker, "--member") == f"serviceAccount:{AGENT}"
    adds = fake.ran("iap", "web", "add-iam-policy-binding")
    assert [flag(c, "--member") for c in adds] == ["domain:example.com", "group:sales@example.com"]
    assert all(flag(c, "--role") == gweb.IAP_ROLE and "--resource-type=cloud-run" in c
               for c in adds)
    assert fake.ran("iap", "web", "remove-iam-policy-binding") == []
    out = " ".join(capsys.readouterr().out.split())
    assert f"Deployed dashboard: https://pdt-dashboard-{NUMBER}.{REGION}.run.app/" in out


def test_a_service_with_the_old_sidecar_must_be_destroyed_first(google, monkeypatch, capsys):
    found = {("run", "services", "describe"): {
        "metadata": {"labels": {"managed-by": "pdt"}},
        "spec": {"template": {"spec": {"containers": [{"name": "app"}, {"name": "storage-sync"}]}}}}}
    fake_cloud(monkeypatch, FakeCloud(found=found))
    with pytest.raises(SystemExit):
        gweb.deploy(web_app(google), True)
    assert "pdt destroy dashboard" in capsys.readouterr().out


def test_web_resources_size_the_service(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    text = WEB_APP.replace("web:\n", "resources:\n  cpu: 2\n  memory: 2GiB\nweb:\n"
                                     "  timeout: 900\n  min_instances: 1\n"
                                     "  max_instances: 5\n  concurrency: 20\n", 1)
    assert gweb.deploy(web_app(google, text), True, plan_only=True) == 0
    assert gweb.deploy(web_app(google, text), True) == 0
    [deploy] = fake.ran("run", "deploy")
    assert (flag(deploy, "--cpu"), flag(deploy, "--memory"), flag(deploy, "--timeout")) == \
        ("2", "2048Mi", "900")
    assert (flag(deploy, "--min-instances"), flag(deploy, "--max-instances"),
            flag(deploy, "--concurrency")) == ("1", "5", "20")
    out = " ".join(capsys.readouterr().out.split())
    assert "2 vCPU / 2 GiB, 1 to 5 instances, 20 requests each, 900 s timeout" in out


def test_a_second_deploy_fixes_the_members(google, monkeypatch, capsys):
    found = {("run", "services", "describe"): {
        "metadata": {"labels": {"managed-by": "pdt", BUILD_TAG: "f" * 32}},
        "status": {"url": f"https://pdt-dashboard-{NUMBER}.{REGION}.run.app"}}}
    fake = fake_cloud(monkeypatch, FakeCloud(found=found, members=[
        "domain:old.example.com", "group:sales@example.com",
        "user:old@example.com", "serviceAccount:bot@example.iam.gserviceaccount.com"]))
    text = WEB_APP.replace("allowed_groups: [sales@example.com]",
                           "allowed_groups: [sales@example.com]\n    allowed_users: [ann@example.com]")
    assert gweb.deploy(web_app(google, text), True, plan_only=True) == 0
    assert gweb.deploy(web_app(google, text), True) == 0
    adds = fake.ran("iap", "web", "add-iam-policy-binding")
    removes = fake.ran("iap", "web", "remove-iam-policy-binding")
    assert [flag(c, "--member") for c in adds] == ["domain:example.com", "user:ann@example.com"]
    assert [flag(c, "--member") for c in removes] == ["domain:old.example.com", "user:old@example.com"]
    out = " ".join(capsys.readouterr().out.split())
    assert "update Cloud Run service pdt-dashboard" in out


def test_a_paused_app_deploys_stopped(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    assert gweb.deploy(web_app(google, WEB_APP + "pause: true\n"), True) == 0
    [deploy] = fake.ran("run", "deploy")
    assert flag(deploy, "--scaling") == "0" and flag(deploy, "--ingress") == "all"
    assert "pdt unpause dashboard" in " ".join(capsys.readouterr().out.split())


def test_the_plan_only_reads(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    monkeypatch.setattr(gweb, "confirm", lambda *a, **k: pytest.fail("asked"))
    assert gweb.deploy(web_app(google), True, plan_only=True) == 0
    assert fake.ran("run", "deploy") == [] and fake.ran("docker") == []
    out = " ".join(capsys.readouterr().out.split())
    assert "Identity-Aware Proxy in front of" in out
    assert "allow domain:example.com to enter" in out
    assert "mounted read-only at /pdt/storage/warehouse/" in out


def test_the_env_flag_keeps_commas_and_equals_signs_in_values():
    value = gc.env_flag([("A", "x,y"), ("B", '{"k": "v=1"}')])
    assert env_of(value) == {"A": "x,y", "B": '{"k": "v=1"}'}


def test_pause_stops_the_service_and_unpause_starts_it(google, monkeypatch, capsys):
    found = {("run", "services", "describe"): {"metadata": {"labels": {"managed-by": "pdt"}}}}
    fake = fake_cloud(monkeypatch, FakeCloud(found=found))
    app = web_app(google)
    assert gweb.pause(app, True, True) == 0
    assert gweb.pause(app, False, True) == 0
    updates = fake.ran("run", "services", "update")
    assert [flag(c, "--scaling") for c in updates] == ["0", "auto"]
    out = " ".join(capsys.readouterr().out.split())
    assert "Paused dashboard" in out and "Unpaused dashboard" in out


def test_pause_of_a_missing_service_says_deploy_first(google, monkeypatch, capsys):
    fake_cloud(monkeypatch, FakeCloud())
    with pytest.raises(SystemExit):
        gweb.pause(web_app(google), True, True)
    assert "pdt deploy dashboard" in capsys.readouterr().out


def test_run_deployed_opens_the_deployed_url(google, monkeypatch, capsys):
    fake_cloud(monkeypatch, FakeCloud())
    opened = []
    monkeypatch.setattr(gweb.webbrowser, "open", opened.append)
    assert gweb.start(web_app(google), True) == 0
    assert opened == [f"https://pdt-dashboard-{NUMBER}.{REGION}.run.app/"]


def test_main_hands_a_web_app_to_the_web_module(google, monkeypatch):
    web_app(google)
    calls = []
    monkeypatch.setattr(gc.sys, "argv", ["deploy_google_cloud.py", "pause", "dashboard"])
    monkeypatch.setattr(gweb, "command",
                        lambda app, name, rest, yes, plan: calls.append((app["name"], name)) or 0)
    assert gc.main() == 0
    assert calls == [("dashboard", "pause")]


def test_main_keeps_a_job_on_the_job_path(google, monkeypatch):
    monkeypatch.setattr(gc.sys, "argv", ["deploy_google_cloud.py", "pause", "warehouse"])
    monkeypatch.setattr(gweb, "command", lambda *a: pytest.fail("web module"))
    monkeypatch.setattr(gc, "pause", lambda app, paused, yes: 7)
    assert gc.main() == 7


def test_the_deployed_service_is_one_run(monkeypatch):
    service = {"metadata": {"creationTimestamp": "2026-11-01T10:00:00Z"},
               "status": {"conditions": [{"type": "Ready", "status": "True",
                                          "lastTransitionTime": "2026-11-12T10:00:00Z"}]}}
    revision = {"metadata": {"creationTimestamp": "2026-11-12T10:00:00Z"}}
    service["status"]["latestCreatedRevisionName"] = "pdt-dashboard-00002-abc"
    monkeypatch.setattr(gc, "read_json_or_none", lambda *args:
                        revision if args[:2] == ("run", "revisions") else service)
    [run] = gweb.deployed_runs(PROJECT, REGION, "pdt-dashboard")
    assert run.id == "pdt-dashboard" and run.status == "running" and run.ended is None
    assert run.started == datetime(2026, 11, 12, 10, tzinfo=timezone.utc)
    service["metadata"]["annotations"] = {gweb.SCALING_MODE: "manual", gweb.MANUAL_COUNT: "0"}
    [run] = gweb.deployed_runs(PROJECT, REGION, "pdt-dashboard")
    assert run.status == "stopped"
    monkeypatch.setattr(gc, "read_json_or_none", lambda *args: None)
    assert gweb.deployed_runs(PROJECT, REGION, "pdt-dashboard") == []


def test_the_service_run_has_the_url_of_this_app_s_service(monkeypatch):
    def describe(*args):
        service = args[3]
        return {"metadata": {"creationTimestamp": "2026-11-01T10:00:00Z"},
                "status": {"url": f"https://{service}-x7k2-uc.a.run.app",
                           "urls": [f"https://{service}-{NUMBER}.{REGION}.run.app",
                                    f"https://{service}-x7k2-uc.a.run.app"]}}

    monkeypatch.setattr(gc, "read_json_or_none", describe)
    [run] = gweb.deployed_runs(PROJECT, REGION, gweb.service_name("dashboard"))
    assert run.url == gweb.service_url("dashboard", NUMBER, REGION)


def test_read_lines_reads_the_output_and_both_system_logs_of_the_service(monkeypatch):
    seen = []
    output = [{"timestamp": "2026-11-12T10:00:00Z", "textPayload": "Starting new instance",
               "logName": "projects/p/logs/run.googleapis.com%2F%2Fvar%2Flog%2Fsystem"},
              {"timestamp": "2026-11-12T10:00:01Z", "textPayload": "Probe passed",
               "logName": "projects/p/logs/run.googleapis.com%2Fvarlog%2Fsystem"},
              {"timestamp": "2026-11-12T10:00:02Z", "textPayload": "GET / 200",
               "logName": "projects/p/logs/run.googleapis.com%2Fstderr"}]

    def gcloud(*args):
        seen.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps(output), "")

    monkeypatch.setattr(gc, "gcloud", gcloud)
    lines = gweb.read_lines(PROJECT, "pdt-dashboard")
    assert [line.message for line in lines] == [
        "[system] Starting new instance", "[system] Probe passed", "GET / 200"]
    [query] = seen
    assert 'resource.labels.service_name="pdt-dashboard"' in query[2]
    assert "revision_name" not in query[2]
    assert 'log_id("run.googleapis.com//var/log/system")' in query[2]
    assert 'log_id("run.googleapis.com/varlog/system")' in query[2]


def test_an_account_of_the_same_name_not_made_by_pdt_stops_the_deploy(google, monkeypatch,
                                                                       capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    monkeypatch.setattr(gc, "service_accounts", lambda project:
                        [{"email": SA, "displayName": "someone else's"}])
    with pytest.raises(SystemExit):
        gweb.deploy(web_app(google), True)
    assert fake.ran("run", "deploy") == []
    assert "not managed by PDT" in capsys.readouterr().out


def test_a_long_app_name_gets_an_account_id_of_30_characters():
    assert gweb.service_account_id("dashboard") == "pdt-web-dashboard"
    long_a = gweb.service_account_id("quarterly-revenue-dashboard-east")
    long_b = gweb.service_account_id("quarterly-revenue-dashboard-west")
    assert len(long_a) == 30 and long_a.startswith("pdt-web-quarterly-revenue")
    assert long_a != long_b


def test_destroy_with_nothing_deployed_removes_nothing(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    assert gweb.destroy(web_app(google), True) == 0
    assert fake.ran("run", "services", "delete") == []
    assert "Nothing to remove for dashboard" in " ".join(capsys.readouterr().out.split())


BUILDER = gc.builder_email(PROJECT)
RUNNER = f"pdt-runner@{PROJECT}.iam.gserviceaccount.com"
SECRET_ROLES = ["roles/secretmanager.secretAccessor", "roles/secretmanager.secretVersionManager"]


def run_item(region, account, job=False, name="pdt-dashboard", reads=()):
    volumes = [{"name": other, "csi": {"driver": "gcsfuse.run.googleapis.com", "volumeAttributes": {
        "bucketName": "pdt-data-x", "mountOptions": f"only-dir={other}"}}} for other in reads]
    template = {"spec": {"serviceAccountName": account, "volumes": volumes}}
    return {"metadata": {"name": name, "labels": {
                "managed-by": "pdt", "cloud.googleapis.com/location": region}},
            "spec": {"template": {"spec": {"template": template}} if job else template}}


def region_destroy(google, monkeypatch, services=(), jobs=(), unreachable=()):
    managed = {"labels": {"managed-by": "pdt"}}
    found = {("run", "services", "describe"): {"metadata": managed},
             ("secrets", "describe"): managed,
             ("secrets", "get-iam-policy"): {"bindings": [
                 {"role": role, "members": [f"serviceAccount:{SA}"]} for role in SECRET_ROLES]},
             ("artifacts", "repositories", "describe"): managed,
             ("storage", "buckets", "describe"): managed,
             ("storage", "managed-folders", "get-iam-policy"): {"bindings": [
                 {"role": gc.READ_ROLE, "members": [f"serviceAccount:{SA}"]},
                 {"role": gc.STORE_ROLE, "members": [f"serviceAccount:{SA}"]}]}}
    fake = fake_cloud(monkeypatch, FakeCloud(found=found))
    listed = {"services": [run_item(REGION, SA), *services], "jobs": list(jobs)}
    monkeypatch.setattr(gc, "cloud_run_list", lambda project, kind: (
        listed[kind], list(unreachable), ""))
    monkeypatch.setattr(gc, "list_json", lambda *args: (
        [item for item in listed[args[1]] if gc.run_job_identity(item)[1] == REGION]
        if args[0] == "run"
        else [{"name": "warehouse/"}, {"name": "dashboard/"}] if args[1] == "managed-folders"
        else [{"package": f"x/{PROJECT}/pdt/dashboard"}]))
    monkeypatch.setattr(gweb, "warn_if_locked", lambda store, name: None)
    monkeypatch.setattr(gc, "service_account_or_none", lambda project, email: {
        "email": email, "displayName": gc.BUILDER_DISPLAY_NAME if email == BUILDER
        else "pdt web app dashboard"})
    assert gweb.destroy(web_app(google), True) == 0
    assert len(fake.ran("run", "services", "delete")) == 1
    return fake


def test_destroy_removes_the_service_the_secret_the_image_and_the_grants(google, monkeypatch,
                                                                        capsys):
    fake = region_destroy(google, monkeypatch)
    deleted = fake.ran("iam", "service-accounts", "delete")
    assert [call[3] for call in deleted] == [SA, BUILDER]
    removes = fake.ran("storage", "managed-folders", "remove-iam-policy-binding")
    assert fake.calls.index(deleted[0]) > max(fake.calls.index(c) for c in removes)
    assert any("/warehouse/" in c[3] and flag(c, "--role") == gc.READ_ROLE for c in removes)
    assert any("/dashboard/" in c[3] and flag(c, "--role") == gc.STORE_ROLE for c in removes)
    assert fake.ran("secrets", "delete") != []
    assert fake.ran("artifacts", "docker", "images", "delete") == []
    assert fake.ran("artifacts", "repositories", "delete") != []
    assert fake.ran("storage", "rm") != []
    out = " ".join(capsys.readouterr().out.split())
    assert "Removed dashboard from project my-project" in out
    assert "bucket pdt-data-" in out


def test_destroy_keeps_what_the_app_in_another_region_uses(google, monkeypatch, capsys):
    fake = region_destroy(google, monkeypatch,
                          services=[run_item("europe-west1", SA, reads=["warehouse"])])
    assert fake.ran("iam", "service-accounts", "delete") == []
    assert fake.ran("secrets", "delete") == []
    assert fake.ran("secrets", "remove-iam-policy-binding") == []
    assert fake.ran("storage", "managed-folders", "remove-iam-policy-binding") == []
    assert fake.ran("storage", "rm") == []
    out = " ".join(capsys.readouterr().out.split())
    assert "Cloud Run service pdt-dashboard (europe-west1)" in out
    assert "Secret Manager secret pdt-dashboard-env" in out
    assert f"service account {SA}" in out
    assert f"service account {BUILDER}" in out
    assert f"bucket {gc.build_bucket(PROJECT)}" in out


def test_an_incomplete_list_of_other_regions_keeps_every_shared_resource(google, monkeypatch,
                                                                         capsys):
    fake = region_destroy(google, monkeypatch, unreachable=["europe-west1"])
    assert fake.ran("iam", "service-accounts", "delete") == []
    assert fake.ran("secrets", "delete") == []
    assert fake.ran("secrets", "remove-iam-policy-binding") == []
    assert fake.ran("storage", "managed-folders", "remove-iam-policy-binding") == []
    assert fake.ran("storage", "rm") == []
    out = " ".join(capsys.readouterr().out.split())
    assert ("The list of Cloud Run jobs and services in other regions is incomplete "
            "(no answer from europe-west1)") in out
    assert f"service account {SA}" in out and "Secret Manager secret pdt-dashboard-env" in out
    assert f"service account {BUILDER}" in out


def test_a_job_of_the_same_name_elsewhere_keeps_the_secret_but_not_the_web_access(
        google, monkeypatch, capsys):
    fake = region_destroy(google, monkeypatch, jobs=[run_item("europe-west1", RUNNER, job=True)])
    assert fake.ran("secrets", "delete") == []
    removed = fake.ran("secrets", "remove-iam-policy-binding")
    assert [(flag(call, "--member"), flag(call, "--role")) for call in removed] == [
        (f"serviceAccount:{SA}", role) for role in SECRET_ROLES]
    [delete] = fake.ran("iam", "service-accounts", "delete")
    assert delete[3] == SA and fake.calls.index(delete) > fake.calls.index(removed[-1])
    out = " ".join(capsys.readouterr().out.split())
    assert "Cloud Run job pdt-dashboard (europe-west1)" in out


def test_destroy_keeps_the_account_a_job_of_the_same_name_and_region_runs_as(google,
                                                                             monkeypatch):
    fake = region_destroy(google, monkeypatch, jobs=[run_item(REGION, SA, job=True)])
    assert fake.ran("iam", "service-accounts", "delete") == []
    assert fake.ran("secrets", "delete") == []


def test_destroy_keeps_the_read_grant_a_job_mounts(google, monkeypatch):
    fake = region_destroy(google, monkeypatch, jobs=[
        run_item(REGION, SA, job=True, name="pdt-worker", reads=["warehouse"])])
    removes = fake.ran("storage", "managed-folders", "remove-iam-policy-binding")
    assert [(c[3].rstrip("/").rsplit("/", 1)[-1], flag(c, "--role")) for c in removes] == [
        ("dashboard", gc.STORE_ROLE)]


def test_destroy_keeps_the_account_another_app_runs_as(google, monkeypatch):
    fake = region_destroy(google, monkeypatch,
                          jobs=[run_item(REGION, SA, job=True, name="pdt-worker")])
    assert fake.ran("iam", "service-accounts", "delete") == []
    assert fake.ran("secrets", "delete") != []
    removes = fake.ran("storage", "managed-folders", "remove-iam-policy-binding")
    assert any("/dashboard/" in c[3] and flag(c, "--role") == gc.STORE_ROLE for c in removes)
    assert any("/warehouse/" in c[3] and flag(c, "--role") == gc.READ_ROLE for c in removes)


def test_destroy_removes_a_read_grant_the_app_elsewhere_does_not_mount(google, monkeypatch):
    fake = region_destroy(google, monkeypatch, services=[run_item("europe-west1", SA)])
    removes = fake.ran("storage", "managed-folders", "remove-iam-policy-binding")
    assert [(c[3].rstrip("/").rsplit("/", 1)[-1], flag(c, "--role")) for c in removes] == [
        ("warehouse", gc.READ_ROLE)]
    assert fake.ran("iam", "service-accounts", "delete") == []


def test_a_failed_read_of_the_secret_policy_keeps_the_access(google, monkeypatch, capsys):
    denied = subprocess.CompletedProcess([], 1, "", "ERROR: PERMISSION_DENIED: getIamPolicy")
    monkeypatch.setattr(gc, "gcloud", lambda *args, **kwargs: denied)
    assert gc.secret_roles(PROJECT, "pdt-dashboard-env", SA) is None
    monkeypatch.setattr(gc, "secret_roles", lambda project, sid, sa: None)
    fake = region_destroy(google, monkeypatch, jobs=[run_item("europe-west1", RUNNER, job=True)])
    assert fake.ran("secrets", "remove-iam-policy-binding") == []
    assert fake.ran("secrets", "delete") == []
    assert fake.ran("iam", "service-accounts", "delete") == []
    assert fake.ran("storage", "managed-folders", "remove-iam-policy-binding") == []
    out = " ".join(capsys.readouterr().out.split())
    assert "PERMISSION_DENIED" in out
    assert f"Reading who may use secret pdt-dashboard-env failed; keeping {SA} and its access" in out


def test_an_unreadable_folder_policy_keeps_the_account_and_all_its_access(google, monkeypatch,
                                                                           capsys):
    monkeypatch.setattr(gc, "held_reads", lambda bucket, sa, own: ([], "warehouse"))
    fake = region_destroy(google, monkeypatch)
    assert fake.ran("secrets", "remove-iam-policy-binding") == []
    assert fake.ran("storage", "managed-folders", "remove-iam-policy-binding") == []
    assert fake.ran("storage", "buckets", "remove-iam-policy-binding") == []
    assert SA not in [call[3] for call in fake.ran("iam", "service-accounts", "delete")]
    out = " ".join(capsys.readouterr().out.split())
    assert f"/warehouse/ failed; keeping {SA} and its access" in out


PRICES = {gweb.CPU_SKU: 0.000024, gweb.MEMORY_SKU: 0.0000025, gweb.MIN_CPU_SKU: 0.0000025,
          gweb.MIN_MEMORY_SKU: 0.0000025, gweb.REQUESTS_SKU: 0.0000004, gweb.REGISTRY_SKU: 0.10}
SECOND = 1 * 0.000024 + 0.5 * 0.0000025


def priced(monkeypatch):
    monkeypatch.setattr(gweb, "cached_price", lambda provider, region, currency, query, read, *a:
                        (PRICES[query.split(": ", 1)[1]], "s"))
    monkeypatch.setattr(gweb.regions, "local_currency", lambda: "USD")


def test_a_new_app_is_priced_from_the_default_visits(monkeypatch):
    priced(monkeypatch)
    app = {"auth": {"provider": "google"}, "web": {}}
    cost = gweb.cost_estimate(app, "p", "us-central1", None, int(0.8 * 1024 ** 3))
    labels = dict(cost.items)
    [(label, amount)] = [item for item in cost.items if item[0].startswith("Cloud Run:")]
    assert label == "Cloud Run: 53 min a month (new app)"
    assert round(amount, 4) == round(7 * (20 * 21.7 + 2 * 8.7) * SECOND, 4)
    assert round(labels["Artifact Registry: 0.80 GiB of images, shared (0.5 GiB free)"], 2) == 0.03
    assert labels["Identity-Aware Proxy"] == 0.0
    assert not any("idle" in label for label in labels)


def test_a_deployed_app_is_priced_from_its_measured_use(monkeypatch):
    priced(monkeypatch)
    use = gweb.Use(weekday_seconds=83.5, weekday_requests=30, weekdays=1.0)
    app = {"auth": {"provider": "google"}, "web": {"min_instances": 1}}
    cost = gweb.cost_estimate(app, "p", "us-central1", use)
    [(label, amount)] = [item for item in cost.items if item[0].startswith("Cloud Run:")]
    assert label == "Cloud Run: 31 min a month (measured)"
    assert round(amount, 4) == round((83.5 * 21.7 + 8.35 * 8.7) * SECOND, 4)
    idle = dict(cost.items)["1 idle instance(s) kept running"]
    assert round(idle, 2) == round(730 * 3600 * (0.0000025 + 0.5 * 0.0000025), 2)


def test_a_catalog_that_fails_once_is_read_again(monkeypatch):
    priced(monkeypatch)
    real, waits = gweb.cached_price, []
    calls = iter([LookupError("busy")])

    def flaky(*args):
        for error in calls:
            raise error
        return real(*args)
    monkeypatch.setattr(gweb, "cached_price", flaky)
    monkeypatch.setattr(gweb.time, "sleep", waits.append)
    app = {"auth": {"provider": "google"}, "web": {}}
    assert gweb.cost_estimate(app, "p", "us-central1") is not None
    assert waits == [0, gweb.CATALOG_WAITS[0]]


def test_a_catalog_that_never_answers_gives_no_estimate(monkeypatch, capsys):
    priced(monkeypatch)
    waits = []

    def refused(*args):
        raise LookupError("no answer")
    monkeypatch.setattr(gweb, "cached_price", refused)
    monkeypatch.setattr(gweb.time, "sleep", waits.append)
    app = {"auth": {"provider": "google"}, "web": {}}
    assert gweb.cost_estimate(app, "p", "us-central1") is None
    assert waits == [0, *gweb.CATALOG_WAITS]
    assert "No cost estimate" in capsys.readouterr().out


def test_measured_use_splits_weekdays_from_weekend_days(monkeypatch):
    monkeypatch.setattr(gc, "run_quiet", lambda *a, **k: "token")
    friday = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)
    sums = {"container/billable_instance_time": {datetime(2026, 11, 13, 13, tzinfo=timezone.utc): 10.0,
                                                  datetime(2026, 11, 14, 10, tzinfo=timezone.utc): 4.0},
            "request_count": {datetime(2026, 11, 13, 13, tzinfo=timezone.utc): 3.0}}
    monkeypatch.setattr(gweb, "hourly", lambda project, service, metric, start, end, token:
                        sums[metric])
    use = gweb.measured_use("p", "pdt-dashboard", friday,
                            now=datetime(2026, 11, 15, 0, tzinfo=timezone.utc))
    assert (use.weekday_seconds, use.weekday_requests, use.weekend_seconds) == (10.0, 3.0, 4.0)
    assert round(use.weekdays, 3) == 0.5 and round(use.weekend_days, 3) == 1.0


def test_a_deploy_sets_the_clean_up_policy_once(google, monkeypatch):
    fake = fake_cloud(monkeypatch, FakeCloud())
    assert gweb.deploy(web_app(google), True) == 0
    [policy] = fake.ran("artifacts", "repositories", "set-cleanup-policies")
    assert "--no-dry-run" in policy
    policies = {name: {**policy, "id": name} for name, policy in gc.CLEANUP_POLICIES_SET.items()}
    repository = {"labels": {"managed-by": "pdt"}, "cleanupPolicies": policies}
    fake = fake_cloud(monkeypatch, FakeCloud(found={("artifacts", "repositories", "describe"):
                                                    repository}))
    assert gweb.deploy(web_app(google), True) == 0
    assert fake.ran("artifacts", "repositories", "set-cleanup-policies") == []


def test_a_redeploy_removes_grants_the_config_no_longer_names(google, monkeypatch, capsys):
    found = {("storage", "buckets", "describe"): {"labels": {"managed-by": "pdt"}},
             ("storage", "managed-folders", "get-iam-policy"): {"bindings": [
                 {"role": gc.READ_ROLE, "members": [f"serviceAccount:{SA}"]},
                 {"role": gc.STORE_ROLE, "members": [f"serviceAccount:{SA}"]}]}}
    fake = fake_cloud(monkeypatch, FakeCloud(found=found))
    monkeypatch.setattr(gc, "list_json", lambda *args: (
        [{"name": "warehouse/"}, {"name": "old-source/"}, {"name": "dashboard/"}]
        if args[1] == "managed-folders" else []))
    text = WEB_APP.replace("storage:\n  read: [warehouse]\n",
                           "storage:\n  enabled: false\n  read: [warehouse]\n")
    assert gweb.deploy(web_app(google, text), True) == 0
    removes = fake.ran("storage", "managed-folders", "remove-iam-policy-binding")
    assert [(c[3].rsplit("/", 2)[-2], flag(c, "--role")) for c in removes] == [
        ("old-source", gc.READ_ROLE), ("dashboard", gc.STORE_ROLE)]


def test_the_accounts_the_managed_sign_in_cannot_serve():
    app = {"auth": {"allowed_domains": ["example.com", "Second.example", "partner.example"]}}
    listed = gweb.Organization("example.com", {"example.com", "second.example"}, True)
    assert gweb.audience_problems(app, listed) == ([
        "partner.example is not a domain of the project's organization (example.com), so its "
        "accounts cannot sign in"], [])
    unlisted = gweb.Organization("example.com", {"example.com", "second.example"}, False)
    stops, cautions = gweb.audience_problems(app, unlisted)
    assert stops == [] and len(cautions) == 1 and cautions[0].startswith("partner.example ")
    stops, cautions = gweb.audience_problems(app, gweb.Organization("", set(), True))
    assert "no organization" in stops[0] and cautions == []
    stops, cautions = gweb.audience_problems(app, None)
    assert stops == [] and "may not read" in cautions[0]


def test_the_organization_holds_every_domain_the_directory_lists(monkeypatch):
    answers = {("projects", "get-ancestors"): '[{"id": "p", "type": "project"}, '
                                              '{"id": "1", "type": "organization"}]',
               ("organizations", "describe"): '{"displayName": "example.com", '
                                              '"owner": {"directoryCustomerId": "C1"}}',
               ("auth", "list"): "deployer@second.example\n"}
    monkeypatch.setattr(gc, "gcloud", lambda *args, **kw: subprocess.CompletedProcess(
        args, 0, answers[args[:2]], ""))
    monkeypatch.setattr(gc, "run_quiet", lambda *args: "token")
    monkeypatch.setattr(gweb, "fetch_json", lambda request, open_url=None: {"domains": [
        {"domainName": "example.com"}, {"domainName": "Third.example"}]})
    assert gweb.organization("p") == gweb.Organization(
        "example.com", {"example.com", "third.example"}, True)

    def refused(request, open_url=None):
        raise urllib.error.HTTPError(request.full_url, 403, "scope", {}, None)
    monkeypatch.setattr(gweb, "fetch_json", refused)
    assert gweb.organization("p") == gweb.Organization(
        "example.com", {"example.com", "second.example"}, False)


def test_a_domain_outside_the_organization_stops_the_deploy_before_any_change(google, monkeypatch,
                                                                            capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    monkeypatch.setattr(gweb, "organization",
                        lambda project: gweb.Organization("other.example", {"other.example"}, True))
    with pytest.raises(SystemExit):
        gweb.deploy(web_app(google), True)
    assert fake.ran("iam", "service-accounts", "create") == []
    assert fake.ran("run", "deploy") == []
    assert "example.com is not a domain of the project's organization" in capsys.readouterr().out

def test_a_clean_up_policy_with_the_right_names_but_other_rules_is_set_again():
    policies = {name: {**policy, "id": name} for name, policy in gc.CLEANUP_POLICIES_SET.items()}
    assert gc.cleanup_policies_set({"cleanupPolicies": policies})
    policies["pdt-keep-newest"]["mostRecentVersions"] = {"keepCount": 1}
    assert not gc.cleanup_policies_set({"cleanupPolicies": policies})


def test_a_web_app_deployed_earlier_as_a_job_must_be_destroyed_as_a_job_first(google, monkeypatch,
                                                                              capsys):
    found = {("run", "jobs", "describe"): {"metadata": {"labels": {"managed-by": "pdt"}}}}
    fake = fake_cloud(monkeypatch, FakeCloud(found=found))
    with pytest.raises(SystemExit):
        gweb.deploy(web_app(google), True)
    assert fake.ran("run", "deploy") == []
    out = " ".join(capsys.readouterr().out.split())
    assert "Cloud Run job pdt-dashboard is still deployed" in out
    assert "set app_profile: job and run pdt destroy dashboard" in out
    with pytest.raises(SystemExit):
        gweb.destroy(web_app(google), True)
    assert fake.ran("run", "services", "delete") == []


CLIENT_ID = "123-abc.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-not-a-real-secret"
SETTINGS_URL = (f"{gweb.IAP}/projects/{PROJECT}/iap_web/cloud_run-{REGION}/services/"
                "pdt-dashboard:iapSettings")


def iap_settings_api(monkeypatch, fake, held=None, refuse=0):
    """The IAP settings API: a read answers `held` as the service's oauthSettings, and each
    write is kept with the gcloud calls made before it. Any other URL falls back to gcloud."""
    writes = []

    def api(url, data=None, method=None):
        if url == SETTINGS_URL and method is None:
            return {"accessSettings": {"oauthSettings": held}} if held else {}
        if url.startswith(SETTINGS_URL + "?") and method == "PATCH":
            if refuse:
                raise gc.ApiReadError(url, refuse)
            writes.append((url, json.loads(data), [*fake.calls]))
            return {}
        raise gc.ApiReadError(url)

    monkeypatch.setattr(gc, "api_json", api)
    return writes


def own_client(monkeypatch):
    monkeypatch.setenv(gweb.ENV_OAUTH_CLIENT_ID, CLIENT_ID)
    monkeypatch.setenv(gweb.ENV_OAUTH_CLIENT_SECRET, CLIENT_SECRET)


def test_your_own_oauth_client_goes_on_before_the_members(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    monkeypatch.setattr(gweb, "organization", lambda project: pytest.fail("read the organization"))
    own_client(monkeypatch)
    writes = iap_settings_api(monkeypatch, fake)
    assert gweb.deploy(web_app(google), True, plan_only=True) == 0
    assert writes == []
    out = " ".join(capsys.readouterr().out.split())
    assert f"sign visitors in with your OAuth client {CLIENT_ID}" in out
    assert gweb.deploy(web_app(google), True) == 0
    [(url, body, before)] = writes
    # The mask starts at the request's iapSettings field, or Google answers HTTP 400.
    assert url.endswith("?updateMask=iapSettings.accessSettings.oauthSettings.clientId,"
                        "iapSettings.accessSettings.oauthSettings.clientSecret")
    assert body == {"name": f"projects/{PROJECT}/iap_web/cloud_run-{REGION}/services/"
                            "pdt-dashboard",
                    "accessSettings": {"oauthSettings": {"clientId": CLIENT_ID,
                                                         "clientSecret": CLIENT_SECRET}}}
    assert [call for call in before if list(call[:3]) == ["run", "deploy", "pdt-dashboard"]]
    assert not [call for call in before if call[:3] == ("iap", "web", "add-iam-policy-binding")]
    assert fake.ran("iap", "web", "add-iam-policy-binding")
    out = " ".join(capsys.readouterr().out.split())
    assert f"signing visitors in with OAuth client {CLIENT_ID}" in out
    assert CLIENT_SECRET not in out
    assert CLIENT_SECRET not in json.dumps(fake.calls)


def test_a_client_already_set_with_the_same_secret_is_not_set_again(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    own_client(monkeypatch)
    digest = hashlib.sha256(CLIENT_SECRET.encode()).digest()
    for held_hash in (digest.hex(), base64.b64encode(digest).decode()):
        writes = iap_settings_api(monkeypatch, fake, {"clientId": CLIENT_ID,
                                                      "clientSecretSha256": held_hash})
        assert gweb.deploy(web_app(google), True, plan_only=True) == 0
        assert gweb.deploy(web_app(google), True) == 0
        assert writes == []
        assert "sign visitors in with your OAuth client" not in capsys.readouterr().out
    writes = iap_settings_api(monkeypatch, fake, {"clientId": CLIENT_ID,
                                                  "clientSecretSha256": "0" * 64})
    assert gweb.deploy(web_app(google), True) == 0
    assert len(writes) == 1


def test_a_client_set_by_hand_stays_when_env_names_none(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    monkeypatch.setattr(gweb, "organization", lambda project: pytest.fail("read the organization"))
    writes = iap_settings_api(monkeypatch, fake, {"clientId": CLIENT_ID})
    assert gweb.deploy(web_app(google), True) == 0
    assert writes == []
    out = " ".join(capsys.readouterr().out.split())
    assert f"signs visitors in with OAuth client {CLIENT_ID}, which pdt.yml and .env do not name" in out


def test_one_of_the_two_oauth_values_stops_the_deploy(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    monkeypatch.setenv(gweb.ENV_OAUTH_CLIENT_ID, CLIENT_ID)
    with pytest.raises(SystemExit):
        gweb.deploy(web_app(google), True)
    assert fake.ran("run", "deploy") == []
    out = " ".join(capsys.readouterr().out.split())
    assert f"{gweb.ENV_OAUTH_CLIENT_SECRET} is not set" in out


def test_a_refused_client_names_the_role(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    own_client(monkeypatch)
    iap_settings_api(monkeypatch, fake, refuse=403)
    with pytest.raises(SystemExit):
        gweb.deploy(web_app(google), True)
    assert fake.ran("iap", "web", "add-iam-policy-binding") == []
    out = " ".join(capsys.readouterr().out.split())
    assert gweb.IAP_SETTINGS_ROLE in out and CLIENT_SECRET not in out


def test_the_deploy_label_holds_the_client_but_not_its_secret(google, monkeypatch):
    client = gweb.OAuthClient(CLIENT_ID, CLIENT_SECRET)
    assert client.fingerprint().startswith(CLIENT_ID + ":")
    assert CLIENT_SECRET not in client.fingerprint() and CLIENT_SECRET not in repr(client)
    assert client.fingerprint() != gweb.OAuthClient(CLIENT_ID, "other").fingerprint()
    fake = fake_cloud(monkeypatch, FakeCloud())
    app = web_app(google)
    with_client = target_labels(app, "linux/amd64", {"TOKEN": "secret"},
                                {"project": PROJECT, "region": REGION, "repo": "pdt",
                                 "oauth_client": client.fingerprint()})
    puts = label_api(monkeypatch, fake, {"managed-by": "pdt", **with_client})
    own_client(monkeypatch)
    assert gweb.deploy(app, True) == 0
    assert fake.calls == [] and puts == []
    monkeypatch.delenv(gweb.ENV_OAUTH_CLIENT_SECRET)
    monkeypatch.delenv(gweb.ENV_OAUTH_CLIENT_ID)
    assert gweb.deploy(app, True) == 0
    assert puts[-1][0][DEPLOY_TAG] == target_of(app)[DEPLOY_TAG] != with_client[DEPLOY_TAG]


def test_a_group_of_another_organization_is_a_caution(google, monkeypatch, capsys):
    app = {"auth": {"allowed_groups": ["staff@example.com", "dashboards@partner.example"]}}
    listed = gweb.Organization("example.com", {"example.com"}, True)
    assert gweb.audience_problems(app, listed) == ([], [
        "dashboards@partner.example is not a group of the project's organization "
        "(example.com), so its members from outside that organization cannot sign in"])
    stops, cautions = gweb.audience_problems(
        app, gweb.Organization("example.com", {"example.com"}, False))
    assert stops == [] and [c.split()[0] for c in cautions] == ["dashboards@partner.example"]
    fake_cloud(monkeypatch, FakeCloud())
    text = WEB_APP.replace("[sales@example.com]", "[dashboards@partner.example]")
    assert gweb.deploy(web_app(google, text), True, plan_only=True) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "dashboards@partner.example is not a group of the project's organization" in out
    assert "make your own OAuth client once" in out and gweb.ENV_OAUTH_CLIENT_ID in out


def test_platform_oauth_client_id_sets_the_client_and_wins_over_env(google, monkeypatch):
    (google / "pdt.yml").write_text(
        f"platform:\n  provider: google-cloud\n  project: {PROJECT}\n  region: {REGION}\n"
        f"  oauth_client_id: {CLIENT_ID}\n")
    monkeypatch.setenv(gweb.ENV_OAUTH_CLIENT_ID, "env-ignored.apps.googleusercontent.com")
    monkeypatch.setenv(gweb.ENV_OAUTH_CLIENT_SECRET, CLIENT_SECRET)
    fake = fake_cloud(monkeypatch, FakeCloud())
    writes = iap_settings_api(monkeypatch, fake)
    assert gweb.deploy(web_app(google), True) == 0
    assert len(writes) == 1
    assert writes[0][1]["accessSettings"]["oauthSettings"] == {
        "clientId": CLIENT_ID, "clientSecret": CLIENT_SECRET}


def test_allowed_users_outside_org_stop_without_own_client(google, monkeypatch):
    app = {"auth": {"allowed_users": ["ok@example.com", "guest@partner.example"]}}
    listed = gweb.Organization("example.com", {"example.com"}, True)
    assert gweb.audience_problems(app, listed) == ([
        "guest@partner.example is not an account of the project's organization "
        "(example.com), so it cannot sign in"], [])
    stops, cautions = gweb.audience_problems(
        app, gweb.Organization("example.com", {"example.com"}, False))
    assert stops == [] and [c.split()[0] for c in cautions] == ["guest@partner.example"]


def test_external_accounts_stops_non_interactively_without_a_client(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    monkeypatch.setattr(gc, "can_ask", lambda: False)
    text = WEB_APP.replace("provider: google", "provider: google\n    external_accounts: true")
    with pytest.raises(SystemExit):
        gweb.deploy(web_app(google, text), True)
    assert fake.ran("run", "deploy") == []
    out = " ".join(capsys.readouterr().out.split())
    assert "web.auth.external_accounts:" in out and "platform.oauth_client_id" in out


def test_external_accounts_guides_interactive_setup_and_saves_files(google, monkeypatch):
    fake = fake_cloud(monkeypatch, FakeCloud())
    writes = iap_settings_api(monkeypatch, fake)
    opened = []
    monkeypatch.setattr(gc, "can_ask", lambda: True)
    monkeypatch.setattr(gweb.console, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(gweb.webbrowser, "open", lambda url: opened.append(url) or True)
    monkeypatch.setattr(gweb.console, "ask", lambda prompt: CLIENT_ID)
    monkeypatch.setattr(gweb.console, "secret", lambda prompt: CLIENT_SECRET)
    monkeypatch.setattr(gweb.console, "read", lambda prompt: "")
    steps = []
    monkeypatch.setattr(gweb.console, "bullet", lambda text, indent=2: steps.append(text))
    monkeypatch.setattr(gweb.console, "command", lambda text, indent=2: steps.append(text))
    text = WEB_APP.replace("provider: google", "provider: google\n    external_accounts: true")
    assert gweb.deploy(web_app(google, text), False) == 0
    assert opened == [f"https://console.cloud.google.com/auth/overview?project={PROJECT}"]
    # Google makes the client ID only once the client is saved, so the IAP redirect URI,
    # which holds it, comes after the ID is pasted; the client starts with pdt run's URI.
    # Each URI is a line of its own, so it copies whole.
    said = " ".join(" ".join(steps).replace("[bold not dim]", "").replace("[/]", "").split())
    assert "<client id>" not in said
    local = "http://127.0.0.1:8050/_pdt/oauth/callback"
    iap = f"https://iap.googleapis.com/v1/oauth/clientIds/{CLIENT_ID}:handleRedirect"
    assert steps.index(local) < steps.index(iap)
    assert f'oauth_client_id: "{CLIENT_ID}"' in (google / "pdt.yml").read_text()
    env_text = (google / ".env").read_text()
    assert f"{gweb.ENV_OAUTH_CLIENT_SECRET}={CLIENT_SECRET}" in env_text
    if os.name != "nt":  # Windows has no owner-only file mode; the folder's access list decides
        assert (google / ".env").stat().st_mode & 0o777 == 0o600
    assert len(writes) == 1
    assert writes[0][1]["accessSettings"]["oauthSettings"] == {
        "clientId": CLIENT_ID, "clientSecret": CLIENT_SECRET}


def test_interactive_deploy_prompts_for_missing_oauth_secret(google, monkeypatch):
    (google / "pdt.yml").write_text(
        f"platform:\n  provider: google-cloud\n  project: {PROJECT}\n  region: {REGION}\n"
        f"  oauth_client_id: {CLIENT_ID}\n")
    fake = fake_cloud(monkeypatch, FakeCloud())
    writes = iap_settings_api(monkeypatch, fake)
    monkeypatch.setattr(gc, "can_ask", lambda: True)
    monkeypatch.setattr(gweb.console, "secret", lambda prompt: CLIENT_SECRET)
    assert gweb.deploy(web_app(google), False) == 0
    assert f"{gweb.ENV_OAUTH_CLIENT_SECRET}={CLIENT_SECRET}" in (google / ".env").read_text()
    assert len(writes) == 1


def test_a_refused_oauth_client_names_googles_reason_but_never_the_secret(monkeypatch, capsys):
    def api(url, data=None, method=None):
        raise gc.ApiReadError(url, 400, f"Invalid OAuth client secret {CLIENT_SECRET} for client")

    monkeypatch.setattr(gc, "api_json", api)
    with pytest.raises(SystemExit):
        gweb.write_oauth(PROJECT, REGION, "pdt-web", gweb.OAuthClient(CLIENT_ID, CLIENT_SECRET))
    captured = capsys.readouterr()
    said = " ".join((captured.out + captured.err).split())
    assert "HTTP 400: Invalid OAuth client secret *** for client" in said
    assert CLIENT_SECRET not in said


def test_the_message_of_a_google_api_error_is_kept():
    import io
    import urllib.error
    body = io.BytesIO(json.dumps({"error": {"code": 400, "message": "Bad\n  client"}}).encode())
    exc = urllib.error.HTTPError("https://iap.googleapis.com/x", 400, "Bad Request", {}, body)
    assert gc.error_message(exc) == "Bad client"
    assert gc.error_message(urllib.error.HTTPError("u", 400, "x", {}, io.BytesIO(b"<html>"))) == ""


def test_a_secret_google_refuses_stops_the_deploy_before_any_change(google, monkeypatch, capsys):
    from pdt import google_oauth
    fake = fake_cloud(monkeypatch, FakeCloud())
    own_client(monkeypatch)
    writes = iap_settings_api(monkeypatch, fake)
    monkeypatch.setattr(google_oauth, "_token_error", lambda body: "invalid_client")
    with pytest.raises(SystemExit):
        gweb.deploy(web_app(google), True)
    assert writes == [] and fake.ran("run", "deploy") == []
    out = " ".join(capsys.readouterr().out.split())
    assert "client secret in .env is not the secret of the OAuth client" in out
    assert CLIENT_SECRET not in out


def test_a_missing_iap_redirect_uri_warns_and_the_deploy_goes_on(google, monkeypatch, capsys):
    from pdt import google_oauth
    fake = fake_cloud(monkeypatch, FakeCloud())
    own_client(monkeypatch)
    iap_settings_api(monkeypatch, fake)
    mismatch = ("https://accounts.google.com/signin/oauth/error?authError="
                "ChVyZWRpcmVjdF91cmlfbWlzbWF0Y2gSBXdvcmRz")
    monkeypatch.setattr(google_oauth, "_location", lambda url: mismatch)
    assert gweb.deploy(web_app(google), True) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert (f"does not list the authorized redirect URI https://iap.googleapis.com/v1/oauth/"
            f"clientIds/{CLIENT_ID}:handleRedirect") in out
    assert "redirect_uri_mismatch" in out


def test_setup_asks_google_until_the_client_lists_the_iap_redirect_uri(monkeypatch):
    from pdt import google_oauth
    answers = iter(["redirect_uri_mismatch", ""])
    monkeypatch.setattr(google_oauth, "redirect_error", lambda client, uri: next(answers))
    prompts = []
    monkeypatch.setattr(gweb.console, "read", prompts.append)
    monkeypatch.setattr(gweb.console, "confirm", lambda *a, **k: True)
    done = []
    monkeypatch.setattr(gweb.console, "done", done.append)
    gweb.wait_for_redirect(CLIENT_ID, gweb.oauth_redirect(CLIENT_ID))
    assert len(prompts) == 2 and done == ["Google lists the redirect URI on the client."]


DOMAIN = "dashboards.example.com"
DOMAIN_APP = WEB_APP.replace("web:\n", f"web:\n  domain: {DOMAIN}\n", 1)
MAPPINGS = f"/projects/{PROJECT}/locations/{REGION}/domainmappings"
WAITING = ("Waiting for certificate provisioning. You must configure your DNS records for "
           "certificate issuance to begin.")


def mapping(name=DOMAIN, route="pdt-dashboard", managed=True, ready=False):
    return {"metadata": {"name": name, "labels": {"managed-by": "pdt"} if managed else {}},
            "spec": {"routeName": route},
            "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "Unknown"}]}}


class FakeDomains:
    """The Cloud Run Admin API of domain mappings; any other API read fails, as in conftest."""

    def __init__(self, mappings=(), verified=("example.com",), refuse="", dns=None,
                 https=("sign-in", "https://accounts.google.com/o/oauth2/v2/auth")):
        self.https = https
        self.mappings = {gweb.mapping_name(item): item for item in mappings}
        # (name, kind) -> the values public DNS holds; a name not listed has no records.
        self.dns = dns or {}
        self.verified = list(verified)
        self.refuse = refuse
        self.writes = []

    def api(self, url, data=None, method=None):
        if not url.startswith(gweb.RUN_V1):
            raise gc.ApiReadError(url)
        path = url[len(gweb.RUN_V1):]
        if "/authorizeddomains" in path:
            return {"domains": [{"id": item} for item in self.verified]}
        if path == MAPPINGS and data is None:
            return {"items": list(self.mappings.values())}
        if path == MAPPINGS:
            body = json.loads(data)
            self.writes.append(("create", body))
            ready = ({"type": "Ready", "status": "False", "reason": "MappingAlreadyExists",
                      "message": self.refuse} if self.refuse else
                     {"type": "Ready", "status": "Unknown"})
            self.mappings[body["metadata"]["name"]] = {**body, "status": {
                "conditions": [ready, {"type": "CertificateProvisioned", "status": "Unknown",
                                       "message": WAITING}],
                "resourceRecords": [] if self.refuse else [
                    {"name": "dashboards", "rrdata": "ghs.googlehosted.com.", "type": "CNAME"}]}}
            return body
        name = path[len(MAPPINGS) + 1:]
        if method == "DELETE":
            self.writes.append(("delete", name))
            self.mappings.pop(name, None)
            return {}
        return self.mappings.get(name)


def planned(monkeypatch) -> list[str]:
    """The plan lines the deploy or destroy asked about, as plain text."""
    lines = []
    monkeypatch.setattr(gweb, "confirm", lambda actions, assume_yes, cost=None:
                        lines.extend(" ".join(Text.from_markup(str(item)).plain.split())
                                     for item in actions) or True)
    return lines


def domains_api(monkeypatch, domains: FakeDomains) -> FakeDomains:
    monkeypatch.setattr(gc, "api_json", domains.api)
    monkeypatch.setattr(gweb, "MAPPING_WAITS", ())
    monkeypatch.setattr(gweb, "dns_answers",
                        lambda name, kind: list(domains.dns.get((name, kind), [])))
    monkeypatch.setattr(gweb, "https_answer", lambda name: domains.https)
    return domains


def test_web_domain_maps_the_domain_after_the_service_and_prints_its_dns_record(
        google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    domains = domains_api(monkeypatch, FakeDomains())
    plan = planned(monkeypatch)
    assert gweb.deploy(web_app(google, DOMAIN_APP), True) == 0
    assert any(f"serve the app at https://{DOMAIN}/ too: map {DOMAIN} to pdt-dashboard" in line
               for line in plan)
    [(kind, body)] = domains.writes
    assert kind == "create"
    assert body["metadata"]["name"] == DOMAIN and body["spec"]["routeName"] == "pdt-dashboard"
    assert body["metadata"]["labels"] == {"managed-by": "pdt"}
    assert body["metadata"]["annotations"] == {gweb.LAUNCH_STAGE: "BETA"}
    [deploy] = fake.ran("run", "deploy")
    assert env_of(flag(deploy, "--set-env-vars"))["PDT_URL"] == f"https://{DOMAIN}/"
    out = " ".join(capsys.readouterr().out.split())
    assert f"Deployed dashboard: https://{DOMAIN}/" in out
    assert f"DNS: {DOMAIN} has no CNAME record yet" in out
    assert f"Google's progress: https://console.cloud.google.com/run/domains?project={PROJECT}" in out
    assert "CNAME record, name dashboards, value ghs.googlehosted.com." in out
    assert "Run pdt deploy dashboard again to check it; it changes nothing" in out
    assert f"Until then the app is at https://pdt-dashboard-{NUMBER}.{REGION}.run.app/" in out


def test_the_plan_of_a_web_domain_maps_nothing(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    domains = domains_api(monkeypatch, FakeDomains(verified=()))
    assert gweb.deploy(web_app(google, DOMAIN_APP), True, plan_only=True) == 0
    assert domains.writes == [] and fake.ran("run", "deploy") == []
    out = " ".join(capsys.readouterr().out.split())
    assert f"map {DOMAIN} to pdt-dashboard (Cloud Run domain mapping, a Preview feature" in out
    assert "the deploy asks you to verify it first" in out


def test_a_domain_that_already_serves_the_app_is_kept(google, monkeypatch, capsys):
    fake_cloud(monkeypatch, FakeCloud())
    domains = domains_api(monkeypatch, FakeDomains([mapping(ready=True)], verified=()))
    plan = planned(monkeypatch)
    assert gweb.deploy(web_app(google, DOMAIN_APP), True) == 0
    assert domains.writes == []
    assert f"use existing domain mapping {DOMAIN}" in plan
    out = " ".join(capsys.readouterr().out.split())
    assert f"https://{DOMAIN}/ is live: it sends a visitor who is not signed in to Google's" in out
    assert "CNAME" not in out


@pytest.mark.parametrize("found, why", [
    (mapping(route="pdt-other"), "already mapped to Cloud Run service pdt-other"),
    (mapping(managed=False), "which pdt did not map"),
])
def test_a_domain_mapped_elsewhere_stops_the_deploy_before_any_change(
        google, monkeypatch, capsys, found, why):
    fake = fake_cloud(monkeypatch, FakeCloud())
    domains = domains_api(monkeypatch, FakeDomains([found]))
    with pytest.raises(SystemExit):
        gweb.deploy(web_app(google, DOMAIN_APP), True)
    assert domains.writes == [] and fake.ran("run", "deploy") == []
    assert why in " ".join(capsys.readouterr().out.split())


def test_an_unverified_domain_stops_a_deploy_no_one_can_answer(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    domains = domains_api(monkeypatch, FakeDomains(verified=("example.org",)))
    with pytest.raises(SystemExit):
        gweb.deploy(web_app(google, DOMAIN_APP), True)
    assert domains.writes == [] and fake.ran("run", "deploy") == []
    out = " ".join(capsys.readouterr().out.split())
    assert f"{DOMAIN} is not verified for the Google account that deploys" in out
    assert gweb.SEARCH_CONSOLE in out and "domain property example.com" in out


def test_the_deploy_waits_while_you_verify_the_domain(google, monkeypatch, capsys):
    fake_cloud(monkeypatch, FakeCloud())
    domains = domains_api(monkeypatch, FakeDomains(verified=()))
    monkeypatch.setattr(gc, "can_ask", lambda: True)
    monkeypatch.setattr(gweb.console, "confirm", lambda *args, **kwargs: False)
    monkeypatch.setattr(gweb.console, "read", lambda prompt: domains.verified.append("example.com"))
    assert gweb.deploy(web_app(google, DOMAIN_APP), False) == 0
    assert [kind for kind, _ in domains.writes] == ["create"]
    out = " ".join(capsys.readouterr().out.split())
    assert "Verify that you own example.com" in out and "Google lists example.com as yours." in out


def test_a_domain_is_verified_by_itself_or_a_domain_it_belongs_to():
    assert gweb.verified("dashboards.example.com", ["example.com"])
    assert gweb.verified("example.com", ["example.com"])
    assert not gweb.verified("dashboards.badexample.com", ["example.com"])
    assert not gweb.verified("example.com", ["dashboards.example.com"])
    assert gweb.parent_domain("a.b.example.com") == "example.com"


def test_a_mapping_google_refuses_is_removed_and_stops_the_deploy(google, monkeypatch, capsys):
    fake_cloud(monkeypatch, FakeCloud())
    domains = domains_api(monkeypatch, FakeDomains(refuse="The domain is already mapped."))
    with pytest.raises(SystemExit):
        gweb.deploy(web_app(google, DOMAIN_APP), True)
    assert [kind for kind, _ in domains.writes] == ["create", "delete"]
    assert domains.mappings == {}
    out = " ".join(capsys.readouterr().out.split())
    assert f"Google did not map {DOMAIN}: The domain is already mapped." in out


def test_a_domain_the_config_no_longer_names_is_unmapped(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    domains = domains_api(monkeypatch, FakeDomains([
        mapping("old.example.com", ready=True), mapping("hand.example.com", managed=False),
        mapping("other.example.com", route="pdt-other")]))
    plan = planned(monkeypatch)
    assert gweb.deploy(web_app(google), True) == 0
    assert domains.writes == [("delete", "old.example.com")]
    [deploy] = fake.ran("run", "deploy")
    assert env_of(flag(deploy, "--set-env-vars"))["PDT_URL"] == \
        f"https://pdt-dashboard-{NUMBER}.{REGION}.run.app/"
    assert "remove domain mapping old.example.com" in plan


def test_a_region_whose_mappings_cannot_be_read_still_deploys(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    assert gweb.deploy(web_app(google), True) == 0
    assert fake.ran("run", "deploy")
    assert "could not read the domain mappings" in " ".join(capsys.readouterr().out.split())


def test_destroy_removes_the_domain_mappings_of_the_app(google, monkeypatch, capsys):
    domains = domains_api(monkeypatch, FakeDomains([
        mapping(ready=True), mapping("other.example.com", route="pdt-other")]))
    region_destroy(google, monkeypatch)
    assert domains.writes == [("delete", DOMAIN)]
    assert f"removing domain mapping {DOMAIN}" in " ".join(capsys.readouterr().out.split())


def test_the_service_run_has_the_custom_domain_once_it_serves_the_app(monkeypatch):
    service = {"metadata": {"creationTimestamp": "2026-11-01T10:00:00Z"},
               "status": {"urls": [f"https://pdt-dashboard-{NUMBER}.{REGION}.run.app"]}}
    monkeypatch.setattr(gc, "read_json_or_none", lambda *args: service)
    domains = domains_api(monkeypatch, FakeDomains([mapping()]))
    [run] = gweb.deployed_runs(PROJECT, REGION, "pdt-dashboard", DOMAIN)
    assert run.url == gweb.service_url("dashboard", NUMBER, REGION)
    domains.mappings[DOMAIN] = mapping(ready=True)
    [run] = gweb.deployed_runs(PROJECT, REGION, "pdt-dashboard", DOMAIN)
    assert run.url == f"https://{DOMAIN}/"


GHS = [{"name": "dashboards", "rrdata": "ghs.googlehosted.com.", "type": "CNAME"}]
APEX = [{"name": "", "rrdata": address, "type": "A"} for address in ("216.239.32.21", "216.239.34.21")]


@pytest.mark.parametrize("dns, records, problems", [
    ({(DOMAIN, "CNAME"): ["ghs.googlehosted.com"]}, GHS, []),
    ({(DOMAIN, "A"): ["CNAME ghs.googlehosted.com", "172.253.151.121"]}, GHS, []),
    ({(DOMAIN, "A"): ["CNAME other.example.net", "1.2.3.4"]}, GHS,
     [f"{DOMAIN} is a CNAME to other.example.net, not to ghs.googlehosted.com"]),
    ({}, GHS, [f"{DOMAIN} has no CNAME record yet"]),
    ({(DOMAIN, "CNAME"): ["pdt-dashboard-x.a.run.app"]}, GHS,
     [f"{DOMAIN} is a CNAME to pdt-dashboard-x.a.run.app, not to ghs.googlehosted.com"]),
    ({(DOMAIN, "A"): ["104.21.1.1"]}, GHS,
     [f"{DOMAIN} has A records (104.21.1.1), not a CNAME to ghs.googlehosted.com. If your DNS "
      "host proxies the name (as Cloudflare's orange cloud does), turn the proxy off"]),
    ({(DOMAIN, "A"): ["216.239.32.21", "216.239.34.21"]}, APEX, []),
    ({(DOMAIN, "A"): ["216.239.32.21", "1.2.3.4"]}, APEX,
     [f"{DOMAIN} has the A records 216.239.32.21, 1.2.3.4; it needs exactly 216.239.32.21, "
      "216.239.34.21"]),
    ({(DOMAIN, "CNAME"): ["ghs.googlehosted.com"], ("example.com", "CAA"): ['0 issue "digicert.com"']},
     GHS, [f"the CAA records of {DOMAIN} allow only digicert.com to issue its certificate; add a "
           'CAA record pki.goog or letsencrypt.org as well, such as 0 issue "pki.goog"']),
    ({(DOMAIN, "CNAME"): ["ghs.googlehosted.com"], ("example.com", "CAA"): ['0 issue ";"']}, GHS,
     [f"the CAA records of {DOMAIN} allow only no authority to issue its certificate; add a CAA "
      'record pki.goog or letsencrypt.org as well, such as 0 issue "pki.goog"']),
    ({(DOMAIN, "CNAME"): ["ghs.googlehosted.com"],
      ("example.com", "CAA"): ['0 issue "digicert.com"', '0 issue "pki.goog; accounturi=x"']}, GHS, []),
    ({(DOMAIN, "CNAME"): ["ghs.googlehosted.com"],
      ("example.com", "CAA"): ['0 iodef "mailto:security@example.com"']}, GHS, []),
    ({(DOMAIN, "CNAME"): ["ghs.googlehosted.com"], (DOMAIN, "CAA"): ['0 issue "pki.goog"'],
      ("example.com", "CAA"): ['0 issue "digicert.com"']}, GHS, []),
])
def test_dns_problems_name_what_keeps_the_domain_from_google(monkeypatch, dns, records, problems):
    monkeypatch.setattr(gweb, "dns_answers", lambda name, kind: list(dns.get((name, kind), [])))
    assert gweb.dns_problems(DOMAIN, records) == problems


def test_dns_problems_are_unknown_when_public_dns_does_not_answer(monkeypatch):
    monkeypatch.setattr(gweb, "dns_answers", lambda name, kind: None)
    assert gweb.dns_problems(DOMAIN, GHS) is None


class DnsAnswer:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, *args):
        return json.dumps(self.body).encode()


def test_dns_answers_reads_google_public_dns(monkeypatch):
    asked = []

    def answer(body):
        def urlopen(request, timeout=None):
            asked.append(request.full_url)
            if isinstance(body, Exception):
                raise body
            return DnsAnswer(body)
        monkeypatch.setattr(gweb.urllib.request, "urlopen", urlopen)

    answer({"Status": 0, "Answer": [
        {"name": f"{DOMAIN}.", "type": 5, "data": "GHS.googlehosted.com."},
        {"name": "ghs.googlehosted.com.", "type": 1, "data": "142.250.1.1"}]})
    assert gweb.dns_answers(DOMAIN, "CNAME") == ["ghs.googlehosted.com"]
    assert asked == [f"https://dns.google/resolve?name={DOMAIN}&type=CNAME"]
    assert gweb.dns_answers(DOMAIN, "A") == ["CNAME ghs.googlehosted.com", "142.250.1.1"]
    answer({"Status": 3})
    assert gweb.dns_answers(DOMAIN, "CNAME") == []
    answer({"Status": 2})
    assert gweb.dns_answers(DOMAIN, "CNAME") is None
    answer(OSError("blocked"))
    assert gweb.dns_answers(DOMAIN, "CNAME") is None


def pending():
    found = mapping()
    found["status"]["resourceRecords"] = GHS
    found["status"]["conditions"].append({"type": "CertificateProvisioned", "status": "Unknown",
                                          "message": WAITING})
    return found


def a_domain(interactive=False):
    return gweb.Domain(DOMAIN, PROJECT, REGION, "https://run.app/", "dashboard", interactive)


GOOD_DNS = {(DOMAIN, "CNAME"): ["ghs.googlehosted.com"]}


def test_good_dns_says_so_and_gives_the_certificate_state(capsys, monkeypatch):
    domains_api(monkeypatch, FakeDomains(dns=GOOD_DNS))
    monkeypatch.setattr(gweb.console, "confirm", lambda *a, **k: pytest.fail("asked"))
    gweb.show_domain(a_domain(), pending())
    out = " ".join(capsys.readouterr().out.split())
    assert (f"DNS: set up properly. Public DNS sends {DOMAIN} to Google "
            "(CNAME ghs.googlehosted.com.).") in out
    assert f"Certificate: not issued yet. Google says: {WAITING}" in out
    assert f"Google's progress: https://console.cloud.google.com/run/domains?project={PROJECT}" in out
    assert "Until then the app is at https://run.app/" in out
    assert "Run pdt deploy dashboard again to check it" in out
    assert "Add this DNS record" not in out


def waits(monkeypatch, domains, answers):
    """Each poll of the mapping takes the next answer; the last one stays."""
    monkeypatch.setattr(gweb.console, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(gweb.time, "sleep", lambda seconds: None)
    seen = []

    def api(url, data=None, method=None):
        seen.append(url)
        return answers[min(len(seen), len(answers)) - 1]
    monkeypatch.setattr(gc, "api_json", api)
    return seen


def test_an_interactive_deploy_waits_for_the_certificate_and_visits_the_domain(capsys, monkeypatch):
    domains = domains_api(monkeypatch, FakeDomains(dns=GOOD_DNS))
    seen = waits(monkeypatch, domains, [pending(), mapping(ready=True)])
    gweb.show_domain(a_domain(interactive=True), pending())
    assert seen == [gweb.mappings_url(PROJECT, REGION, DOMAIN)] * 2
    out = " ".join(capsys.readouterr().out.split())
    assert f"Certificate: issued for {DOMAIN}." in out
    assert f"https://{DOMAIN}/ is live: it sends a visitor who is not signed in" in out


def test_the_wait_for_the_certificate_ends(capsys, monkeypatch):
    domains = domains_api(monkeypatch, FakeDomains(dns=GOOD_DNS))
    waits(monkeypatch, domains, [pending()])
    monkeypatch.setattr(gweb, "CERTIFICATE_WAIT_SECONDS", 0)
    gweb.show_domain(a_domain(interactive=True), pending())
    out = " ".join(capsys.readouterr().out.split())
    assert f"Google has not issued the certificate for {DOMAIN} in 0 minutes" in out
    assert "Google's progress: https://console.cloud.google.com/run/domains" in out
    assert "Run pdt deploy dashboard again to check it" in out


def test_ctrl_c_stops_the_wait_and_not_the_deploy(capsys, monkeypatch):
    domains_api(monkeypatch, FakeDomains(dns=GOOD_DNS))
    monkeypatch.setattr(gweb.console, "confirm", lambda *a, **k: True)

    def interrupt(seconds):
        raise KeyboardInterrupt
    monkeypatch.setattr(gweb.time, "sleep", interrupt)
    gweb.show_domain(a_domain(interactive=True), pending())
    assert "Stopped waiting. Google goes on issuing the certificate." in " ".join(
        capsys.readouterr().out.split())


def test_a_domain_that_answers_without_sign_in_is_a_warning(capsys, monkeypatch):
    domains_api(monkeypatch, FakeDomains(https=("open", "HTTP 200")))
    gweb.show_domain(a_domain(), mapping(ready=True))
    out = " ".join(capsys.readouterr().out.split())
    assert f"https://{DOMAIN}/ answered HTTP 200 to a visitor who is not signed in" in out


def test_a_ready_domain_that_does_not_answer_yet_says_to_check_again(capsys, monkeypatch):
    domains_api(monkeypatch, FakeDomains(https=("none", "certificate verify failed")))
    gweb.show_domain(a_domain(), mapping(ready=True))
    out = " ".join(capsys.readouterr().out.split())
    assert "does not answer yet (certificate verify failed)" in out


class FakeConnection:
    answer = (302, "https://accounts.google.com/o/oauth2/v2/auth?client_id=x")

    def __init__(self, host, timeout=None):
        self.host = host

    def request(self, method, path, headers=None):
        if isinstance(self.answer, Exception):
            raise self.answer

    def getresponse(self):
        status, location = self.answer
        return type("Response", (), {"status": status,
                                     "getheader": lambda self, name: location})()

    def close(self):
        pass


@pytest.mark.parametrize("answer, result", [
    ((302, "https://accounts.google.com/o/oauth2/v2/auth?client_id=x"),
     ("sign-in", "https://accounts.google.com/o/oauth2/v2/auth?client_id=x")),
    ((302, "https://evil.example/accounts.google.com"), ("open", "HTTP 302")),
    ((200, None), ("open", "HTTP 200")),
    (OSError("no certificate"), ("none", "no certificate")),
])
def test_https_answer_tells_the_sign_in_from_an_open_app(monkeypatch, answer, result):
    monkeypatch.setattr(FakeConnection, "answer", answer)
    monkeypatch.setattr(gweb.http.client, "HTTPSConnection", FakeConnection)
    assert gweb.https_answer(DOMAIN) == result


def test_deploying_an_unchanged_app_again_checks_its_dns(google, monkeypatch, capsys):
    fake = fake_cloud(monkeypatch, FakeCloud())
    app = web_app(google, DOMAIN_APP)
    puts = label_api(monkeypatch, fake, {"managed-by": "pdt", **target_of(app)})
    labels = gc.api_json
    found = mapping()
    found["status"]["resourceRecords"] = GHS
    domains = domains_api(monkeypatch, FakeDomains([found]))
    monkeypatch.setattr(gc, "api_json", lambda url, data=None, method=None: (
        domains.api(url, data, method) if url.startswith(gweb.RUN_V1) else labels(url, data, method)))
    assert gweb.deploy(app, True) == 0
    assert puts == [] and domains.writes == [] and fake.ran("run", "deploy") == []
    out = " ".join(capsys.readouterr().out.split())
    assert "dashboard is unchanged since its last deploy" in out
    assert f"DNS: {DOMAIN} has no CNAME record yet" in out


def test_a_web_deploy_writes_the_owner_label(google, monkeypatch):
    fake = fake_cloud(monkeypatch, FakeCloud())
    app = web_app(google, WEB_APP + "owner: jane@example.com\n")
    puts = label_api(monkeypatch, fake, {"managed-by": "pdt", OWNER_TAG: "old"})
    assert gweb.deploy(app, True) == 0
    [(written, _before)] = puts
    assert written[OWNER_TAG] == encode_owner("jane@example.com")


@pytest.mark.parametrize("cost, message", [
    (CostEstimate([("Cloud Run", 5.5)], "list prices"), "$USD5.50 a month is above"),
    (None, "there is no cost estimate")])
def test_the_cost_limit_stops_a_web_app_before_any_change(google, monkeypatch, capsys, cost,
                                                          message):
    fake = fake_cloud(monkeypatch, FakeCloud())
    monkeypatch.setattr(gweb, "confirm", deploy.confirm)
    monkeypatch.setattr(gweb, "cost_estimate", lambda *args: cost)
    monkeypatch.setenv(MAX_COST_ENV, "5")
    app = web_app(google)
    assert gweb.deploy(app, True, plan_only=True) == OVER_COST
    with pytest.raises(SystemExit) as stopped:
        gweb.deploy(app, True)
    assert stopped.value.code == OVER_COST
    assert not any({"create", "deploy", "build", "add"} & set(call) for call in fake.calls)
    assert message in " ".join(capsys.readouterr().out.split())
