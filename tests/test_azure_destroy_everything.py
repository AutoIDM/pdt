"""Azure destroy: the "Not deleted:" section, and what `pdt destroy --everything` deletes."""

import pytest
from conftest import plain

from pdt import deploy_azure
from pdt.deploy_common import AUDIT_NAME

SETTINGS = {"subscription": "sub-1", "region": "eastus", "vault": "pdt-abc1234def",
            "resource_group": "pdt", "token": "t"}
MANAGED = {"tags": {"managed-by": "pdt"}}
ACCOUNT = deploy_azure.store_settings(SETTINGS)["account"]
ACTIVITY = {"properties": {"workspaceId": deploy_azure.audit_workspace_id(SETTINGS)}}


class Deployer:
    def __init__(self, objects=3):
        self.objects = objects

    def usage(self):
        return self.objects, 10


def last_app(**changes) -> deploy_azure.Retained:
    values = {"settings": SETTINGS, "name": "report", "objects": 3, "last_app": True,
              "deployer": Deployer(), "group": MANAGED, "group_resources": [MANAGED, MANAGED],
              "account": MANAGED, "workspace": MANAGED, "activity": ACTIVITY, **changes}
    return deploy_azure.Retained(**values)


def test_the_last_app_keeps_its_data_the_data_store_and_the_audit_logs():
    state = last_app()
    assert plain(state.kept(False)) == [
        f"the app's stored data: 3 objects under report/ in storage account {ACCOUNT}, "
        f"container pdt-data-{ACCOUNT.removeprefix('pdtdata')}",
        f"storage account {ACCOUNT}, the data store, which the next deploy uses again",
        f"Log Analytics workspace {AUDIT_NAME} in resource group pdt-data, the audit logs: each "
        "record is deleted 400 days after it was written",
    ]
    assert state.hint(False) == ("pdt destroy report --everything", "also delete the app's "
                                 "stored data, the data store, and the audit logs")
    assert state.actions(False) == []


def test_everything_on_the_last_app_deletes_the_data_store_and_the_audit_logs():
    state = last_app()
    assert state.kept(True) == [] and state.hint(True) is None
    assert plain(state.actions(True)) == [
        f"delete storage account {ACCOUNT}, the data store, and everything in it",
        "stop sending the Activity Log of subscription sub-1 to Log Analytics workspace "
        f"{AUDIT_NAME}",
        f"delete Log Analytics workspace {AUDIT_NAME} in resource group pdt-data and the audit "
        "logs in it, with no soft-delete to recover it from",
        "delete resource group pdt-data (nothing else is in it)",
    ]


def test_everything_deletes_the_workspace_before_the_group(monkeypatch):
    calls = []
    monkeypatch.setattr(deploy_azure, "run_quiet", lambda *args, **kwargs: calls.append(args))
    last_app().apply()
    assert [call[:3] for call in calls] == [
        ("rest", "--method", "delete"), ("monitor", "log-analytics", "workspace"),
        ("group", "delete", "--name")]
    assert "--force" in calls[1]


def test_a_group_holding_something_else_stays_and_the_account_goes(monkeypatch):
    calls = []
    monkeypatch.setattr(deploy_azure, "run_quiet", lambda *args, **kwargs: calls.append(args))
    state = last_app(group_resources=[MANAGED, {"tags": {}}])
    assert not any(line.startswith("delete resource group") for line in plain(state.actions(True)))
    state.apply()
    assert [call[:3] for call in calls][-1] == ("storage", "account", "delete")


def test_another_app_keeps_and_deletes_only_its_own_blobs(monkeypatch):
    state = last_app(last_app=False)
    assert len(state.kept(False)) == 1
    assert state.hint(False) == ("pdt destroy report --everything",
                                 "also delete the app's stored data")
    (line,) = plain(state.actions(True))
    assert line.startswith("delete the app's stored data: 3 objects under report/")
    calls = []
    monkeypatch.setattr(deploy_azure, "run_quiet", lambda *args, **kwargs: calls.append(args))
    state.apply()
    (call,) = calls
    assert call[:3] == ("storage", "blob", "delete-batch")
    assert call[call.index("--pattern") + 1] == "report/*"


def test_an_app_with_no_storage_keeps_nothing_of_its_own():
    state = last_app(last_app=False, deployer=None, objects=0)
    assert state.kept(False) == [] and state.hint(False) is None and state.actions(True) == []


def test_resources_pdt_did_not_make_are_neither_kept_nor_deleted():
    state = last_app(account={"tags": {}}, workspace={"tags": {}},
                     activity={"properties": {"workspaceId": "/elsewhere"}}, objects=0)
    assert state.kept(False) == [] and state.actions(True) == []


@pytest.mark.parametrize("others, last", [(["daily"], False), (None, False), ([], True)])
def test_the_last_app_is_the_last_in_the_subscription(monkeypatch, others, last):
    monkeypatch.setattr(deploy_azure, "subscription_apps", lambda settings, name: others)
    monkeypatch.setattr(deploy_azure, "arm_get", lambda *args, **kwargs: MANAGED)
    monkeypatch.setattr(deploy_azure, "arm_list", lambda *args, **kwargs: [MANAGED])
    state = deploy_azure.retained_state(SETTINGS, "report", Deployer(), True)
    assert state.last_app is last and state.objects == 3


def test_a_group_another_app_still_uses_never_makes_the_last_app(monkeypatch):
    monkeypatch.setattr(deploy_azure, "subscription_apps",
                        lambda settings, name: pytest.fail("read the subscription"))
    assert not deploy_azure.retained_state(SETTINGS, "report", None, False).last_app


def test_the_subscription_read_names_other_pdt_apps(monkeypatch):
    urls = []
    monkeypatch.setattr(deploy_azure, "arm_list", lambda token, url, command: urls.append(url) or [
        {"tags": {"managed-by": "pdt", "pdt-app": "report"}},
        {"tags": {"managed-by": "pdt", "pdt-app": "daily"}}])
    assert deploy_azure.subscription_apps(SETTINGS, "report") == ["daily"]
    assert "/subscriptions/sub-1/resources?" in urls[0] and "tagName" in urls[0]
