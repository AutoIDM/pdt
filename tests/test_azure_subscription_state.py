import pytest

from pdt import deploy_azure

SUB = {"id": "79ee0bd6-0000-0000-0000-000000000000", "name": "Pay-As-You-Go"}


@pytest.mark.parametrize("state", [{"state": "Enabled"}, {"state": "PastDue"}, {}])
def test_an_enabled_past_due_or_unknown_subscription_has_no_problem(state):
    assert deploy_azure.subscription_problem(SUB | state) == ""


def test_a_disabled_subscription_names_the_state_and_the_fix():
    message = deploy_azure.subscription_problem({**SUB, "state": "Disabled"})
    assert "Pay-As-You-Go" in message
    assert SUB["id"] in message
    assert "Disabled" in message
    assert deploy_azure.SUBSCRIPTIONS_URL in message
    assert "platform.subscription" in message


TENANT = {"id": "aaaa0000-0000-0000-0000-000000000000",
          "tenantId": "aaaa0000-0000-0000-0000-000000000000",
          "name": "N/A(tenant level account)", "state": "Enabled"}


def test_a_tenant_level_account_is_not_a_subscription():
    message = deploy_azure.subscription_problem(TENANT)
    assert "tenant (directory) id, not a subscription id" in message
    assert "platform.subscription" in message


def test_a_tenant_level_account_is_never_chosen(monkeypatch, capsys):
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: [TENANT])
    with pytest.raises(SystemExit):
        deploy_azure.choose_subscription({"name": "app1"}, TENANT["id"], True)
    assert "your Azure account has no subscription yet" in capsys.readouterr().out
