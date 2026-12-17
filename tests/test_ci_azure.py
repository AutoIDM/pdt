import base64
import json
import subprocess
import urllib.error

import pytest

from conftest import add_app
from pdt import config, deploy_azure

ACCOUNT = {
    "id": "11111111-1111-1111-1111-111111111111",
    "name": "Pay-As-You-Go",
    "user": {"name": "someone@example.com", "type": "user"},
}
OTHER = {
    "id": "22222222-2222-2222-2222-222222222222",
    "name": "Production",
    "user": {"name": "someone@example.com", "type": "user"},
}
DEPLOYER = "33333333-3333-3333-3333-333333333333"


def jwt_for(claims: dict) -> str:
    segment = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"header.{segment}.signature"


@pytest.fixture
def azure_app(project, monkeypatch):
    monkeypatch.delenv("PDT_AZURE_SUBSCRIPTION", raising=False)
    monkeypatch.delenv("PDT_AZURE_DEPLOYER_OBJECT_ID", raising=False)
    add_app(project, "my-report", "schedule: daily\ntimezone: Etc/UTC\n")
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: ACCOUNT)
    monkeypatch.setattr(deploy_azure, "access_token",
                        lambda: jwt_for({"oid": DEPLOYER}))
    return config.merged_app("my-report")


def chosen(monkeypatch, result=OTHER):
    calls = []

    def record(app, requested, can_ask):
        calls.append(requested)
        return result

    monkeypatch.setattr(deploy_azure, "choose_subscription", record)
    monkeypatch.setattr(deploy_azure, "run_quiet", lambda *args, **kwargs: "")
    return calls


def saved(monkeypatch):
    calls = []

    def record(app, key, value):
        calls.append(value)
        return config.find_project() / "pdt.yml"

    monkeypatch.setattr(config, "save_platform_key", record)
    return calls


def test_an_unset_subscription_uses_the_active_azure_login(azure_app, monkeypatch):
    calls = chosen(monkeypatch)
    settings = deploy_azure.preflight(azure_app, deploy_azure.azure_settings(azure_app))
    assert calls == []
    assert settings["subscription"] == ACCOUNT["id"]
    assert settings["deployer_object_id"] == DEPLOYER
    assert settings["deployer_principal_type"] == "User"


def test_a_placeholder_subscription_uses_the_active_azure_login(project, azure_app, monkeypatch):
    (project / "pdt.yml").write_text(
        f"platform:\n  provider: azure\n  subscription: \"{deploy_azure.PLACEHOLDER_SUBSCRIPTION}\"\n")
    app = config.merged_app("my-report")
    calls = chosen(monkeypatch)
    settings = deploy_azure.preflight(app, deploy_azure.azure_settings(app))
    assert calls == []
    assert settings["subscription"] == ACCOUNT["id"]


def test_a_configured_subscription_that_differs_from_the_login_is_looked_up(
        project, azure_app, monkeypatch):
    (project / "pdt.yml").write_text(
        f"platform:\n  provider: azure\n  subscription: \"{OTHER['id']}\"\n")
    app = config.merged_app("my-report")
    calls = chosen(monkeypatch)
    settings = deploy_azure.preflight(app, deploy_azure.azure_settings(app))
    assert calls == [OTHER["id"]]
    assert settings["subscription"] == OTHER["id"]


def test_a_configured_subscription_that_matches_the_login_is_not_looked_up(
        project, azure_app, monkeypatch):
    (project / "pdt.yml").write_text(
        f"platform:\n  provider: azure\n  subscription: \"{ACCOUNT['id']}\"\n")
    app = config.merged_app("my-report")
    calls = chosen(monkeypatch)
    deploy_azure.preflight(app, deploy_azure.azure_settings(app))
    assert calls == []


def test_an_unattended_run_does_not_write_the_subscription_into_the_project(
        azure_app, monkeypatch):
    chosen(monkeypatch)
    writes = saved(monkeypatch)
    deploy_azure.preflight(azure_app, deploy_azure.azure_settings(azure_app))
    assert writes == []


def test_a_person_at_the_keyboard_still_gets_the_subscription_written_back(
        azure_app, monkeypatch):
    chosen(monkeypatch)
    writes = saved(monkeypatch)
    monkeypatch.setattr(deploy_azure, "can_prompt", lambda interactive: True)
    deploy_azure.preflight(azure_app, deploy_azure.azure_settings(azure_app))
    assert writes == [ACCOUNT["id"]]


def test_an_unattended_run_with_an_unknown_subscription_names_the_fix(
        project, azure_app, monkeypatch, capsys):
    (project / "pdt.yml").write_text(
        "platform:\n  provider: azure\n  subscription: \"not-a-subscription\"\n")
    app = config.merged_app("my-report")
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: (
        ACCOUNT if args[:2] == ("account", "show") else [ACCOUNT, OTHER]))
    with pytest.raises(SystemExit):
        deploy_azure.preflight(app, deploy_azure.azure_settings(app))
    out = " ".join(capsys.readouterr().out.split())
    assert "set platform.subscription in pdt.yml, or set PDT_AZURE_SUBSCRIPTION" in out


@pytest.mark.parametrize("filler", ["", "a", "ab", "abc"])
def test_the_deployer_object_id_comes_out_of_the_access_token(filler):
    token = jwt_for({"oid": DEPLOYER, "appid": filler})
    assert deploy_azure.object_id_from_token(token) == DEPLOYER


def test_a_token_without_an_object_id_claim_gives_an_empty_answer():
    assert deploy_azure.object_id_from_token(jwt_for({"appid": "x"})) == ""


@pytest.mark.parametrize("token", ["one.two", "a.@@@@.c"])
def test_an_unreadable_token_gives_an_empty_answer(token):
    assert deploy_azure.object_id_from_token(token) == ""


def test_the_deployer_object_id_environment_variable_wins(azure_app, monkeypatch):
    chosen(monkeypatch)
    monkeypatch.setenv("PDT_AZURE_DEPLOYER_OBJECT_ID", DEPLOYER)
    monkeypatch.setattr(deploy_azure, "access_token", lambda: jwt_for({"oid": "other"}))
    settings = deploy_azure.preflight(azure_app, deploy_azure.azure_settings(azure_app))
    assert settings["deployer_object_id"] == DEPLOYER


def test_a_service_principal_login_is_recorded_as_a_service_principal(azure_app, monkeypatch):
    account = dict(ACCOUNT, user={"name": "systemAssignedIdentity", "type": "servicePrincipal"})
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: account)
    chosen(monkeypatch)
    settings = deploy_azure.preflight(azure_app, deploy_azure.azure_settings(azure_app))
    assert settings["deployer_object_id"] == DEPLOYER
    assert settings["deployer_principal_type"] == "ServicePrincipal"


def test_an_unattended_run_with_no_azure_login_names_the_command_to_run(
        azure_app, monkeypatch, capsys):
    def refuse_input(prompt=""):
        raise AssertionError(f"pdt asked a question: {prompt}")

    monkeypatch.setattr("builtins.input", refuse_input)
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: None)
    with pytest.raises(SystemExit):
        deploy_azure.preflight(azure_app, deploy_azure.azure_settings(azure_app))
    assert "az login --service-principal" in capsys.readouterr().out


def test_shared_names_do_not_change_once_the_subscription_is_written_back(
        project, azure_app, monkeypatch):
    chosen(monkeypatch)
    first = deploy_azure.preflight(azure_app, deploy_azure.azure_settings(azure_app))
    (project / "pdt.yml").write_text(
        f"platform:\n  provider: azure\n  subscription: \"{ACCOUNT['id']}\"\n")
    app = config.merged_app("my-report")
    later = deploy_azure.preflight(app, deploy_azure.azure_settings(app))
    assert first["suffix"] == later["suffix"]
    assert first["storage"] == later["storage"]
    assert first["vault"] == later["vault"]
    assert first["registry"] == later["registry"]


SETTINGS = {"subscription": ACCOUNT["id"], "resource_group": "pdt",
            "storage": "pdt32bc31109c", "vault": "pdt-32bc31109c",
            "registry": "pdt32bc31109c"}


def shared(kind: str, name: str) -> dict:
    return {"type": kind, "name": name, "id": f"/rg/pdt/{name}",
            "tags": {"managed-by": "pdt"}}


def test_a_deploy_stops_when_the_group_holds_a_pdt_vault_under_another_name(
        monkeypatch, capsys):
    with pytest.raises(SystemExit):
        deploy_azure.check_shared_names(dict(SETTINGS), [
            shared("Microsoft.KeyVault/vaults", "pdt-1aee26cd68")])
    out = capsys.readouterr().out
    assert "pdt-1aee26cd68" in out
    assert "pdt-32bc31109c" in out
    assert "subscription" in out
    assert "pdt.yml" in out


def test_a_deploy_continues_when_the_group_holds_only_the_expected_names():
    deploy_azure.check_shared_names(dict(SETTINGS), [
        shared("Microsoft.KeyVault/vaults", "pdt-32bc31109c"),
        shared("Microsoft.Storage/storageAccounts", "pdt32bc31109c"),
        dict(shared("Microsoft.KeyVault/vaults", "theirs"), tags={}),
    ])
    deploy_azure.check_shared_names(dict(SETTINGS), [])
    deploy_azure.check_shared_names(dict(SETTINGS), None)


def choose_subscription_answering(monkeypatch, answer):
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: [ACCOUNT, OTHER])
    monkeypatch.setattr("builtins.input", lambda prompt="": answer)
    return saved(monkeypatch)


@pytest.mark.parametrize("answer, expected", [
    (OTHER["id"], OTHER), (OTHER["name"], OTHER), ("1", ACCOUNT)])
def test_a_typed_id_name_or_number_from_the_list_is_saved(azure_app, monkeypatch, answer,
                                                          expected):
    calls = choose_subscription_answering(monkeypatch, answer)
    assert deploy_azure.choose_subscription(azure_app, "", True) == expected
    assert calls == [expected["id"]]


def test_a_typed_subscription_id_not_in_the_list_says_what_to_type(azure_app, monkeypatch, capsys):
    calls = choose_subscription_answering(monkeypatch, "not-my-subscription")
    with pytest.raises(SystemExit):
        deploy_azure.choose_subscription(azure_app, "", True)
    assert calls == []
    message = capsys.readouterr().out
    assert "type a number from the list or one of the subscription ids" in message


def test_in_a_menu_the_marked_subscription_is_saved(azure_app, monkeypatch, press):
    calls = choose_subscription_answering(monkeypatch, "")
    press("down", "enter")
    assert deploy_azure.choose_subscription(azure_app, "", True) == OTHER
    assert calls == [OTHER["id"]]


def test_the_last_line_of_the_menu_takes_a_typed_subscription_id(
        azure_app, monkeypatch, press, capsys):
    calls = choose_subscription_answering(monkeypatch, OTHER["id"])
    press("down", "down", "enter", "down", "down", "enter")
    assert deploy_azure.choose_subscription(azure_app, "", True) == OTHER
    assert calls == [OTHER["id"]]
    out = capsys.readouterr().out
    assert "> Another subscription\n" in out and "Type the id of the subscription: " in out
    assert "[1-2" not in out
    monkeypatch.setattr("builtins.input", lambda prompt="": "1")
    with pytest.raises(SystemExit):
        deploy_azure.choose_subscription(azure_app, "", True)
    assert "type one of the subscription ids" in capsys.readouterr().out


TENANT = "44444444-4444-4444-4444-444444444444"


@pytest.mark.parametrize("status, header, expected", [
    (401, f'Bearer authorization_uri="https://login.windows.net/{TENANT}", error="invalid_token"',
     TENANT),
    (404, "", ""),
])
def test_the_tenant_of_a_subscription_comes_from_the_answer_with_no_sign_in(
        monkeypatch, status, header, expected):
    def refuse(url, timeout):
        raise urllib.error.HTTPError(url, status, "", {"WWW-Authenticate": header}, None)

    monkeypatch.setattr(deploy_azure.READ_OPENER, "open", refuse)
    assert deploy_azure.subscription_tenant(OTHER["id"]) == expected


def test_a_subscription_in_another_directory_logs_in_to_that_directory(azure_app, monkeypatch):
    lists = [[{**ACCOUNT, "tenantId": "home"}], [{**OTHER, "tenantId": TENANT}]]
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: lists.pop(0))
    monkeypatch.setattr(deploy_azure, "subscription_tenant", lambda subscription: TENANT)
    logins = []
    monkeypatch.setattr(deploy_azure, "login", logins.append)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    assert deploy_azure.choose_subscription(azure_app, OTHER["id"], True)["id"] == OTHER["id"]
    assert logins == [OTHER["id"]]


def test_a_login_with_no_role_in_the_subscription_names_the_role_and_not_a_new_subscription(
        monkeypatch, capsys):
    monkeypatch.setattr(deploy_azure, "subscription_tenant", lambda subscription: TENANT)
    runs = []

    def run(args, **kwargs):
        runs.append(args)
        return subprocess.CompletedProcess(args, 1, "", "No subscriptions found for guest@example.com.")

    monkeypatch.setattr(deploy_azure.subprocess, "run", run)
    with pytest.raises(SystemExit):
        deploy_azure.login(OTHER["id"])
    assert runs[0][-2:] == ["--tenant", TENANT]
    out = capsys.readouterr().out
    assert "guest@example.com has no role in Azure subscription" in out
    assert "Contributor" in out
    assert "Create one" not in out


def test_an_already_visible_subscription_skips_the_tenant_lookup(azure_app, monkeypatch):
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: [ACCOUNT])
    monkeypatch.setattr(deploy_azure, "subscription_tenant",
                        lambda subscription: pytest.fail("should not look up tenant"))
    assert deploy_azure.choose_subscription(azure_app, ACCOUNT["id"], True)["id"] == ACCOUNT["id"]


def test_missing_role_in_the_subscription_tenant_stops_without_offering_other_subscriptions(
        azure_app, monkeypatch, capsys):
    available = [
        {**ACCOUNT, "tenantId": "home", "user": {"name": "home@example.com"}},
        {"id": "sub-other-in-tenant", "name": "Other", "tenantId": TENANT,
         "user": {"name": "guest@example.com"}},
    ]
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: available)
    monkeypatch.setattr(deploy_azure, "subscription_tenant", lambda subscription: TENANT)
    with pytest.raises(SystemExit):
        deploy_azure.choose_subscription(azure_app, OTHER["id"], True)
    out = capsys.readouterr().out
    assert "guest@example.com has no role in Azure subscription" in out
    assert "home@example.com" not in out
    assert "not one of your subscriptions" not in out
