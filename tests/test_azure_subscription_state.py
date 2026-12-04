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
