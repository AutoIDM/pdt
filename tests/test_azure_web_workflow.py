"""Whole commands of a web app on Azure: deploy, destroy, and secrets, with every cloud call
replaced by a fake that records it. No test needs Azure or the network."""

import datetime
import json
import threading
from concurrent.futures import Future

import pytest

from conftest import add_app, plain
from pdt import config, deploy, deploy_azure, deploy_azure_web as web_az
from pdt.deploy_azure_container_apps import Release
from pdt.deploy_common import MAX_COST_ENV, OVER_COST, OWNER_TAG, CostEstimate

SETTINGS = {
    "subscription": "sub-1", "resource_group": "pdt", "region": "eastus", "suffix": "abc1234def",
    "registry": "pdtabc1234def", "identity": "pdt-runner", "vault": "pdt-abc1234def",
    "workspace": "pdt-logs", "tenant": "tenant-1",
    "environment": deploy_azure.Environment("pdt-shared", "pdt-eastus", True), "token": "t",
    "deployer_object_id": "deployer", "deployer_principal_type": "User",
}
IDENTITY = ("/subscriptions/sub-1/resourceGroups/pdt/providers/Microsoft.ManagedIdentity"
            "/userAssignedIdentities/pdt-runner")
MANAGED = {"tags": {"managed-by": "pdt"}}
WEB_APP = """\
app_profile: web
storage: false
web:
  port: 8050
  auth:
    provider: microsoft
    allowed_domains: [example.com]
"""
TARGET = {"pdt-deploy": "d1", "pdt-secret": "s1"}
ENV_URI = "https://pdt-abc1234def.vault.azure.net/secrets/pdt-site-env"
SIGNIN_URI = "https://pdt-abc1234def.vault.azure.net/secrets/pdt-site-signin"


def day(days):
    return str(datetime.datetime.now(datetime.UTC).date() + datetime.timedelta(days=days))


def credential(key, days, lifetime=365):
    return {"keyId": key, "displayName": "pdt-signin", "endDateTime": f"{day(days)}T10:00:00Z",
            "startDateTime": f"{day(days - lifetime)}T10:00:00Z"}


class Cloud:
    """The state the fakes read, and each write they record in `events`, in order."""

    def __init__(self):
        self.events = []
        self.app = None
        self.values = {}
        self.signin_stored = False
        self.members = {"id": "members-0"}
        self.premium = True
        self.guests = 0
        self.registered = None
        self.store = False
        self.plan = []
        # The Container Apps Jobs the app's identity may start now.
        self.held_starts = []

    def record(self, *event):
        self.events.append(event)

    def names(self):
        return [event[0] for event in self.events]


def put_event(cloud):
    def put(settings, name, app_name, body, exists, method="put"):
        ingress = body["properties"].get("configuration", {}).get("ingress", {})
        cloud.record("put", method, ingress.get("external"), body)
        return {"identity": {"principalId": "app-principal"},
                "properties": {"runningStatus": "Running", "latestRevisionName": "rev-2"}}
    return put


@pytest.fixture
def cloud(project, monkeypatch):
    add_app(project, "site", WEB_APP)
    cloud = Cloud()
    prices = Future()
    prices.set_result(({"vCPU": 0.01, "memory": 0.001, "registry": 0.1, "storage": 0.02},
                       "USD", ""))

    def read_state(settings, name, wanted, vault_token, locks, store, deployer, currency,
                   job=None):
        assert vault_token == "vault-token" and job is None
        cloud.record("read_state")
        return {"resources": [], "group": MANAGED, "registry": MANAGED,
                "environment": MANAGED | {"properties": {"defaultDomain": "nice.io"}},
                "identity": MANAGED | {"id": IDENTITY, "properties": {"principalId": "runner"}},
                "shared_group": MANAGED, "workspace": MANAGED, "missing_locks": [],
                "secret": (MANAGED, None, []), "price_read": prices,
                "store": ((MANAGED, MANAGED, MANAGED), (0, 0))}

    def run_quiet(*args, **kw):
        url = args[args.index("--url") + 1] if "--url" in args else ""
        if url.split("?")[0].endswith("/authConfigs/current"):
            cloud.record("auth", json.loads(args[args.index("--body") + 1]))
        elif args[:3] == ("containerapp", "revision", "restart"):
            cloud.record("restart", args[args.index("--revision") + 1])
        else:
            cloud.record("az", args)
        return ""

    created = {"keyId": "key-new", "secretText": "s3cret",
               "endDateTime": f"{day(365)}T10:00:00Z", "startDateTime": f"{day(0)}T10:00:00Z"}
    patches = {
        "preflight": lambda app, settings: dict(SETTINGS),
        "azure_settings": lambda app: {},
        "gather_secrets": lambda app: cloud.values,
        "target_labels": lambda *args: TARGET,
        "place_values": lambda settings: {},
        "skip_unchanged": lambda app, held, target, plan: all(
            held.get(key) == value for key, value in target.items()),
        "app_resource": lambda settings, name: cloud.app,
        "build_in_cloud": lambda *args: False,
        "acr_arm_auth_enabled": lambda registry: True,
        "shared_locks": lambda *args: [],
        "access_token": lambda resource="": "vault-token",
        "read_state": read_state,
        "tenant_domains": lambda: {"example.com", "sub.example.com", "other.com"},
        "domain_group": lambda domain: cloud.members.get(domain) if isinstance(
            cloud.members, dict) else cloud.members,
        "has_premium": lambda: cloud.premium,
        "guest_count": lambda: cloud.guests,
        "registration": lambda name: cloud.registered,
        "signin_stored": lambda settings, token, sid, name: cloud.signin_stored,
        "read_held_roles": lambda *args: cloud.record("read_roles", args[-1]),
        "confirm": lambda actions, yes, cost=None: cloud.plan.extend(actions) or True,
        "write_tags": lambda settings, name, tags: cloud.record("tags", tags) or True,
        "ensure_environment": lambda *args: None,
        "ensure_group_and_vault": lambda *args: "vault-id",
        "assign_role": lambda scope, principal, role, *args, **kw: cloud.record(
            "grant", role, principal),
        "revoke_role": lambda scope, principal, role: cloud.record("revoke", role, principal),
        "ensure_store": lambda *args: None,
        "ensure_image": lambda *args: "f" * 32,
        "ensure_secret": lambda settings, sid, values, payload, current, name: (
            ENV_URI if values else None),
        "ensure_domain_group": lambda domain, existing: f"domain-{domain}",
        "ensure_registration": lambda name, url, existing: cloud.registered or {
            "id": "object-1", "appId": "client-1", "passwordCredentials": []},
        "add_signin_secret": lambda object_id, days: type("Answer", (), {
            "returncode": 0, "stdout": json.dumps(created), "stderr": ""})(),
        "set_key_vault_secret": lambda vault, sid, value, app: cloud.record("vault", sid, value),
        "put_app": put_event(cloud),
        "set_stopped": lambda settings, name, stopped, resource: cloud.record("stopped", stopped),
        "run_quiet": run_quiet,
        "ensure_consent": lambda client_id: cloud.record("consent") or True,
        "wait_for_gate": lambda url, name: cloud.record("wait", url),
        "remove_old_signin_secrets": lambda registered, signin, previous: cloud.record(
            "remove_old", signin["keyId"], (previous or {}).get("keyId")),
        "disable_secret_version": lambda version: cloud.record("disable", version),
        "held_starts": lambda settings, principal: list(cloud.held_starts),
    }
    for name, fake in patches.items():
        monkeypatch.setattr(web_az, name, fake)

    def offline(*args, **kw):
        raise AssertionError("a test read the network")

    monkeypatch.setattr(deploy_azure.READ_OPENER, "open", offline)
    return cloud


def site(text=WEB_APP):
    (config.find_project() / "site" / "pdt.yml").write_text(text)
    return config.merged_app("site")


def deployed_app(external=True, secret_ends=None, renews=None, tags=None, running="Running"):
    held = {"managed-by": "pdt", "pdt-app": "site", **(tags or {})}
    if secret_ends:
        held |= {"pdt-signin-secret-ends": secret_ends, "pdt-signin-secret-renews": renews}
    return {"tags": held, "identity": {"principalId": "app-principal"},
            "properties": {"runningStatus": running, "latestRevisionName": "rev-1",
                           "configuration": {"ingress": {"external": external}}}}


def before(cloud, first, then):
    names = cloud.names()
    return names.index(first) < names.index(then)


def test_a_first_deploy_puts_the_sign_in_in_front_before_the_app_is_public(cloud):
    assert web_az.deploy(site(), True) == 0
    puts = [event for event in cloud.events if event[0] == "put"]
    assert [put[2] for put in puts] == [False, True]
    assert [event[0] for event in cloud.events if event[0] in ("put", "auth")] == [
        "put", "auth", "put"]
    assert before(cloud, "auth", "wait")
    secrets = puts[1][3]["properties"]["configuration"]["secrets"]
    assert secrets == [{"name": "microsoft-provider-authentication-secret",
                        "keyVaultUrl": SIGNIN_URI, "identity": IDENTITY}]
    assert ("vault", "pdt-site-signin", "s3cret") in cloud.events
    assert "s3cret" not in json.dumps([event for event in cloud.events if event[0] != "vault"])
    tags = [event for event in cloud.events if event[0] == "tags"][-1][1]
    assert tags["pdt-signin-secret-ends"] == day(365)
    assert tags["pdt-signin-secret-renews"] == day(305)
    assert ("restart", "rev-2") not in cloud.events


def test_a_deploy_again_after_a_first_deploy_failed_before_the_sign_in_keeps_the_app_private(
        cloud):
    cloud.app = deployed_app(external=False)
    assert web_az.deploy(site(), True) == 0
    assert [(event[0], event[2] if event[0] == "put" else None) for event in cloud.events
            if event[0] in ("put", "auth")] == [("put", False), ("auth", None), ("put", True)]


def test_a_deploy_of_a_public_app_updates_it_and_its_sign_in_once(cloud):
    cloud.app = deployed_app()
    assert web_az.deploy(site(), True) == 0
    assert [(event[0], event[2] if event[0] == "put" else None) for event in cloud.events
            if event[0] in ("put", "auth")] == [("put", True), ("auth", None)]


def test_an_unchanged_app_whose_client_secret_is_not_due_is_skipped(cloud):
    cloud.app = deployed_app(secret_ends=day(300), renews=day(240), tags=TARGET)
    assert web_az.deploy(site(), True) == 0
    assert cloud.events == []


def test_a_due_client_secret_deploys_an_unchanged_app_and_replaces_it(cloud):
    held = credential("key-old", 50)
    cloud.app = deployed_app(secret_ends=day(50), renews=day(-10), tags=TARGET)
    cloud.registered = {"id": "object-1", "appId": "client-1", "tags": ["managed-by-pdt"],
                        "passwordCredentials": [held]}
    cloud.signin_stored = True
    assert web_az.deploy(site(), True) == 0
    assert ("vault", "pdt-site-signin", "s3cret") in cloud.events
    assert before(cloud, "vault", "restart") and before(cloud, "restart", "wait")
    assert before(cloud, "wait", "remove_old")
    assert ("remove_old", "key-new", "key-old") in cloud.events
    assert any("replace the client secret" in str(action) and "old one stays" in str(action)
               for action in cloud.plan)


def test_a_client_secret_that_is_not_due_and_in_key_vault_is_kept(cloud):
    held = credential("key-old", 300)
    cloud.app = deployed_app(secret_ends=day(300), renews=day(240))
    cloud.registered = {"id": "object-1", "appId": "client-1", "tags": ["managed-by-pdt"],
                        "passwordCredentials": [held]}
    cloud.signin_stored = True
    assert web_az.deploy(site(), True) == 0
    assert "vault" not in cloud.names() and "restart" not in cloud.names()
    assert not any("client secret" in str(action) for action in cloud.plan)


def test_a_client_secret_missing_from_key_vault_is_created_and_planned(cloud):
    held = credential("key-old", 300)
    cloud.app = deployed_app(secret_ends=day(300), renews=day(240))
    cloud.registered = {"id": "object-1", "appId": "client-1", "tags": ["managed-by-pdt"],
                        "passwordCredentials": [held]}
    assert web_az.deploy(site(), True) == 0
    assert "vault" in cloud.names()
    assert any("replace the client secret" in str(action) for action in cloud.plan)


def test_a_forced_deploy_replaces_an_unexpired_client_secret_and_passes_its_end_date(
        cloud, monkeypatch):
    held = credential("key-old", 300)
    cloud.app = deployed_app(secret_ends=day(300), renews=day(240))
    cloud.registered = {"id": "object-1", "appId": "client-1", "tags": ["managed-by-pdt"],
                        "passwordCredentials": [held]}
    cloud.signin_stored = True
    monkeypatch.setenv("PDT_FORCE", "1")
    assert web_az.deploy(site(), True) == 0
    assert "vault" in cloud.names() and "restart" in cloud.names()
    assert any("replace the client secret" in str(action) for action in cloud.plan)
    put, = [event for event in cloud.events if event[0] == "put"]
    env = put[3]["properties"]["template"]["containers"][0]["env"]
    assert {"name": "PDT_SIGNIN_ENDS", "value": day(365)} in env


def test_p1_creates_a_group_per_allowed_domain_without_warning_about_other_domains(
        cloud, monkeypatch):
    warnings = []
    monkeypatch.setattr(web_az.console, "warn", warnings.append)
    cloud.members, cloud.premium = {"example.com": {"id": "domain-example.com"}}, True
    assert web_az.deploy(
        site(WEB_APP.replace("[example.com]", "[example.com, sub.example.com]")), True) == 0
    assert warnings == []
    auth, = [event[1] for event in cloud.events if event[0] == "auth"]
    groups = auth["properties"]["identityProviders"]["azureActiveDirectory"]["validation"][
        "defaultAuthorizationPolicy"]["allowedPrincipals"]["groups"]
    assert groups == ["domain-example.com", "domain-sub.example.com"]
    assert any("use existing Microsoft Entra group pdt-domain-example.com" in line
               for line in plain(cloud.plan))
    assert any("create Microsoft Entra group pdt-domain-sub.example.com" in line
               for line in plain(cloud.plan))


def test_a_deploy_that_cannot_read_the_licenses_stops_before_any_change(cloud):
    cloud.members, cloud.premium = {}, None
    with pytest.raises(SystemExit):
        web_az.deploy(site(), True)
    assert cloud.plan == [] and cloud.names() == ["read_state"]


@pytest.mark.parametrize("guests, counted", ((0, "0 guest account(s)"),
                                             (None, "an unknown number of guest accounts")))
def test_a_tenant_with_no_p1_license_always_warns_that_guests_can_enter(cloud, monkeypatch,
                                                                       guests, counted):
    warnings = []
    monkeypatch.setattr(web_az.console, "warn", warnings.append)
    cloud.members, cloud.premium, cloud.guests = {}, False, guests
    assert web_az.deploy(site(), True) == 0
    warning, = [text for text in warnings if "guest" in text]
    assert counted in warning and "added later can enter as well" in warning
    assert any("other domains of your tenant can enter too" in text for text in warnings)
    auth, = [event[1] for event in cloud.events if event[0] == "auth"]
    assert "validation" not in auth["properties"]["identityProviders"]["azureActiveDirectory"]


def test_storage_and_secret_roles_are_granted_before_the_app_is_public(cloud):
    cloud.values = {"TOKEN": "a"}
    assert web_az.deploy(site(WEB_APP.replace("storage: false", "storage: true")), True) == 0
    grants = [event for event in cloud.events if event[0] == "grant"
              and event[2] == "app-principal"]
    assert {grant[1] for grant in grants} == {deploy_azure.SECRET_ROLE, deploy_azure.STORE_ROLE}
    public = next(index for index, event in enumerate(cloud.events)
                  if event[0] == "put" and event[2] is True)
    assert all(cloud.events.index(grant) < public for grant in grants)


def test_a_read_only_storage_read_web_app_gets_read_urls_and_read_only_condition(
        cloud, project, monkeypatch):
    add_app(project, "warehouse", "schedule: hourly\n")
    conditions = []
    monkeypatch.setattr(web_az, "assign_role", lambda scope, principal, role, *args, **kw: (
        conditions.append((role, principal, kw.get("condition")))
        or cloud.record("grant", role, principal)))
    app = site(WEB_APP.replace("storage: false", "storage: {enabled: false, read: [warehouse]}"))
    assert web_az.deploy(app, True) == 0
    put = [event for event in cloud.events if event[0] == "put"][-1][3]
    env = {var["name"]: var["value"]
           for var in put["properties"]["template"]["containers"][0]["env"]}
    assert "PDT_STORAGE_URL" not in env
    assert json.loads(env["PDT_STORAGE_READ_URLS"])["warehouse"].endswith("/warehouse/")
    cond = next(c for role, p, c in conditions
                if role == deploy_azure.STORE_ROLE and p == "app-principal")
    assert cond == deploy_azure.store_condition("site", ["warehouse"], write=False)
    assert any("read access to warehouse/" in line for line in plain(cloud.plan))
    assert not any("write access to site/" in line for line in plain(cloud.plan))


def test_an_existing_app_gets_its_roles_before_its_new_revision(cloud):
    cloud.values = {"TOKEN": "a"}
    cloud.app = deployed_app()
    assert web_az.deploy(site(), True) == 0
    assert before(cloud, "grant", "put")


def test_a_paused_app_is_stopped_before_it_becomes_public(cloud):
    assert web_az.deploy(site(WEB_APP + "pause: true\n"), True) == 0
    assert ("stopped", True) in cloud.events
    assert before(cloud, "stopped", "auth")
    assert "wait" not in cloud.names()


def test_roles_the_app_no_longer_needs_are_revoked(cloud, monkeypatch):
    cloud.app = deployed_app()

    def held(*args):
        for key in args[-1]:
            monkeypatch.setitem(deploy_azure.READ_ROLES, key, [{"id": "assignment"}])

    monkeypatch.setattr(web_az, "read_held_roles", held)
    assert web_az.deploy(site(), True) == 0
    assert {event[1:] for event in cloud.events if event[0] == "revoke"} == {
        (deploy_azure.SECRET_ROLE, "app-principal"), (deploy_azure.STORE_ROLE, "app-principal")}
    assert sum("revoke" in str(action) for action in cloud.plan) == 2


def test_the_plan_lists_the_client_secret_and_consent_and_changes_nothing(cloud, monkeypatch):
    shown = []
    monkeypatch.setattr(web_az, "show_plan", lambda actions, cost: shown.extend(actions) or 0)
    assert web_az.deploy(site(), True, plan_only=True) == 0
    assert any("create the client secret" in str(action) for action in shown)
    assert any("permissions" in str(action) for action in shown)
    assert any("then make it public" in str(action) for action in shown)
    assert cloud.names() == ["read_state", "read_roles"]


def test_consent_is_granted_also_when_a_policy_allows_no_client_secret(cloud, monkeypatch):
    monkeypatch.setattr(web_az, "add_signin_secret", lambda object_id, days: type("Answer", (), {
        "returncode": 1, "stdout": "", "stderr": "not allowed as per policy"})())
    assert web_az.deploy(site(), True) == 0
    assert "consent" in cloud.names()
    tags = [event for event in cloud.events if event[0] == "tags"][-1][1]
    assert tags["pdt-signin-secret-ends"] == "none"


@pytest.fixture
def ruin(cloud, monkeypatch):
    """A destroy of `site` with the fakes of `cloud` and these reads."""
    state = {"resources": [MANAGED | {"type": "Microsoft.App/containerApps", "tags": {
        "managed-by": "pdt", "pdt-app": "site"}}], "registrations": ["object-1"],
        "members": [MEMBERS], "deletable_group": True}
    cloud.app = deployed_app()
    cloud.registered = {"id": "object-1", "appId": "client-1", "tags": ["managed-by-pdt"]}

    def arm_get(token, url, az_command, missing=(404,)):
        return MANAGED

    patches = {
        "arm_get": arm_get,
        "arm_list": lambda token, url, az_command, missing=(404,): state["resources"],
        "registry_resource": lambda settings: MANAGED,
        "secret_owned": lambda settings, token, sid, name: cloud.record("owned", sid) or True,
        "pdt_applications": lambda: (None if state["registrations"] is None
                                     else list(state["registrations"])),
        "domain_groups": lambda domain=None: state["members"],
        "has_image": lambda *args: True,
        "environment_release": lambda settings: Release(),
        "release_environment": lambda settings, release: cloud.record("release"),
        "release_actions": lambda settings, release: [],
        "destroy_group": lambda settings, name: cloud.record("destroy_group") or True,
        "purge_secret": lambda settings, sid: cloud.record("purge", sid),
        "report_shared_kept": lambda rg, others: cloud.record("kept", others),
        "list_remaining": lambda rg: None,
        "deleted_vault": lambda settings: None,
    }
    for name, fake in patches.items():
        monkeypatch.setattr(web_az, name, fake)
    return state


def domain_group(domain="example.com", group_id="domain-0"):
    return {"id": group_id, "createdDateTime": "2026-01-01T00:00:00Z",
            "displayName": web_az.domain_group_name(domain),
            "description": web_az.domain_description(domain),
            "groupTypes": ["DynamicMembership"],
            "membershipRule": web_az.domain_rule(domain),
            "membershipRuleProcessingState": "On", "securityEnabled": True}


MEMBERS = domain_group()


def deleted(cloud):
    """The Microsoft Entra objects the destroy deleted."""
    found = []
    for event in cloud.events:
        if event[0] != "az":
            continue
        args = event[1]
        if args[:3] == ("ad", "app", "delete"):
            found.append(args[-1])
        elif args[:3] == ("rest", "--method", "delete"):
            found.append(args[args.index("--url") + 1])
    return found


def test_destroy_beside_other_apps_names_them_and_keeps_the_domain_groups(cloud, ruin):
    ruin["resources"].append({"type": "Microsoft.App/jobs",
                              "tags": {"managed-by": "pdt", "pdt-app": "report"}})
    ruin["registrations"].append("object-2")
    assert web_az.destroy(site(), True) == 0
    assert ("kept", ["report"]) in cloud.events
    assert deleted(cloud) == ["object-1"]
    assert ("purge", "pdt-site-env") in cloud.events and ("purge", "pdt-site-signin") in cloud.events


def test_destroy_of_the_last_app_deletes_the_domain_groups_pdt_made(cloud, ruin):
    ruin["members"] = [MEMBERS, domain_group("sub.example.com", "domain-1")]
    assert web_az.destroy(site(), True) == 0
    assert deleted(cloud) == ["object-1", "https://graph.microsoft.com/v1.0/groups/domain-0",
                              "https://graph.microsoft.com/v1.0/groups/domain-1"]
    assert "destroy_group" in cloud.names() and "release" in cloud.names()


def test_destroy_keeps_the_domain_groups_when_an_app_registered_while_it_asked(cloud, ruin,
                                                                               monkeypatch):
    answers = [["object-1"], ["object-1", "object-3"]]
    monkeypatch.setattr(web_az, "pdt_applications", lambda: answers.pop(0))
    assert web_az.destroy(site(), True) == 0
    assert deleted(cloud) == ["object-1"]


def test_destroy_deletes_a_domain_group_a_failed_destroy_left(cloud, ruin):
    cloud.registered = None
    ruin["registrations"] = []
    assert web_az.destroy(site(), True) == 0
    assert deleted(cloud) == ["https://graph.microsoft.com/v1.0/groups/domain-0"]


@pytest.mark.parametrize("found", ([MEMBERS | {"description": "made by a person"}],
                                   [MEMBERS, MEMBERS | {"id": "domain-1"}]))
def test_destroy_keeps_a_domain_group_pdt_did_not_make(cloud, ruin, found):
    ruin["members"] = found
    assert web_az.destroy(site(), True) == 0
    assert deleted(cloud) == ["object-1"]


def test_destroy_keeps_the_domain_groups_when_it_cannot_read_the_applications(cloud, ruin):
    ruin["registrations"] = None
    assert web_az.destroy(site(), True) == 0
    assert deleted(cloud) == ["object-1"]


def test_destroy_of_an_app_still_deployed_as_a_job_stops(cloud, ruin):
    ruin["resources"].append({"type": "Microsoft.App/jobs",
                              "tags": {"managed-by": "pdt", "pdt-app": "site"}})
    with pytest.raises(SystemExit):
        web_az.destroy(site(), True)
    assert deleted(cloud) == []


def test_destroy_gets_the_vault_token_on_the_main_thread_before_parallel_reads(
        cloud, ruin, monkeypatch):
    main_threads = []
    tokens = []

    def access_token(resource=""):
        main_threads.append(threading.current_thread() is threading.main_thread())
        return "vault-token"

    monkeypatch.setattr(web_az, "access_token", access_token)
    monkeypatch.setattr(web_az, "secret_owned", lambda settings, token, sid, name: (
        tokens.append(token) or True))
    web_az.destroy(site(), True)
    assert main_threads == [True] and tokens == ["vault-token", "vault-token"]


def secret_command(cloud, monkeypatch, current, values, app=None):
    cloud.app = app
    cloud.values = values
    monkeypatch.setattr(web_az, "secret_reads", lambda settings, token, name, wanted: (
        MANAGED, {"id": "version-1"} if current else None, []))
    monkeypatch.setattr(web_az, "secret_state", lambda settings, sid, name, reads: (True, current))
    monkeypatch.setattr(web_az, "run_secrets", lambda action, app, current, write, yes, name: (
        write(cloud.values) or 0))
    return web_az.secrets(site(), dict(SETTINGS), "set", True)


def app_with_env(mounted, running="Running"):
    resource = deployed_app(running=running)
    resource["identity"]["userAssignedIdentities"] = {IDENTITY: {}}
    env = [{"name": "PDT_PORT", "value": "8050"}]
    secrets = [{"name": "microsoft-provider-authentication-secret", "keyVaultUrl": SIGNIN_URI,
                "identity": IDENTITY}]
    if mounted:
        env += [{"name": "PDT_ENV_JSON", "secretRef": "pdt-env"},
                {"name": "PDT_ENV_SECRET_RESOURCE", "value": ENV_URI}]
        secrets.append({"name": "pdt-env", "keyVaultUrl": ENV_URI, "identity": IDENTITY})
    resource["properties"]["configuration"]["secrets"] = secrets
    resource["properties"]["template"] = {"containers": [{"name": "app", "env": env}]}
    return resource


def test_the_first_secret_of_a_deployed_app_is_wired_into_it(cloud, monkeypatch):
    assert secret_command(cloud, monkeypatch, None, {"TOKEN": "a"}, app_with_env(False)) == 0
    put, = [event for event in cloud.events if event[0] == "put"]
    assert put[1] == "patch"
    patch = put[3]["properties"]
    assert {secret["name"] for secret in patch["configuration"]["secrets"]} == {
        "microsoft-provider-authentication-secret", "pdt-env"}
    env = {var["name"] for var in patch["template"]["containers"][0]["env"]}
    assert {"PDT_ENV_JSON", "PDT_ENV_SECRET_RESOURCE", "PDT_PORT"} == env
    assert before(cloud, "grant", "put") and "restart" not in cloud.names()


def test_a_changed_secret_restarts_a_running_app_and_not_a_paused_one(cloud, monkeypatch):
    secret_command(cloud, monkeypatch, '{"TOKEN": "a"}', {"TOKEN": "b"}, app_with_env(True))
    assert ("restart", "rev-1") in cloud.events and ("disable", "version-1") in cloud.events
    cloud.events.clear()
    secret_command(cloud, monkeypatch, '{"TOKEN": "a"}', {"TOKEN": "b"},
                   app_with_env(True, running="Stopped"))
    assert "restart" not in cloud.names() and "put" not in cloud.names()


def test_unsetting_the_last_secret_unwires_it_before_its_version_is_disabled(cloud, monkeypatch):
    secret_command(cloud, monkeypatch, '{"TOKEN": "a"}', {}, app_with_env(True))
    put, = [event for event in cloud.events if event[0] == "put"]
    patch = put[3]["properties"]
    assert [secret["name"] for secret in patch["configuration"]["secrets"]] == [
        "microsoft-provider-authentication-secret"]
    assert [var["name"] for var in patch["template"]["containers"][0]["env"]] == ["PDT_PORT"]
    assert before(cloud, "put", "disable") and ("revoke", deploy_azure.SECRET_ROLE,
                                                "app-principal") in cloud.events


def test_a_secret_of_an_app_that_is_not_deployed_changes_only_key_vault(cloud, monkeypatch):
    secret_command(cloud, monkeypatch, '{"TOKEN": "a"}', {"TOKEN": "b"})
    assert cloud.names() == ["disable"]


@pytest.mark.parametrize("tags, warned, status", (
    ({"pdt-signin-secret-ends": day(200), "pdt-signin-secret-renews": day(140)}, "", "running"),
    ({"pdt-signin-secret-ends": day(30), "pdt-signin-secret-renews": day(-30)}, "ends on",
     "running"),
    ({"pdt-signin-secret-ends": day(-1), "pdt-signin-secret-renews": day(-61)}, "ended on",
     "failed"),
    ({"pdt-signin-secret-ends": "none"}, "", "running"),
))
def test_runs_warns_about_a_client_secret_that_ends_soon(monkeypatch, tags, warned, status):
    warnings = []
    monkeypatch.setattr(web_az.console, "warn", warnings.append)
    monkeypatch.setattr(web_az, "arm_get", lambda token, url, az_command, missing=(404,): (
        {"properties": {"createdTime": "2026-12-09T10:00:00+00:00"}} if "/revisions/" in url
        else {"tags": tags, "properties": {"latestRevisionName": "rev-1"}}))
    run, = web_az.deployed_runs(SETTINGS, "pdt-site-1234567", "site")
    assert run.status == status
    assert (warned in warnings[0]) if warned else warnings == []


def test_an_app_with_no_revision_yet_reads_no_revision(monkeypatch):
    urls = []
    monkeypatch.setattr(web_az, "arm_get", lambda token, url, az_command, missing=(404,): (
        urls.append(url) or {"properties": {}}))
    run, = web_az.deployed_runs(SETTINGS, "pdt-site-1234567")
    assert len(urls) == 1 and run.started.tzinfo is not None


@pytest.mark.parametrize("resource", (
    None, {"properties": {"runningStatus": "Stopped"}},
    {"properties": {"configuration": {"ingress": {"external": False, "fqdn": "x.nice.io"}}}}))
def test_open_refuses_an_app_that_is_missing_paused_or_private(monkeypatch, resource):
    opened = []
    monkeypatch.setattr(web_az, "app_resource", lambda settings, name: resource)
    monkeypatch.setattr(web_az.webbrowser, "open", opened.append)
    with pytest.raises(SystemExit):
        web_az.start({"name": "site"}, SETTINGS)
    assert opened == []


def test_open_opens_the_address_azure_gave_the_app(monkeypatch):
    opened = []
    monkeypatch.setattr(web_az, "app_resource", lambda settings, name: {"properties": {
        "configuration": {"ingress": {"external": True, "fqdn": "pdt-site.nice.io"}}}})
    monkeypatch.setattr(web_az.webbrowser, "open", opened.append)
    assert web_az.start({"name": "site"}, SETTINGS) == 0
    assert opened == ["https://pdt-site.nice.io/"]


@pytest.mark.parametrize("instances, valid", ((300, True), (301, False)))
def test_an_azure_web_app_has_at_most_300_instances(project, instances, valid):
    add_app(project, "site", WEB_APP + f"  max_instances: {instances}\n")
    problems = config.validate_app("site")
    assert (problems == []) is valid


def test_a_web_deploy_writes_the_owner_tag(cloud):
    assert web_az.deploy(site(WEB_APP + "owner: jane@example.com\n"), True) == 0
    assert [event for event in cloud.events if event[0] == "tags"][-1][1][
        OWNER_TAG] == "jane@example.com"
    assert "name jane@example.com as the owner" in " ".join(plain(cloud.plan))


@pytest.mark.parametrize("plan_only", [False, True])
def test_the_cost_limit_stops_a_web_app_before_any_change(cloud, monkeypatch, plan_only):
    monkeypatch.setattr(web_az, "confirm", deploy.confirm)
    monkeypatch.setattr(web_az, "web_cost",
                        lambda *args: CostEstimate([("Container App", 5.5)], "list prices"))
    monkeypatch.setenv(MAX_COST_ENV, "5")
    if plan_only:
        assert web_az.deploy(site(), True, True) == OVER_COST
    else:
        with pytest.raises(SystemExit) as stopped:
            web_az.deploy(site(), True)
        assert stopped.value.code == OVER_COST
    assert {event[0] for event in cloud.events} <= {"read_state", "read_roles"}
