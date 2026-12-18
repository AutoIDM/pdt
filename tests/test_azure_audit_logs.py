"""Azure audit logs: the pdt-audit workspace in pdt-data and the diagnostic settings that feed it."""

import json

import pytest

from pdt import deploy_azure
from pdt.deploy_common import AUDIT_NAME, AUDIT_RETENTION_DAYS

SETTINGS = {"subscription": "sub-1", "region": "eastus", "vault": "pdt-abc1234def",
            "resource_group": "pdt",
            "token": "t"}
WORKSPACE_ID = (f"/subscriptions/sub-1/resourceGroups/{deploy_azure.STORE_GROUP}"
                f"/providers/Microsoft.OperationalInsights/workspaces/{AUDIT_NAME}")
MANAGED = {"tags": {"managed-by": "pdt"}}


def held(logs, workspace=WORKSPACE_ID):
    return {"properties": {"workspaceId": workspace,
                           "logs": [{**entry, "enabled": True} for entry in logs]}}


def setting(logs, current=None):
    return deploy_azure.AuditSetting("label", "/scope", tuple(logs), current)


def full_audit(store_found=True, **changes):
    vault = ({"categoryGroup": "audit"},)
    store = deploy_azure.audit_logs("StorageRead", "StorageWrite", "StorageDelete")
    activity = deploy_azure.audit_logs("Administrative", "Security", "Policy")
    audit = deploy_azure.Audit(
        SETTINGS, MANAGED, {**MANAGED, "properties": {"retentionInDays": AUDIT_RETENTION_DAYS}},
        setting(vault, held(vault)), setting(store, held(store)),
        setting(activity, held(activity)), store_found)
    for key, value in changes.items():
        setattr(audit, key, value)
    return audit


def test_the_workspace_lives_in_the_group_destroy_keeps():
    assert deploy_azure.audit_workspace_id(SETTINGS) == WORKSPACE_ID


def test_a_missing_setting_is_changed():
    assert setting([{"category": "StorageRead"}]).changed(WORKSPACE_ID)


def test_a_setting_that_sends_every_wanted_log_to_the_workspace_is_unchanged():
    logs = deploy_azure.audit_logs("StorageRead", "StorageWrite")
    current = held([*logs, {"category": "Transaction"}], WORKSPACE_ID.upper())
    assert not setting(logs, current).changed(WORKSPACE_ID)


@pytest.mark.parametrize("current", [
    held([{"category": "StorageRead"}], "/other/workspace"),
    held([{"category": "StorageWrite"}]),
    {"properties": {"workspaceId": WORKSPACE_ID,
                    "logs": [{"category": "StorageRead", "enabled": False}]}},
])
def test_another_workspace_or_a_missing_or_disabled_log_is_changed(current):
    assert setting([{"category": "StorageRead"}], current).changed(WORKSPACE_ID)


def test_the_body_turns_on_each_log_for_the_workspace():
    body = setting([{"categoryGroup": "audit"}]).body(WORKSPACE_ID)
    assert body == {"properties": {"workspaceId": WORKSPACE_ID,
                                   "logs": [{"categoryGroup": "audit", "enabled": True}]}}


def test_a_subscription_that_holds_everything_has_nothing_to_do():
    assert full_audit().actions() == []


def test_a_new_subscription_plans_the_workspace_and_every_setting():
    audit = full_audit(workspace=None)
    for item in (audit.vault, audit.store, audit.activity):
        item.current = None
    lines = [str(line) for line in audit.actions()]
    assert len(lines) == 4
    assert lines[0].startswith("create Log Analytics workspace")
    assert "400 days" in lines[0] and "destroy" in lines[0]
    assert all(line.startswith("send ") for line in lines[1:])


def test_the_data_store_setting_waits_for_its_storage_account():
    audit = full_audit(store_found=False)
    audit.store.current = None
    assert audit.settings_to_write() == []
    audit.store_coming = True
    assert audit.settings_to_write() == [audit.store]


def test_a_changed_retention_is_planned_and_written(monkeypatch):
    audit = full_audit(workspace={**MANAGED, "properties": {"retentionInDays": 30}})
    assert [str(line).split(" ")[0] for line in audit.actions()] == ["keep"]
    calls = record_az(monkeypatch)
    audit.apply()
    assert calls == [["monitor", "log-analytics", "workspace", "update", "--resource-group",
                      deploy_azure.STORE_GROUP, "--workspace-name", AUDIT_NAME,
                      "--retention-time", str(AUDIT_RETENTION_DAYS)]]


def record_az(monkeypatch):
    calls = []
    monkeypatch.setattr(deploy_azure, "register_providers", lambda names: None)
    monkeypatch.setattr(deploy_azure, "run_quiet",
                        lambda *args, **kwargs: calls.append(list(args)) or "")
    return calls


def test_apply_makes_the_group_and_workspace_before_the_settings(monkeypatch):
    audit = full_audit(group=None, workspace=None)
    for item in (audit.vault, audit.store, audit.activity):
        item.current = None
    calls = record_az(monkeypatch)
    audit.apply()
    assert calls[0][:3] == ["group", "create", "--name"]
    assert calls[0][3] == deploy_azure.STORE_GROUP
    assert calls[1][:4] == ["monitor", "log-analytics", "workspace", "create"]
    assert calls[1][calls[1].index("--retention-time") + 1] == str(AUDIT_RETENTION_DAYS)
    puts = calls[2:]
    assert [call[:3] for call in puts] == [["rest", "--method", "put"]] * 3
    urls = [call[call.index("--url") + 1] for call in puts]
    assert all(f"/providers/Microsoft.Insights/diagnosticSettings/{AUDIT_NAME}?api-version="
               in url for url in urls)
    bodies = [json.loads(call[call.index("--body") + 1]) for call in puts]
    assert all(body["properties"]["workspaceId"] == WORKSPACE_ID for body in bodies)


def test_a_workspace_pdt_did_not_make_stops_the_deploy(capsys):
    with pytest.raises(SystemExit):
        deploy_azure.audit_check(full_audit(workspace={"tags": {}}))
    assert "audit-logs: false" in capsys.readouterr().out


def test_audit_reads_read_the_store_setting_only_when_its_account_exists(monkeypatch):
    urls = []

    def arm_get(token, url, az_command, missing=(404,)):
        urls.append(url)
        if "/storageAccounts/" in url and "diagnosticSettings" not in url:
            return None
        return MANAGED

    monkeypatch.setattr(deploy_azure, "arm_get", arm_get)
    audit = deploy_azure.audit_reads(SETTINGS)
    assert not audit.store_found and audit.store.current is None
    assert not any("blobServices" in url for url in urls)
    assert audit.vault.current == MANAGED and audit.activity.current == MANAGED
    assert audit.activity.scope == "/subscriptions/sub-1"


def test_destroy_names_the_kept_workspace(monkeypatch):
    monkeypatch.setattr(deploy_azure, "arm_get", lambda *args, **kwargs: MANAGED)
    line = str(deploy_azure.audit_kept(SETTINGS))
    assert line.startswith("kept: Log Analytics workspace") and "400 days" in line
    monkeypatch.setattr(deploy_azure, "arm_get", lambda *args, **kwargs: None)
    assert deploy_azure.audit_kept(SETTINGS) is None


def test_a_new_store_does_not_create_the_group_the_audit_logs_made(monkeypatch):
    calls = []
    monkeypatch.setattr(deploy_azure, "az_json",
                        lambda *args: {"name": "pdt-data"} if args[:2] == ("group", "show")
                        else None)
    monkeypatch.setattr(deploy_azure, "run_quiet", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(deploy_azure, "register_providers", lambda names: None)
    monkeypatch.setattr(deploy_azure, "assign_role", lambda *args, **kwargs: None)
    store = deploy_azure.store_settings({"subscription": "sub-1"})
    deploy_azure.ensure_store({**SETTINGS, "deployer_object_id": "me",
                               "deployer_principal_type": "User"}, store, False)
    assert not any(call[:2] == ("group", "create") for call in calls)
