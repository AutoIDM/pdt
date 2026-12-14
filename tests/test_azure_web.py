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


class Answer:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def ends_in(days):
    end = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=days)
    return f"{end:%Y-%m-%dT%H:%M:%S}.1234567Z"


def credential(key, days, name="pdt-signin"):
    return {"keyId": key, "displayName": name, "endDateTime": ends_in(days)}


def body_of(call):
    return json.loads(call[call.index("--body") + 1])


def url_of(call):
    return call[call.index("--url") + 1]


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


def domain_group_obj(domain="example.com", group_id="domain-0", created="2026-01-01T00:00:00Z"):
    return {"id": group_id, "createdDateTime": created,
            "displayName": web_az.domain_group_name(domain),
            "description": web_az.domain_description(domain),
            "groupTypes": ["DynamicMembership"],
            "membershipRule": web_az.domain_rule(domain),
            "membershipRuleProcessingState": "On", "securityEnabled": True}


DOMAIN = domain_group_obj()


def test_a_domain_group_holds_member_accounts_of_that_domain_by_rule(monkeypatch):
    calls = []
    made = DOMAIN | {"id": "domain-1"}

    def az_json(*args):
        calls.append(args)
        return made if args[2] == "post" else {"value": [made]}

    monkeypatch.setattr(web_az, "az_json", az_json)
    assert web_az.ensure_domain_group("Example.com", DOMAIN) == "domain-0" and calls == []
    assert web_az.ensure_domain_group("Example.com", None) == "domain-1"
    body = body_of(calls[0])
    assert body["displayName"] == "pdt-domain-example.com"
    assert body["mailNickname"] == "pdt-domain-example-com"
    assert body["membershipRule"] == (
        '(user.userType -eq "Member") -and (user.userPrincipalName -endsWith "@example.com")')
    assert body["groupTypes"] == ["DynamicMembership"] and body["securityEnabled"] is True


def test_two_deploys_that_create_a_domain_group_at_once_keep_the_older_one(monkeypatch):
    deleted = []
    newer = DOMAIN | {"id": "domain-1", "createdDateTime": "2026-01-02T00:00:00Z"}
    monkeypatch.setattr(web_az, "az_json", lambda *args: newer if args[2] == "post" else {
        "value": [newer, DOMAIN]})
    monkeypatch.setattr(web_az, "az", lambda *args: deleted.append(url_of(args)) or Answer())
    assert web_az.ensure_domain_group("example.com", None) == "domain-0"
    assert deleted == ["https://graph.microsoft.com/v1.0/groups/domain-1"]


def test_a_refused_create_uses_the_domain_group_another_deploy_made(monkeypatch):
    monkeypatch.setattr(web_az, "az_json", lambda *args: None if args[2] == "post" else {
        "value": [DOMAIN]})
    assert web_az.ensure_domain_group("example.com", None) == "domain-0"


def test_a_tenant_that_cannot_make_a_domain_group_stops_the_deploy(monkeypatch):
    monkeypatch.setattr(web_az, "az_json", lambda *args: None)
    with pytest.raises(SystemExit):
        web_az.ensure_domain_group("example.com", None)


@pytest.mark.parametrize("found", (
    [DOMAIN | {"membershipRule": '(user.userType -eq "Member")'}],
    [DOMAIN | {"membershipRule": '(user.userType -eq "Guest")'}],
    [DOMAIN | {"membershipRuleProcessingState": "Paused"}],
    [DOMAIN | {"groupTypes": []}],
    [DOMAIN | {"description": "made by a person"}],
    [DOMAIN, DOMAIN | {"id": "domain-1"}],
))
def test_a_domain_group_that_pdt_did_not_make_stops_the_deploy(monkeypatch, found):
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": found})
    with pytest.raises(SystemExit):
        web_az.domain_group("example.com")


def test_a_domain_group_is_read_or_the_deploy_stops(monkeypatch):
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": [DOMAIN]})
    assert web_az.domain_group("example.com") == DOMAIN
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": []})
    assert web_az.domain_group("example.com") is None
    monkeypatch.setattr(web_az, "az_json", lambda *args: None)
    with pytest.raises(SystemExit):
        web_az.domain_group("example.com")


def sku(plan="AAD_PREMIUM", status="Enabled", units=None, provisioning="Success"):
    found = {"capabilityStatus": status,
             "servicePlans": [{"servicePlanName": plan, "provisioningStatus": provisioning}]}
    return found if units is None else found | {"prepaidUnits": {"enabled": units}}


@pytest.mark.parametrize("skus, premium", (
    ([sku()], True), ([sku("AAD_PREMIUM_P2", units=5)], True), ([sku("FLOW_P2_VIRAL")], False),
    ([sku(status="Suspended")], False), ([sku(units=0)], False),
    ([sku(provisioning="Disabled")], False), ([sku(status="Warning"), sku("AAD_PREMIUM_P2")], True),
))
def test_the_license_read_finds_an_active_entra_id_p1_or_p2(monkeypatch, skus, premium):
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": skus})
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
    assert web_az.audience_problems(app, {"example.com", "other.com"}) == ([], [])
    _stops, cautions = web_az.audience_problems(app, {"example.com", "other.com"},
                                                whole_tenant=True)
    assert cautions == ["allowed_domains: without an Entra ID P1 or P2 license, the Azure "
                        "sign-in cannot check a domain, so the accounts of the other domains "
                        "of your tenant can enter too: other.com"]
    app["auth"]["allowed_groups"] = ["sales"]
    _stops, cautions = web_az.audience_problems(app, {"example.com"})
    assert cautions == ["allowed_domains and allowed_groups add to each other: a person who "
                        "matches one of them can enter. A group does not limit the domains"]


def test_a_tenant_with_no_group_check_admits_every_account_of_the_tenant():
    provider = web_az.auth_body(SETTINGS, "client-1", None)[
        "properties"]["identityProviders"]["azureActiveDirectory"]
    assert "validation" not in provider
    assert provider["registration"]["openIdIssuer"].endswith("/tenant-1/v2.0")


@pytest.mark.parametrize("answer, count", (
    (Answer(stdout="3\n"), 3), (Answer(stdout="0"), 0), (Answer(stdout=""), None),
    (Answer(1, stderr="ERROR: Forbidden"), None)))
def test_the_guest_accounts_of_the_tenant_are_counted(monkeypatch, answer, count):
    monkeypatch.setattr(web_az, "az", lambda *args: answer)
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
        return {"id": GROUP} if "/groups/" in url_of(args) else {"value": [{"id": GROUP}]}

    monkeypatch.setattr(web_az, "az_json", az_json)
    assert web_az.group_id(GROUP.upper()) == GROUP
    assert web_az.group_id("sales team") == GROUP
    assert "mail%20eq%20%27sales%20team%27%20or%20displayName%20eq%20%27sales%20team%27" in \
        url_of(calls[1])
    monkeypatch.setattr(web_az, "az_json", lambda *args: None)
    assert web_az.group_id(GROUP) == GROUP


@pytest.mark.parametrize("name", ("sales@example.com", GROUP))
def test_a_group_that_is_not_a_security_group_stops_the_deploy(monkeypatch, name):
    group = {"id": GROUP, "securityEnabled": False}
    monkeypatch.setattr(web_az, "az_json", lambda *args: group if "/groups/" in url_of(args)
                        else {"value": [group]})
    with pytest.raises(SystemExit):
        web_az.group_id(name)


@pytest.mark.parametrize("found", ([], [{"id": "a"}, {"id": "b"}]))
def test_a_group_name_that_is_not_one_group_stops_the_deploy(monkeypatch, found):
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"value": found})
    with pytest.raises(SystemExit):
        web_az.group_id("sales")


WANTED_REGISTRATION = {
    "signInAudience": "AzureADMyOrg", "tags": ["managed-by-pdt"],
    "groupMembershipClaims": "SecurityGroup",
    "web": {"redirectUris": [URL + ".auth/login/aad/callback"],
            "implicitGrantSettings": {"enableIdTokenIssuance": True}}}


def test_a_new_app_is_registered_with_pdt_s_tag_in_one_call(monkeypatch):
    calls = []
    monkeypatch.setattr(web_az, "run_quiet", lambda *args, **kw: calls.append(args) or "")
    monkeypatch.setattr(web_az, "az_json", lambda *args: calls.append(args) or (
        None if args[:3] == ("ad", "sp", "show") else {"id": "object-1", "appId": "client-1"}))
    assert web_az.ensure_registration(NAME, URL, None) == {"id": "object-1", "appId": "client-1"}
    create, _show, service_principal = calls
    assert url_of(create) == "https://graph.microsoft.com/v1.0/applications"
    assert body_of(create) == {"displayName": NAME, **WANTED_REGISTRATION}
    assert service_principal == ("ad", "sp", "create", "--id", "client-1")


def test_an_existing_registration_is_updated_and_not_created_again(monkeypatch):
    calls = []
    monkeypatch.setattr(web_az, "run_quiet", lambda *args, **kw: calls.append(args) or "")
    monkeypatch.setattr(web_az, "az_json", lambda *args: {"id": "sp"})
    existing = {"id": "object-9", "appId": "client-9"}
    assert web_az.ensure_registration(NAME, URL, existing) is existing
    patch, = calls
    assert url_of(patch) == "https://graph.microsoft.com/v1.0/applications/object-9"
    assert body_of(patch) == WANTED_REGISTRATION


def test_an_unreadable_application_list_stops_and_registers_nothing(monkeypatch):
    monkeypatch.setattr(web_az, "az_json", lambda *args: None)
    with pytest.raises(SystemExit):
        web_az.registration(NAME)


def test_the_container_app_reads_the_client_secret_from_key_vault(site):
    body = web_az.app_body(SETTINGS, site_app(), "image", IDENTITY, "https://vault/secrets/env",
                           None, "f" * 32, URL, "https://vault/secrets/pdt-site-signin",
                           "2027-12-11")
    assert body["properties"]["configuration"]["secrets"] == [
        {"name": "pdt-env", "keyVaultUrl": "https://vault/secrets/env", "identity": IDENTITY},
        {"name": "microsoft-provider-authentication-secret",
         "keyVaultUrl": "https://vault/secrets/pdt-site-signin", "identity": IDENTITY}]
    assert "value" not in json.dumps(body["properties"]["configuration"]["secrets"])
    assert {"name": "PDT_SIGNIN_ENDS", "value": "2027-12-11"} in body["properties"]["template"][
        "containers"][0]["env"]
    with_secret = web_az.auth_body(SETTINGS, "client-1", [GROUP], True)
    assert with_secret["properties"]["identityProviders"]["azureActiveDirectory"][
        "registration"]["clientSecretSettingName"] == "microsoft-provider-authentication-secret"
    without = web_az.auth_body(SETTINGS, "client-1", [GROUP], False)
    assert "clientSecretSettingName" not in without["properties"]["identityProviders"][
        "azureActiveDirectory"]["registration"]


def new_secret(monkeypatch, answers, created=None):
    calls, stored = [], []
    created = created or {"keyId": "key-1", "secretText": "s3cret", "endDateTime": ends_in(365)}
    answers = answers or [Answer(stdout=json.dumps(created))]
    monkeypatch.setattr(web_az, "az", lambda *args: calls.append(args) or answers.pop(0))
    monkeypatch.setattr(web_az, "set_key_vault_secret",
                        lambda vault, name, payload, app: stored.append((vault, name, payload, app)))
    return calls, stored


@pytest.mark.parametrize("held", (None, credential("key-0", 200)))
def test_a_new_or_replaced_client_secret_is_kept_in_key_vault(monkeypatch, held):
    calls, stored = new_secret(monkeypatch, [])
    signin = web_az.ensure_signin_secret(SETTINGS, NAME, "pdt-site-signin", "site", "object-1",
                                         held, False)
    assert signin["keyId"] == "key-1" and "secretText" not in signin
    add, = calls
    assert url_of(add) == "https://graph.microsoft.com/v1.0/applications/object-1/addPassword"
    wanted = body_of(add)["passwordCredential"]
    assert wanted["displayName"] == "pdt-signin"
    assert wanted["endDateTime"][:10] == ends_in(365)[:10]
    assert stored == [("pdt-abc1234def", "pdt-site-signin", "s3cret", "site")]


def test_a_client_secret_the_app_holds_is_kept_and_none_is_created(monkeypatch):
    calls, stored = new_secret(monkeypatch, [])
    held = credential("key-1", 200)
    assert web_az.ensure_signin_secret(SETTINGS, NAME, "pdt-site-signin", "site", "object-1",
                                       held, True) is held
    assert calls == [] and stored == []


def test_the_app_holds_the_newest_client_secret_its_tag_names():
    newest = credential("key-2", 200)
    registered = {"passwordCredentials": [
        credential("key-1", 10), newest, credential("key-3", 900, "made by a person")]}
    assert web_az.held_signin_secret(registered, ends_in(200)[:10]) == newest
    assert web_az.held_signin_secret(registered, ends_in(100)[:10]) is None
    assert web_az.held_signin_secret(
        {"passwordCredentials": [credential("key-3", 900, "made by a person")]},
        ends_in(900)[:10]) is None
    assert web_az.held_signin_secret(None, "") is None


@pytest.mark.parametrize("lifetime, early", ((365, 60), (90, 30), (30, 10), (1, 0)))
def test_a_client_secret_is_replaced_60_days_or_a_third_of_its_lifetime_before_its_end(
        lifetime, early):
    end = datetime.date(2027, 6, 30)
    start = end - datetime.timedelta(days=lifetime)
    renew = web_az.renew_day({"startDateTime": f"{start}T10:00:00Z",
                              "endDateTime": f"{end}T10:00:00Z"})
    assert renew == str(end - datetime.timedelta(days=early))
    assert web_az.day_reached("") is True


def test_a_new_client_secret_removes_all_but_the_one_the_app_held_before(monkeypatch):
    calls = []
    monkeypatch.setattr(web_az, "az_json", lambda *args: calls.append(args))
    registered = {"id": "object-1", "passwordCredentials": [
        credential("key-1", 30), credential("key-2", 55), credential("key-4", -1),
        credential("key-3", 30, "made by a person")]}
    web_az.remove_old_signin_secrets(registered, {"keyId": "key-5"}, credential("key-2", 55))
    assert [url_of(call) for call in calls] == [
        "https://graph.microsoft.com/v1.0/applications/object-1/removePassword"] * 2
    assert [body_of(call) for call in calls] == [{"keyId": "key-1"}, {"keyId": "key-4"}]


def test_a_tenant_policy_against_client_secrets_leaves_the_sign_in_without_one(monkeypatch):
    warnings = []
    monkeypatch.setattr(web_az.console, "warn", warnings.append)
    new_secret(monkeypatch, [Answer(
        1, stderr="Credential type not allowed as per assigned policy 'Default policy'.")])
    assert web_az.ensure_signin_secret(SETTINGS, NAME, "sid", "site", "object-1", None,
                                       False) is None
    warning, = warnings
    assert "error page (HTTP 500)" in warning and "more than six groups" in warning


@pytest.mark.parametrize("days, kept", ((20, True), (-1, False)))
def test_a_policy_that_allows_no_new_client_secret_keeps_the_one_the_app_holds(
        monkeypatch, days, kept):
    warnings = []
    monkeypatch.setattr(web_az.console, "warn", warnings.append)
    _calls, stored = new_secret(monkeypatch, [Answer(1, stderr="not allowed as per policy")])
    held = credential("key-1", days)
    assert web_az.ensure_signin_secret(SETTINGS, NAME, "sid", "site", "object-1", held,
                                       False) is (held if kept else None)
    assert stored == [] and ("keeps the one it has" in warnings[0]) is kept


@pytest.mark.parametrize("refusal, days", (
    ("Max allowed duration: P90D.", 89), ("Max allowed duration: P6M.", 179),
    ("Max allowed duration: P1Y.", 364), ("lifetime of at most 30 days", 29),
    ("Max allowed duration: P1D.", 1)))
def test_a_policy_that_limits_the_lifetime_gets_a_client_secret_a_day_shorter(
        monkeypatch, refusal, days):
    calls, _stored = new_secret(monkeypatch, [
        Answer(1, stderr="Credential lifetime exceeds the max value allowed as per assigned "
                         f"policy. {refusal}"),
        Answer(stdout=json.dumps({"keyId": "key-1", "secretText": "s", "endDateTime": "x"}))])
    web_az.ensure_signin_secret(SETTINGS, NAME, "sid", "site", "object-1", None, False)
    assert body_of(calls[1])["passwordCredential"]["endDateTime"][:10] == ends_in(days)[:10]


def test_a_policy_that_names_no_lifetime_is_not_asked_again(monkeypatch):
    calls, _stored = new_secret(monkeypatch, [Answer(1, stderr="as per policy: P0D")])
    assert web_az.ensure_signin_secret(SETTINGS, NAME, "sid", "site", "object-1", None,
                                       False) is None
    assert len(calls) == 1


def test_another_refusal_of_the_client_secret_stops_the_deploy(monkeypatch):
    new_secret(monkeypatch, [Answer(1, stderr="Request_ResourceNotFound")])
    with pytest.raises(SystemExit):
        web_az.ensure_signin_secret(SETTINGS, NAME, "sid", "site", "object-1", None, False)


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
    monkeypatch.setattr(web_az.time, "sleep", lambda seconds: None)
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


def test_consent_waits_for_the_service_principal_of_a_new_application(monkeypatch):
    calls = consent_calls(monkeypatch, [])
    answer = web_az.az_json
    lags = [None, None]
    monkeypatch.setattr(web_az, "az_json", lambda *args: lags.pop(0) if lags and (
        "appId='client-1'" in url_of(args)) else answer(*args))
    assert web_az.ensure_consent("client-1") is True
    assert lags == [] and len(calls) == 1


def test_a_refused_grant_is_reported_and_does_not_stop_the_deploy(monkeypatch):
    consent_calls(monkeypatch, [], code=1)
    assert web_az.ensure_consent("client-1") is False
    calls = consent_calls(monkeypatch, [])
    monkeypatch.setattr(web_az, "az_json", lambda *args: None)
    assert web_az.ensure_consent("client-1") is False and calls == []


def test_the_deploy_waits_until_the_gate_answers(monkeypatch):
    statuses = [(503, ""), (0, ""), (401, "")]
    monkeypatch.setattr(web_az, "gate_status", lambda url: statuses.pop(0))
    monkeypatch.setattr(web_az.time, "sleep", lambda seconds: None)
    web_az.wait_for_gate(URL, "site")
    assert statuses == []


@pytest.mark.parametrize("location", (
    "https://login.microsoftonline.com/tenant-1/oauth2/v2.0/authorize?client_id=x",
    URL + ".auth/login/aad?post_login_redirect_uri=/"))
def test_a_redirect_to_the_sign_in_is_the_gate(monkeypatch, location):
    monkeypatch.setattr(web_az, "gate_status", lambda url: (302, location))
    web_az.wait_for_gate(URL, "site")


@pytest.mark.parametrize("status, location", (
    (200, ""), (302, URL + "login"), (302, "https://login.microsoftonline.com.evil.example/"),
    (503, "")))
def test_an_open_app_or_an_app_that_never_answers_fails_the_deploy(monkeypatch, status, location):
    monkeypatch.setattr(web_az, "gate_status", lambda url: (status, location))
    monkeypatch.setattr(web_az.time, "sleep", lambda seconds: None)
    with pytest.raises(SystemExit):
        web_az.wait_for_gate(URL, "site")


def test_the_gate_check_follows_no_redirect(monkeypatch):
    def refuse(request, timeout):
        handler = web_az.NoRedirect()
        assert handler.redirect_request(request, None, 302, "Found", {}, "https://elsewhere/") \
            is None
        raise web_az.urllib.error.HTTPError(request.full_url, 302, "Found",
                                            {"Location": "https://elsewhere/"}, None)

    monkeypatch.setattr(web_az.GATE_OPENER, "open", refuse)
    assert web_az.gate_status(URL) == (302, "https://elsewhere/")
    assert any(isinstance(handler, web_az.NoRedirect) for handler in web_az.GATE_OPENER.handlers)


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
        "Container Apps built-in authentication", "Container Registry (Basic, shared)",
        "Key Vault: 1 secret(s), read at each start"]


def test_an_instance_kept_running_bills_the_idle_rate_only_when_it_serves_no_request(
        site, monkeypatch):
    asked = []
    monkeypatch.setattr(web_az, "web_prices", lambda region, currency: asked.append(currency) or {
        "idle vCPU": 0.002, "idle memory": 0.0005, "requests": 0.4})
    prices = Future()
    prices.set_result(({"vCPU": 0.01, "memory": 0.001, "registry": 0.1}, "EUR", "converted"))
    cost = web_az.web_cost(site_app(WEB_APP + "  resources: {min_instances: 1}\n"), SETTINGS,
                           prices, None, 0)
    active = 7 * (20 * 21.7 + 2 * 8.7)
    assert cost.items[0][1] == pytest.approx(active * (1 * 0.01 + 2 * 0.001))
    label, amount = cost.items[1]
    assert label == "1 idle instance(s) kept running"
    assert amount == pytest.approx((730 * 3600 - active) * (1 * 0.002 + 2 * 0.0005))
    assert not any(item[0].startswith("Requests") for item in cost.items)
    assert asked == ["EUR"]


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
))
def test_validate_names_what_azure_does_not_take(site, change, problem):
    add_app(site, "other", "schedule: hourly\n")
    site_app(WEB_APP.replace(*change))
    assert any(problem in found for found in config.validate_app("site"))


def test_a_web_app_with_microsoft_sign_in_is_valid_on_azure(site):
    site_app(WEB_APP + "  resources: {cpu: 2, memory: 4GiB, timeout: 240}\n")
    assert config.validate_app("site") == []


@pytest.mark.parametrize("storage", ("{read: [other]}", "{enabled: false, read: [other]}"))
def test_a_web_app_that_reads_another_app_s_files_is_valid_on_azure(site, storage):
    add_app(site, "other", "schedule: hourly\n")
    site_app(WEB_APP.replace("app_profile: web", f"app_profile: web\nstorage: {storage}"))
    assert config.validate_app("site") == []


def test_app_body_sets_storage_read_urls_also_without_own_storage(site):
    body = web_az.app_body(SETTINGS, site_app(), "image", IDENTITY, None, None, "f" * 32, URL,
                           read_urls={"other": "abfs://c@a.dfs.core.windows.net/other/"})
    env = {var["name"]: var["value"] for var in body["properties"]["template"]["containers"][0]["env"]}
    assert "PDT_STORAGE_URL" not in env
    assert json.loads(env["PDT_STORAGE_READ_URLS"]) == {
        "other": "abfs://c@a.dfs.core.windows.net/other/"}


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
                           "f" * 32, URL, google_uri=google_uri)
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
                             ("shared_locks", []), ("access_token", "t"), ("read_state", state),
                             ("read_held_roles", None), ("check_shared_names", None),
                             ("refuse_profile_change", None),
                             ("check_environment", None), ("acr_arm_auth_enabled", True),
                             ("secret_state", (True, None)), ("job_name", NAME),
                             ("report_cloud_name", None), ("google_secret", None)):
        monkeypatch.setattr(web_az, function, lambda *args, result=result, **kw: result)
    plan = []
    monkeypatch.setattr(web_az, "show_plan", lambda actions, cost: plan.extend(actions) or 0)
    site_app(GOOGLE_APP + "storage: false\n")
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
