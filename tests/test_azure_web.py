"""The web profile on Azure: a Container App behind built-in authentication. No test needs
Azure or the network: every az call is patched."""

import argparse
import datetime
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


RULE_GROUP = {"id": "members-0", "groupTypes": ["DynamicMembership"],
              "membershipRule": '(user.userType -eq "Member")',
              "membershipRuleProcessingState": "On"}


@pytest.mark.parametrize("change", ({"groupTypes": []}, {"membershipRuleProcessingState": "Paused"},
                                    {"membershipRule": '(user.userType -eq "Guest")'}))
def test_a_group_with_the_members_name_and_another_rule_is_not_the_members_group(monkeypatch,
                                                                              change):
    other = RULE_GROUP | {"id": "made-by-a-person"} | change
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": [other, RULE_GROUP]})
    assert web_az.members_group(refuse_other=True) == RULE_GROUP
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": [other]})
    assert web_az.members_group() is None
    with pytest.raises(SystemExit):
        web_az.members_group(refuse_other=True)
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": []})
    assert web_az.members_group(refuse_other=True) is None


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
    assert web_az.ensure_registration(NAME, URL, None) == {"id": "object-1", "appId": "client-1"}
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
    assert web_az.ensure_registration(NAME, URL, existing) is existing
    patch, = calls
    assert json.loads(patch[patch.index("--body") + 1])["groupMembershipClaims"] == "SecurityGroup"


class Answer:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def ends_in(days):
    end = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=days)
    return f"{end:%Y-%m-%dT%H:%M:%S}.1234567Z"


def credential(key, days, name="pdt-signin", lifetime=365):
    return {"keyId": key, "displayName": name, "endDateTime": ends_in(days),
            "startDateTime": ends_in(days - lifetime)}


def body_of(call):
    return json.loads(call[call.index("--body") + 1])


def url_of(call):
    return call[call.index("--url") + 1]


def test_the_container_app_holds_the_client_secret_and_the_gate_names_it(site):
    body = web_az.app_body(SETTINGS, site_app(), "image", IDENTITY, "https://vault/secrets/env",
                           None, "f" * 32, URL, "s3cret", "2027-12-11")
    assert body["properties"]["configuration"]["secrets"] == [
        {"name": "pdt-env", "keyVaultUrl": "https://vault/secrets/env", "identity": IDENTITY},
        {"name": "microsoft-provider-authentication-secret", "value": "s3cret"}]
    assert "s3cret" not in json.dumps([body["tags"], body["properties"]["template"]])
    assert {"name": "PDT_SIGNIN_ENDS", "value": "2027-12-11"} in body["properties"]["template"][
        "containers"][0]["env"]
    with_secret = web_az.auth_body(SETTINGS, "client-1", [GROUP], True)
    assert with_secret["properties"]["identityProviders"]["azureActiveDirectory"][
        "registration"]["clientSecretSettingName"] == "microsoft-provider-authentication-secret"
    without = web_az.auth_body(SETTINGS, "client-1", [GROUP], False)
    assert "clientSecretSettingName" not in without["properties"]["identityProviders"][
        "azureActiveDirectory"]["registration"]


def test_an_application_with_no_client_secret_gets_one_for_a_year(monkeypatch):
    calls = []
    created = {"keyId": "key-1", "secretText": "s3cret", "endDateTime": ends_in(365)}
    monkeypatch.setattr(web_az, "az", lambda *args: calls.append(args) or Answer(
        stdout=json.dumps(created)))
    assert web_az.ensure_signin_secret(SETTINGS, NAME, "object-1", None, False) == created
    add, = calls
    assert url_of(add) == "https://graph.microsoft.com/v1.0/applications/object-1/addPassword"
    wanted = body_of(add)["passwordCredential"]
    assert wanted["displayName"] == "pdt-signin"
    assert wanted["endDateTime"][:10] == ends_in(365)[:10]


def test_a_client_secret_the_app_holds_is_used_again_and_none_is_created(monkeypatch):
    calls = []
    monkeypatch.setattr(web_az, "az", lambda *args: calls.append(args) or Answer(1))
    monkeypatch.setattr(web_az, "az_json", lambda *args: calls.append(args) or {"value": [
        {"name": "pdt-env", "value": "other"},
        {"name": "microsoft-provider-authentication-secret", "value": "s3cret"}]})
    kept = credential("key-1", 200)
    assert web_az.ensure_signin_secret(SETTINGS, NAME, "object-1", kept, True) == kept | {
        "secretText": "s3cret"}
    read, = calls
    assert url_of(read).split("?")[0].endswith(f"/containerApps/{NAME}/listSecrets")


def test_a_client_secret_that_is_not_kept_is_replaced(monkeypatch):
    created = {"keyId": "key-2", "secretText": "new", "endDateTime": ends_in(365)}
    monkeypatch.setattr(web_az, "az", lambda *args: Answer(stdout=json.dumps(created)))
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": [
        {"name": "microsoft-provider-authentication-secret", "value": "s3cret"}]})
    assert web_az.ensure_signin_secret(SETTINGS, NAME, "object-1", credential("key-1", 200),
                                       False) == created


def test_a_client_secret_the_app_lost_is_created_again(monkeypatch):
    created = {"keyId": "key-2", "secretText": "new", "endDateTime": ends_in(365)}
    monkeypatch.setattr(web_az, "az", lambda *args: Answer(stdout=json.dumps(created)))
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": [
        {"name": "pdt-env", "value": "other"}]})
    assert web_az.ensure_signin_secret(SETTINGS, NAME, "object-1", credential("key-1", 200),
                                       True) == created


def test_the_container_app_holds_the_newest_pdt_client_secret_when_its_tag_names_the_end():
    newest = credential("key-2", 200)
    registered = {"passwordCredentials": [
        credential("key-1", 10), newest, credential("key-3", 900, "made by a person")]}
    assert web_az.held_signin_secret(registered, ends_in(200)[:10]) == newest
    assert web_az.held_signin_secret(registered, ends_in(10)[:10]) is None
    assert web_az.held_signin_secret(registered, ends_in(900)[:10]) is None
    assert web_az.held_signin_secret(None, "") is None


@pytest.mark.parametrize("days, lifetime, due", ((61, 365, False), (60, 365, True),
                                                 (11, 30, False), (10, 30, True)))
def test_a_client_secret_is_replaced_from_60_days_or_a_third_of_its_life_before_its_end(
        days, lifetime, due):
    renews = web_az.renew_day(credential("key-1", days, lifetime=lifetime))
    assert web_az.day_reached(renews) is due


def test_a_tag_that_is_no_date_counts_as_reached():
    assert web_az.day_reached("") is True


def test_a_new_client_secret_replaces_the_older_ones_pdt_created(monkeypatch):
    calls = []
    monkeypatch.setattr(web_az, "az_json", lambda *args: calls.append(args))
    registered = {"id": "object-1", "passwordCredentials": [
        credential("key-1", 30), credential("key-2", 365),
        credential("key-3", 30, "made by a person")]}
    web_az.remove_other_signin_secrets(registered, {"keyId": "key-2"})
    remove, = calls
    assert url_of(remove) == \
        "https://graph.microsoft.com/v1.0/applications/object-1/removePassword"
    assert body_of(remove) == {"keyId": "key-1"}


def test_a_tenant_policy_against_client_secrets_leaves_the_sign_in_without_one(monkeypatch):
    warnings = []
    monkeypatch.setattr(web_az.console, "warn", warnings.append)
    monkeypatch.setattr(web_az, "az", lambda *args: Answer(
        1, stderr="Credential type not allowed as per assigned policy 'Default policy'."))
    assert web_az.ensure_signin_secret(SETTINGS, NAME, "object-1", None, False) is None
    warning, = warnings
    assert "error page (HTTP 500)" in warning and "more than six groups" in warning


@pytest.mark.parametrize("days, kept", ((30, True), (-1, False)))
def test_a_refused_new_client_secret_leaves_the_held_one_until_its_end(monkeypatch, days, kept):
    warnings = []
    monkeypatch.setattr(web_az.console, "warn", warnings.append)
    monkeypatch.setattr(web_az, "az", lambda *args: Answer(
        1, stderr="Credential type not allowed as per assigned policy 'Default policy'."))
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": [
        {"name": "microsoft-provider-authentication-secret", "value": "s3cret"}]})
    held = credential("key-1", days)
    assert web_az.ensure_signin_secret(SETTINGS, NAME, "object-1", held, False) == (
        held | {"secretText": "s3cret"} if kept else None)
    warning, = warnings
    assert ("keeps the one it has" in warning) is kept


def test_a_policy_that_limits_the_lifetime_gets_a_client_secret_of_that_lifetime(monkeypatch):
    calls = []
    created = {"keyId": "key-1", "secretText": "s3cret", "endDateTime": ends_in(90)}
    answers = [Answer(1, stderr="Credential lifetime exceeds the max value allowed as per "
                                "assigned policy. Max allowed duration: P90D."),
               Answer(stdout=json.dumps(created))]
    monkeypatch.setattr(web_az, "az", lambda *args: calls.append(args) or answers.pop(0))
    assert web_az.ensure_signin_secret(SETTINGS, NAME, "object-1", None, False) == created
    assert body_of(calls[1])["passwordCredential"]["endDateTime"][:10] == ends_in(90)[:10]


def test_another_refusal_of_the_client_secret_stops_the_deploy(monkeypatch):
    monkeypatch.setattr(web_az, "az", lambda *args: Answer(1, stderr="Request_ResourceNotFound"))
    with pytest.raises(SystemExit):
        web_az.ensure_signin_secret(SETTINGS, NAME, "object-1", None, False)


def consent_calls(monkeypatch, grants, code=0):
    calls = []

    def az_json(*args):
        url = url_of(args)
        if "servicePrincipals(appId='client-1')" in url:
            return {"id": "sp-client"}
        if "servicePrincipals(appId='00000003-0000-0000-c000-000000000000')" in url:
            return {"id": "sp-graph"}
        assert url.endswith("/oauth2PermissionGrants?$filter=clientId eq 'sp-client'")
        return {"value": grants}

    monkeypatch.setattr(web_az, "az_json", az_json)
    monkeypatch.setattr(web_az, "az", lambda *args: calls.append(args) or Answer(code))
    return calls


def test_the_sign_in_permissions_are_granted_for_every_account_of_the_tenant(monkeypatch):
    calls = consent_calls(monkeypatch, [
        {"id": "grant-0", "resourceId": "sp-other", "consentType": "AllPrincipals",
         "scope": "openid profile email offline_access"},
        {"id": "grant-1", "resourceId": "sp-graph", "consentType": "Principal",
         "scope": "openid profile email offline_access"}])
    assert web_az.ensure_consent("client-1") is True
    create, = calls
    assert create[create.index("--method") + 1] == "post"
    assert url_of(create) == "https://graph.microsoft.com/v1.0/oauth2PermissionGrants"
    assert body_of(create) == {"clientId": "sp-client", "consentType": "AllPrincipals",
                               "resourceId": "sp-graph",
                               "scope": "openid profile email"}


def test_a_grant_that_misses_a_permission_gets_it_and_a_complete_one_is_left(monkeypatch):
    grant = {"id": "grant-1", "resourceId": "sp-graph", "consentType": "AllPrincipals",
             "scope": "User.Read openid"}
    calls = consent_calls(monkeypatch, [grant])
    assert web_az.ensure_consent("client-1") is True
    update, = calls
    assert update[update.index("--method") + 1] == "patch"
    assert url_of(update) == "https://graph.microsoft.com/v1.0/oauth2PermissionGrants/grant-1"
    assert body_of(update) == {"scope": "User.Read openid profile email"}
    grant["scope"] = "email profile openid"
    calls = consent_calls(monkeypatch, [grant])
    assert web_az.ensure_consent("client-1") is True and calls == []


def test_a_refused_grant_is_reported_and_does_not_stop_the_deploy(monkeypatch):
    consent_calls(monkeypatch, [], code=1)
    assert web_az.ensure_consent("client-1") is False
    calls = consent_calls(monkeypatch, [])
    monkeypatch.setattr(web_az, "az_json", lambda *args: None)
    assert web_az.ensure_consent("client-1") is False and calls == []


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
    ({"runningStatus": "Running", "tags": {"pdt-signin-secret-ends": "2026-01-01"}}, {}, "failed"),
    ({"runningStatus": "Running", "tags": {"pdt-signin-secret-ends": "none"}}, {}, "running"),
    ({"runningStatus": "Running", "tags": {"pdt-signin-secret-ends": "2999-01-01"}}, {},
     "running"),
))
def test_the_deployed_app_is_one_run_since_its_last_deploy(monkeypatch, app_props,
                                                           revision_props, status):
    def get(token, url, az_command, missing=(404,)):
        if "/revisions/site--abc" in url:
            return {"properties": {"createdTime": "2026-12-09T10:00:00+00:00", **revision_props}}
        return {"tags": app_props.pop("tags", {}),
                "properties": {"latestRevisionName": "site--abc", **app_props}}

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
    (("provider: microsoft", "provider: google"),
     "web.auth.provider: google sign-in is not yet available on the azure provider"),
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
