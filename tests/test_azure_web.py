"""The web profile on Azure: a Container App behind built-in authentication. No test needs
Azure or the network: every az call is patched."""

import argparse
import json
from concurrent.futures import Future

import pytest

from conftest import add_app
from pdt import config, deploy_azure, deploy_azure_container_apps, deploy_azure_web as web_az

SETTINGS = {
    "subscription": "sub-1", "resource_group": "pdt", "region": "eastus", "suffix": "abc1234def",
    "registry": "pdtabc1234def", "identity": "pdt-runner", "vault": "pdt-abc1234def",
    "workspace": "pdt-logs", "tenant": "tenant-1",
    "environment": deploy_azure.Environment("pdt-shared", "pdt-eastus", True), "token": "t",
}
IDENTITY = ("/subscriptions/sub-1/resourceGroups/pdt/providers/Microsoft.ManagedIdentity"
            "/userAssignedIdentities/pdt-runner")
NAME = "pdt-site-1234567"
URL = f"https://{NAME}.nice.eastus.azurecontainerapps.io/"
GROUP = "11111111-2222-3333-4444-555555555555"
WEB_APP = """\
app_profile: web
web:
  port: 8050
  health_path: /health
  auth:
    provider: microsoft
    allowed_domains: [example.com]
"""


@pytest.fixture
def site(project):
    add_app(project, "site", WEB_APP)
    return project


def site_app(text=WEB_APP):
    (config.find_project() / "site" / "pdt.yml").write_text(text)
    return config.merged_app("site")


def test_the_app_body_sets_ingress_size_scale_and_probe(site):
    app = site_app(WEB_APP + "  resources: {cpu: 2, min_instances: 1, max_instances: 4, "
                   "concurrency: 20}\n")
    body = web_az.app_body(SETTINGS, app, "registry/site@sha256:bb", IDENTITY,
                           "https://vault/secrets/pdt-site-env", "abfs://store/site", "f" * 32, URL)
    props = body["properties"]
    assert props["configuration"]["ingress"] == {"external": True, "targetPort": 8050,
                                                 "transport": "auto", "allowInsecure": False}
    assert props["configuration"]["secrets"] == [
        {"name": "pdt-env", "keyVaultUrl": "https://vault/secrets/pdt-site-env",
         "identity": IDENTITY}]
    assert body["identity"]["type"] == "SystemAssigned,UserAssigned"
    assert body["tags"] == {"managed-by": "pdt", "pdt-app": "site", "pdt-build": "f" * 32}
    container, = props["template"]["containers"]
    env = {var["name"]: var.get("value", f"secret:{var.get('secretRef')}")
           for var in container["env"]}
    assert env == {"PDT_PORT": "8050", "PDT_URL": URL, "PDT_ENV_JSON": "secret:pdt-env",
                   "PDT_ENV_SECRET_RESOURCE": "https://vault/secrets/pdt-site-env",
                   "PDT_STORAGE_URL": "abfs://store/site"}
    assert container["resources"] == {"cpu": 2.0, "memory": "4Gi"}
    assert container["probes"][0]["httpGet"] == {"path": "/health", "port": 8050}
    assert props["template"]["scale"] == {
        "minReplicas": 1, "maxReplicas": 4,
        "rules": [{"name": "http", "http": {"metadata": {"concurrentRequests": "20"}}}]}


def test_an_app_with_no_env_values_and_no_storage_gets_no_secret(site):
    body = web_az.app_body(SETTINGS, site_app(), "image", IDENTITY, None, None, "f" * 32, URL)
    assert body["properties"]["configuration"]["secrets"] == []
    container, = body["properties"]["template"]["containers"]
    assert [var["name"] for var in container["env"]] == ["PDT_PORT", "PDT_URL"]
    assert container["resources"] == {"cpu": 1.0, "memory": "2Gi"}


def test_the_gate_sends_each_visitor_to_the_microsoft_sign_in_of_the_tenant():
    body = web_az.auth_body(SETTINGS, "client-1", [GROUP])["properties"]
    assert body["platform"] == {"enabled": True}
    assert body["globalValidation"] == {"unauthenticatedClientAction": "RedirectToLoginPage",
                                        "redirectToProvider": "azureactivedirectory"}
    assert body["identityProviders"]["azureActiveDirectory"] == {
        "enabled": True, "registration": {
            "clientId": "client-1",
            "openIdIssuer": "https://login.microsoftonline.com/tenant-1/v2.0"},
        "validation": {"defaultAuthorizationPolicy": {"allowedPrincipals": {"groups": [GROUP]}}}}


def test_the_members_group_holds_member_accounts_by_rule(monkeypatch):
    calls = []
    monkeypatch.setattr(web_az, "az_json", lambda *args: calls.append(args) or {"id": "members-1"})
    assert web_az.ensure_members_group({"id": "members-0"}) == "members-0" and calls == []
    assert web_az.ensure_members_group(None) == "members-1"
    body = json.loads(calls[0][calls[0].index("--body") + 1])
    assert body["membershipRule"] == '(user.userType -eq "Member")'
    assert body["groupTypes"] == ["DynamicMembership"] and body["securityEnabled"] is True


def test_a_tenant_that_cannot_make_the_members_group_stops_the_deploy(monkeypatch):
    monkeypatch.setattr(web_az, "az_json", lambda *args: None)
    with pytest.raises(SystemExit):
        web_az.ensure_members_group(None)


@pytest.mark.parametrize("plans, premium", ((["AAD_PREMIUM"], True), (["AAD_PREMIUM_P2"], True),
                                            (["FLOW_P2_VIRAL"], False)))
def test_the_license_read_finds_entra_id_p1_or_p2(monkeypatch, plans, premium):
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": [{"servicePlans": [
        {"servicePlanName": plan} for plan in plans]}]})
    assert web_az.has_premium() is premium
    monkeypatch.setattr(web_az, "az_json", lambda *args: None)
    assert web_az.has_premium() is None


def test_a_domain_outside_the_tenant_stops_the_deploy(site):
    app = site_app()
    assert web_az.audience_problems(app, {"example.com"}) == ([], [])
    stops, cautions = web_az.audience_problems(app, {"other.com"})
    assert stops == ["example.com is not a domain of your Microsoft Entra tenant, so its "
                     "accounts cannot sign in"]
    stops, cautions = web_az.audience_problems(app, None)
    assert stops == [] and "cannot check" in cautions[0]


def test_the_deploy_warns_who_else_can_enter(site):
    app = site_app()
    _stops, cautions = web_az.audience_problems(app, {"example.com", "other.com"})
    assert cautions == ["allowed_domains: the Azure sign-in cannot check a domain, so the "
                        "accounts of the other domains of your tenant can enter too: other.com"]
    app["auth"]["allowed_groups"] = ["sales"]
    _stops, cautions = web_az.audience_problems(app, {"example.com"})
    assert cautions == ["allowed_domains and allowed_groups add to each other: a person who "
                        "matches one of them can enter. A group does not limit the domains"]


def test_a_tenant_with_no_group_check_admits_every_account_of_the_tenant():
    provider = web_az.auth_body(SETTINGS, "client-1", None)[
        "properties"]["identityProviders"]["azureActiveDirectory"]
    assert "validation" not in provider
    assert provider["registration"]["openIdIssuer"].endswith("/tenant-1/v2.0")


@pytest.mark.parametrize("answer, count", (("3", 3), ("0", 0), ("", None)))
def test_the_guest_accounts_of_the_tenant_are_counted(monkeypatch, answer, count):
    monkeypatch.setattr(web_az, "az_tsv", lambda *args: answer)
    assert web_az.guest_count() == count


def test_the_tenant_domains_come_from_microsoft_graph(monkeypatch):
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": [{"verifiedDomains": [
        {"name": "Example.com"}, {"name": "example.onmicrosoft.com"}]}]})
    assert web_az.tenant_domains() == {"example.com", "example.onmicrosoft.com"}
    monkeypatch.setattr(web_az, "az_json", lambda *args: None)
    assert web_az.tenant_domains() is None


def test_a_group_is_found_by_its_email_name_or_object_id(monkeypatch):
    calls = []

    def az_json(*args):
        calls.append(args)
        return {"value": [{"id": GROUP}]}

    monkeypatch.setattr(web_az, "az_json", az_json)
    assert web_az.group_id(GROUP.upper()) == GROUP and calls == []
    assert web_az.group_id("sales team") == GROUP
    assert "mail%20eq%20%27sales%20team%27%20or%20displayName%20eq%20%27sales%20team%27" in \
        calls[0][calls[0].index("--url") + 1]


@pytest.mark.parametrize("found", ([], [{"id": "a"}, {"id": "b"}]))
def test_a_group_name_that_is_not_one_group_stops_the_deploy(monkeypatch, found):
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": found})
    with pytest.raises(SystemExit):
        web_az.group_id("sales")


def test_a_new_app_is_registered_for_tenant_accounts_and_marked_as_pdt_s(monkeypatch):
    calls = []
    monkeypatch.setattr(web_az, "run_quiet", lambda *args, **kw: calls.append(args) or "")
    answers = {("ad", "app", "create"): {"id": "object-1", "appId": "client-1"},
               ("ad", "sp", "show"): None}
    monkeypatch.setattr(web_az, "az_json", lambda *args: calls.append(args) or answers[args[:3]])
    assert web_az.ensure_registration(NAME, URL, None) == "client-1"
    create, patch, _show, service_principal = calls
    assert create[:4] == ("ad", "app", "create", "--display-name")
    assert create[create.index("--sign-in-audience") + 1] == "AzureADMyOrg"
    assert patch[patch.index("--url") + 1] == "https://graph.microsoft.com/v1.0/applications/object-1"
    assert json.loads(patch[patch.index("--body") + 1]) == {
        "tags": ["managed-by-pdt"], "groupMembershipClaims": "SecurityGroup",
        "web": {"redirectUris": [URL + ".auth/login/aad/callback"],
                "implicitGrantSettings": {"enableIdTokenIssuance": True}}}
    assert service_principal == ("ad", "sp", "create", "--id", "client-1")


def test_an_existing_registration_is_updated_and_not_created_again(monkeypatch):
    calls = []
    monkeypatch.setattr(web_az, "run_quiet", lambda *args, **kw: calls.append(args) or "")
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"id": "sp"})
    existing = {"id": "object-9", "appId": "client-9"}
    assert web_az.ensure_registration(NAME, URL, existing) == "client-9"
    patch, = calls
    assert json.loads(patch[patch.index("--body") + 1])["groupMembershipClaims"] == "SecurityGroup"


def test_the_deploy_waits_until_the_gate_answers(monkeypatch):
    statuses = [503, 0, 401]
    monkeypatch.setattr(web_az, "gate_status", lambda url: statuses.pop(0))
    monkeypatch.setattr(web_az.time, "sleep", lambda seconds: None)
    web_az.wait_for_gate(URL, "site")
    assert statuses == []


@pytest.mark.parametrize("status", [200, 302, 503])
def test_an_open_app_or_an_app_that_never_answers_fails_the_deploy(monkeypatch, status):
    monkeypatch.setattr(web_az, "gate_status", lambda url: status)
    monkeypatch.setattr(web_az.time, "sleep", lambda seconds: None)
    with pytest.raises(SystemExit):
        web_az.wait_for_gate(URL, "site")


def test_pause_stops_a_running_app_and_leaves_a_stopped_one(monkeypatch):
    calls = []
    monkeypatch.setattr(web_az, "run_quiet", lambda *args, **kw: calls.append(args) or "")
    running = {"properties": {"runningStatus": "Running"}}
    stopped = {"properties": {"runningStatus": "Stopped"}}
    web_az.set_stopped(SETTINGS, NAME, True, stopped)
    web_az.set_stopped(SETTINGS, NAME, False, running)
    assert calls == []
    web_az.set_stopped(SETTINGS, NAME, True, running)
    web_az.set_stopped(SETTINGS, NAME, False, stopped)
    assert [call[call.index("--url") + 1].split("?")[0].rsplit("/", 1)[1] for call in calls] == [
        "stop", "start"]


@pytest.mark.parametrize("app_props, revision_props, status", (
    ({"runningStatus": "Running"}, {"runningState": "Running"}, "running"),
    ({"runningStatus": "Running"}, {"runningState": "ScaledToZero"}, "running"),
    ({"runningStatus": "Running"}, {"runningState": "Failed"}, "failed"),
    ({"runningStatus": "Running"}, {"healthState": "Unhealthy"}, "failed"),
    ({"runningStatus": "Stopped"}, {"runningState": "Stopped"}, "stopped"),
))
def test_the_deployed_app_is_one_run_since_its_last_deploy(monkeypatch, app_props,
                                                           revision_props, status):
    def get(token, url, az_command, missing=(404,)):
        if "/revisions/site--abc" in url:
            return {"properties": {"createdTime": "2026-12-09T10:00:00+00:00", **revision_props}}
        return {"properties": {"latestRevisionName": "site--abc", **app_props}}

    monkeypatch.setattr(web_az, "arm_get", get)
    run, = web_az.deployed_runs(SETTINGS, NAME)
    assert (run.id, run.status, run.ended) == (NAME, status, None)
    assert run.started.isoformat() == "2026-12-09T10:00:00+00:00"


def test_an_app_that_is_not_deployed_has_no_run(monkeypatch):
    monkeypatch.setattr(web_az, "arm_get", lambda *args, **kw: None)
    assert web_az.deployed_runs(SETTINGS, NAME) == []


def test_the_log_query_reads_the_app_s_output_and_the_system_log(monkeypatch):
    queries = []
    monkeypatch.setattr(web_az, "log_query", lambda settings, query: queries.append(query) or [
        ["2026-12-09T10:00:01+00:00", "listening"]])
    line, = web_az.read_lines(SETTINGS, NAME)
    assert line.message == "listening"
    assert f"ContainerAppConsoleLogs_CL | where ContainerAppName_s == '{NAME}'" in queries[0]
    assert f"ContainerAppSystemLogs_CL | where ContainerAppName_s == '{NAME}'" in queries[0]


def test_a_new_app_costs_what_its_assumed_visits_run(site):
    prices = Future()
    prices.set_result(({"vCPU": 0.01, "memory": 0.001, "registry": 0.1}, "USD", ""))
    cost = web_az.web_cost(site_app(), SETTINGS, prices, None, 0)
    seconds = (7 + 300) * (20 * 21.7 + 2 * 8.7)
    label, amount = cost.items[0]
    assert label == (f"Container App: {seconds / 3600:,.0f} h a month (new app; an instance "
                     "runs 300 s more after its last request)")
    assert amount == pytest.approx(seconds * (1 * 0.01 + 2 * 0.001))
    assert [item[0] for item in cost.items[1:]] == [
        "Container Apps built-in authentication", "Container Registry (Basic, shared)"]


def test_an_idle_instance_is_priced_at_the_idle_rate(site, monkeypatch):
    monkeypatch.setattr(web_az, "web_prices", lambda region, currency: {
        "idle vCPU": 0.002, "idle memory": 0.0005, "requests": 0.4})
    prices = Future()
    prices.set_result(({"vCPU": 0.01, "memory": 0.001, "registry": 0.1}, "USD", ""))
    cost = web_az.web_cost(site_app(WEB_APP + "  resources: {min_instances: 1}\n"), SETTINGS,
                           prices, None, 0)
    label, amount = cost.items[1]
    assert label == "1 idle instance(s) kept running"
    assert amount == pytest.approx(730 * 3600 * (1 * 0.002 + 2 * 0.0005))


@pytest.mark.parametrize("change, problem", (
    (("provider: microsoft", "provider: google\n    allowed_groups: [sales@example.com]"),
     "site/pdt.yml: web.auth.allowed_groups: Container Apps built-in authentication on the "
     "azure provider cannot check the groups of a Google account; remove the key and list "
     "your organization's domain in allowed_domains. To let only the members of a group enter, "
     "set provider: microsoft and list a Microsoft Entra group, or deploy the app to google-cloud"),
    (("  port: 8050", "  port: 8050\n  resources: {memory: 512MiB}"),
     "web.resources.memory: on the azure provider 1 vCPU always gets 2GiB; remove the key"),
    (("  port: 8050", "  port: 8050\n  resources: {cpu: 4}"),
     "web.resources.cpu must be one of 1, 2 on the azure provider"),
    (("  port: 8050", "  port: 8050\n  resources: {timeout: 600}"),
     "web.resources.timeout: on the azure provider a request may take 240 seconds"),
    (("app_profile: web", "app_profile: web\nstorage: {read: [other]}"),
     "storage: read: a web app on the azure provider cannot read another app's files yet"),
))
def test_validate_names_what_azure_does_not_take(site, change, problem):
    add_app(site, "other", "schedule: hourly\n")
    site_app(WEB_APP.replace(*change))
    assert any(problem in found for found in config.validate_app("site"))


def test_a_web_app_with_microsoft_sign_in_is_valid_on_azure(site):
    site_app(WEB_APP + "  resources: {cpu: 2, memory: 4GiB, timeout: 240}\n")
    assert config.validate_app("site") == []


def test_run_command_hands_a_web_app_to_the_web_module(site, monkeypatch):
    app = site_app()
    calls = []
    monkeypatch.setattr(web_az, "command", lambda app, name, rest, yes, plan: calls.append(
        (app["name"], name, plan)) or 0)
    args = argparse.Namespace(command="deploy", app="site", rest=[], yes=False, plan=True)
    assert deploy_azure.run_command(app, args) == 0
    assert calls == [("site", "deploy", True)]


def test_the_shared_environment_counts_web_apps_of_other_projects_as_users(monkeypatch):
    environment = SETTINGS["environment"].resource_id("sub-1")

    def listed(token, url, az_command, missing=(404,)):
        kind = "containerApps" if "/containerApps" in url else "jobs"
        return [{"id": f"/subscriptions/sub-1/resourceGroups/pdt-other/providers/Microsoft.App/"
                       f"{kind}/one", "properties": {"environmentId": environment}},
                {"id": f"/subscriptions/sub-1/resourceGroups/pdt/providers/Microsoft.App/"
                       f"{kind}/own", "properties": {"environmentId": environment}}]

    monkeypatch.setattr(deploy_azure_container_apps, "arm_list", listed)
    assert deploy_azure_container_apps.environment_users(SETTINGS, "t") == {"pdt-other": 2}


GOOGLE_APP = WEB_APP.replace("provider: microsoft", "provider: google")
CLIENT = "1234-abcd.apps.googleusercontent.com"
CALLBACK = URL + ".auth/login/google/callback"


def test_a_web_app_with_google_sign_in_is_valid_on_azure(site):
    site_app(GOOGLE_APP)
    assert config.validate_app("site") == []


def test_the_gate_sends_each_visitor_to_the_google_sign_in():
    body = web_az.google_auth_body(CLIENT)["properties"]
    assert body["globalValidation"] == {"unauthenticatedClientAction": "RedirectToLoginPage"}
    assert body["identityProviders"] == {"google": {
        "enabled": True,
        "registration": {"clientId": CLIENT,
                         "clientSecretSettingName": "google-provider-authentication-secret"},
        "login": {"scopes": ["openid", "profile", "email"]}}}


def test_the_app_reads_the_google_client_secret_from_key_vault(site):
    google_uri = "https://pdt-abc1234def.vault.azure.net/secrets/pdt-google-signin"
    body = web_az.app_body(SETTINGS, site_app(GOOGLE_APP), "image", IDENTITY, None, None,
                           "f" * 32, URL, google_uri)
    assert body["properties"]["configuration"]["secrets"] == [
        {"name": "google-provider-authentication-secret", "keyVaultUrl": google_uri,
         "identity": IDENTITY}]


def test_the_person_creates_the_google_client_and_pastes_it(monkeypatch, capsys):
    answers = ["1234", CLIENT]
    monkeypatch.setattr(web_az.console, "confirm", lambda question: True)
    monkeypatch.setattr(web_az.console, "ask", lambda question: answers.pop(0))
    monkeypatch.setattr(web_az.console, "secret", lambda prompt: "s3cret")
    assert web_az.ask_google_client(CALLBACK) == (CLIENT, "s3cret")
    shown = capsys.readouterr().out
    assert CALLBACK in shown and "Internal" in shown and web_az.GOOGLE_CLIENTS in shown


def test_a_client_whose_audience_is_not_internal_stops_the_deploy(monkeypatch):
    monkeypatch.setattr(web_az.console, "confirm", lambda question: False)
    with pytest.raises(SystemExit):
        web_az.ask_google_client(CALLBACK)


def test_the_redirect_step_waits_only_for_a_person(monkeypatch, capsys):
    waited = []
    monkeypatch.setattr(web_az.console, "read", lambda prompt: waited.append(prompt) or "")
    web_az.add_redirect(CLIENT, CALLBACK, False)
    assert waited == [] and CALLBACK in capsys.readouterr().out
    web_az.add_redirect(CLIENT, CALLBACK, True)
    assert len(waited) == 1


def test_destroy_keeps_the_google_client_secret_that_another_app_reads(monkeypatch):
    held = {"pdt-other-1": {"properties": {"configuration": {"secrets": [
        {"name": "google-provider-authentication-secret"}]}}},
        "pdt-third-1": {"properties": {"configuration": {"secrets": []}}}}
    monkeypatch.setattr(web_az, "app_resource", lambda settings, name: held.get(name))
    resources = [{"name": name, "type": "Microsoft.App/containerApps"}
                 for name in (NAME, "pdt-other-1", "pdt-third-1")]
    resources.append({"name": "pdt-runner", "type": "Microsoft.ManagedIdentity/x"})
    assert web_az.google_users(SETTINGS, resources, NAME) == ["pdt-other-1"]
    assert web_az.google_users(SETTINGS, resources[2:], NAME) == []


@pytest.fixture
def google_deploy(site, monkeypatch):
    """`deploy` of a new Google sign-in app with every Azure read patched; returns the plan."""
    prices = Future()
    prices.set_result(({"vCPU": 0.01, "memory": 0.001, "registry": 0.1}, "USD", ""))
    state = {"resources": [], "group": {"tags": {"managed-by": "pdt"}},
             "registry": {"tags": {"managed-by": "pdt"}},
             "environment": {"properties": {"defaultDomain": URL[len(f"https://{NAME}."):-1]}},
             "identity": None, "shared_group": None, "workspace": None, "missing_locks": [],
             "secret": None, "store": None, "price_read": prices}
    for function, result in (("preflight", dict(SETTINGS)), ("azure_settings", {}),
                             ("gather_secrets", {}), ("target_labels", {}), ("app_resource", None),
                             ("skip_unchanged", False), ("build_in_cloud", False),
                             ("shared_locks", []), ("read_state", state),
                             ("check_shared_names", None), ("refuse_profile_change", None),
                             ("check_environment", None), ("acr_arm_auth_enabled", True),
                             ("secret_state", (True, None)), ("job_name", NAME),
                             ("report_cloud_name", None), ("google_secret", None),
                             ("store_settings", None)):
        monkeypatch.setattr(web_az, function, lambda *args, result=result, **kw: result)
    plan = []
    monkeypatch.setattr(web_az, "show_plan", lambda actions, cost: plan.extend(actions) or 0)
    site_app(GOOGLE_APP)
    return plan


def test_a_deploy_with_yes_and_no_stored_client_stops_and_names_the_command(google_deploy,
                                                                            capsys):
    with pytest.raises(SystemExit):
        web_az.deploy(config.merged_app("site"), assume_yes=True)
    assert google_deploy == []
    assert "pdt deploy site" in capsys.readouterr().out.replace("\n", " ")


def test_the_plan_says_what_the_deploy_will_ask(google_deploy, monkeypatch):
    assert web_az.deploy(config.merged_app("site"), assume_yes=False, plan_only=True) == 0
    plan = "\n".join(google_deploy)
    assert "ask you to create a Google sign-in client" in plan and CALLBACK in plan
    assert "Microsoft Entra" not in plan
    google_deploy.clear()
    monkeypatch.setattr(web_az, "google_secret", lambda settings: {
        "tags": {"managed-by": "pdt", "google-client-id": CLIENT}})
    web_az.deploy(config.merged_app("site"), assume_yes=False, plan_only=True)
    plan = "\n".join(google_deploy)
    assert CLIENT in plan and "ask you to add" in plan and CALLBACK in plan
