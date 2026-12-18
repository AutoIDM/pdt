"""Audit logs: the `audit-logs` key, and the Google Cloud policy and log sink changes."""

import json

import pytest
from conftest import add_app

from pdt import deploy_common
from pdt import deploy_google_cloud as google
from pdt.config import merged_app, validate, validate_app

PROJECT = "my-project"
POLICY_URL = f"{google.RESOURCE_MANAGER_API}/projects/{PROJECT}"


def test_audit_logs_are_on_unless_pdt_yml_turns_them_off(project):
    add_app(project, "my-report")
    assert merged_app("my-report")["audit_logs"] is True
    (project / "pdt.yml").write_text("platform:\n  provider: azure\naudit-logs: false\n")
    assert merged_app("my-report")["audit_logs"] is False
    assert validate() == []


def test_audit_logs_must_be_true_or_false(project):
    (project / "pdt.yml").write_text('platform:\n  provider: azure\naudit-logs: "off"\n')
    assert "pdt.yml: audit-logs must be true or false" in validate()


def test_audit_logs_in_an_app_says_where_it_belongs(project):
    add_app(project, "my-report", "audit-logs: false\n")
    assert validate_app("my-report") == [
        "my-report/pdt.yml: 'audit-logs' belongs in the top level of the project's pdt.yml, "
        "not here"]


def test_the_cost_estimate_names_the_audit_logs_it_leaves_out():
    cost = deploy_common.CostEstimate([], "list prices", "excludes network egress")
    assert deploy_common.exclude_audit(cost).excludes == (
        "excludes network egress, plus audit log volume")
    assert deploy_common.exclude_audit(
        deploy_common.CostEstimate([], "list prices")).excludes == "excludes audit log volume"


def test_both_services_are_missing_from_a_policy_with_no_audit_configs():
    assert google.audit_missing({"bindings": []}) == list(google.AUDIT_SERVICES)


def test_all_services_with_both_log_types_turns_on_every_service():
    policy = {"auditConfigs": [{"service": "allServices", "auditLogConfigs": [
        {"logType": "ADMIN_READ"}, {"logType": "DATA_READ"}, {"logType": "DATA_WRITE"}]}]}
    assert google.audit_missing(policy) == []


def test_a_service_with_only_one_log_type_is_missing():
    policy = {"auditConfigs": [{"service": "storage.googleapis.com",
                                "auditLogConfigs": [{"logType": "DATA_READ"}]}]}
    assert google.audit_missing(policy) == list(google.AUDIT_SERVICES)


def test_turning_on_keeps_other_services_types_and_exemptions():
    policy = {"auditConfigs": [
        {"service": "bigquery.googleapis.com", "auditLogConfigs": [{"logType": "DATA_READ"}]},
        {"service": "storage.googleapis.com", "auditLogConfigs": [
            {"logType": "ADMIN_READ"},
            {"logType": "DATA_READ", "exemptedMembers": ["user:robot@example.com"]}]}]}
    configs = google.with_audit_logs(policy, ["storage.googleapis.com",
                                              "secretmanager.googleapis.com"])
    assert configs == [
        {"service": "bigquery.googleapis.com", "auditLogConfigs": [{"logType": "DATA_READ"}]},
        {"service": "storage.googleapis.com", "auditLogConfigs": [
            {"logType": "ADMIN_READ"},
            {"logType": "DATA_READ", "exemptedMembers": ["user:robot@example.com"]},
            {"logType": "DATA_WRITE"}]},
        {"service": "secretmanager.googleapis.com", "auditLogConfigs": [
            {"logType": "DATA_READ"}, {"logType": "DATA_WRITE"}]}]
    assert google.audit_missing({"auditConfigs": configs}) == []
    # The policy read stays as it was.
    assert len(policy["auditConfigs"]) == 2


def fake_policy_api(monkeypatch, policies, conflicts=0):
    """api_json for getIamPolicy and setIamPolicy, answering each read from `policies`."""
    calls = []
    left = [conflicts]

    def api_json(url, data=None, method=None):
        body = json.loads(data) if data else None
        calls.append((url, body))
        if url.endswith(":getIamPolicy"):
            return policies.pop(0)
        if left[0]:
            left[0] -= 1
            raise google.ApiReadError(url, 409)
        return body["policy"]

    monkeypatch.setattr(google, "api_json", api_json)
    monkeypatch.setattr(google.time, "sleep", lambda seconds: None)
    return calls


def test_the_policy_write_changes_only_the_audit_configs(monkeypatch):
    calls = fake_policy_api(monkeypatch, [{"bindings": [{"role": "roles/owner"}], "etag": "e1"}])
    google.turn_on_audit_logs(PROJECT)
    url, body = calls[-1]
    assert url == f"{POLICY_URL}:setIamPolicy"
    assert body["updateMask"] == "auditConfigs"
    assert set(body["policy"]) == {"auditConfigs", "etag"}
    assert body["policy"]["etag"] == "e1"
    assert [entry["service"] for entry in body["policy"]["auditConfigs"]] == list(
        google.AUDIT_SERVICES)


def test_a_policy_that_already_logs_is_not_written(monkeypatch):
    on = {"auditConfigs": google.with_audit_logs({}, list(google.AUDIT_SERVICES)), "etag": "e"}
    calls = fake_policy_api(monkeypatch, [on])
    google.turn_on_audit_logs(PROJECT)
    assert [url for url, _ in calls] == [f"{POLICY_URL}:getIamPolicy"]


def test_a_write_that_meets_a_newer_policy_reads_it_again(monkeypatch):
    calls = fake_policy_api(monkeypatch, [{"etag": "e1"}, {"etag": "e2"}], conflicts=1)
    google.turn_on_audit_logs(PROJECT)
    writes = [body for url, body in calls if url.endswith(":setIamPolicy")]
    assert [body["policy"]["etag"] for body in writes] == ["e1", "e2"]


def test_no_permission_names_the_role_and_the_key(monkeypatch, capsys):
    def api_json(url, data=None, method=None):
        if url.endswith(":getIamPolicy"):
            return {"etag": "e"}
        raise google.ApiReadError(url, 403, "denied")

    monkeypatch.setattr(google, "api_json", api_json)
    with pytest.raises(SystemExit):
        google.turn_on_audit_logs(PROJECT)
    err = capsys.readouterr().out
    assert "roles/resourcemanager.projectIamAdmin" in err
    assert "audit-logs: false" in err


def audit(bucket=None, sink=None, missing=()):
    return google.Audit(PROJECT, list(missing), bucket, sink)


def pdt_bucket(**changes):
    return {"description": google.AUDIT_DESCRIPTION,
            "retentionDays": deploy_common.AUDIT_RETENTION_DAYS, **changes}


def pdt_sink(state: google.Audit, **changes):
    return {"description": google.AUDIT_DESCRIPTION, "destination": state.destination,
            "filter": google.AUDIT_FILTER, **changes}


def test_a_project_that_holds_everything_has_nothing_to_do():
    state = audit(pdt_bucket())
    state.sink = pdt_sink(state)
    assert state.actions() == []


def test_a_new_project_plans_the_bucket_the_sink_and_the_logs():
    lines = [str(line) for line in audit(missing=google.AUDIT_SERVICES).actions()]
    assert len(lines) == 3
    assert lines[0].startswith("create log bucket") and "400 days" in lines[0]
    assert lines[1].startswith("create log sink")
    assert "Cloud Storage and Secret Manager" in lines[2]


def test_a_changed_retention_or_filter_is_planned_as_an_update():
    state = audit(pdt_bucket(retentionDays=30))
    state.sink = pdt_sink(state, filter="severity>=ERROR")
    assert state.bucket_changed and state.sink_changed
    assert [str(line).split(" ")[0] for line in state.actions()] == ["keep", "update"]


def test_a_disabled_sink_is_turned_back_on():
    state = audit(pdt_bucket())
    state.sink = pdt_sink(state, disabled=True)
    assert state.sink_changed


def test_the_sink_routes_every_audit_log():
    for log in ("activity", "data_access", "system_event", "policy"):
        assert f'LOG_ID("cloudaudit.googleapis.com/{log}")' in google.AUDIT_FILTER


def test_a_bucket_that_is_not_pdts_stops_the_deploy(capsys):
    with pytest.raises(SystemExit):
        google.audit_owned({"description": "my own logs"}, "log bucket pdt-audit")
    assert "not managed by PDT" in capsys.readouterr().out


def test_a_bucket_a_destroy_deleted_is_restored_before_the_sink(monkeypatch):
    bucket = pdt_bucket(lifecycleState="DELETE_REQUESTED")
    google.audit_owned(bucket, "log bucket pdt-audit")
    state = audit(bucket)
    assert [str(line).split(",")[0] for line in state.actions()][0].startswith(
        "restore log bucket")
    writes = []
    monkeypatch.setattr(google, "rest_write",
                        lambda url, body, fallback, method=None: writes.append(url))
    state.apply()
    assert writes[0].endswith(f"/buckets/{deploy_common.AUDIT_NAME}:undelete")
    assert "/sinks" in writes[1]


def test_apply_creates_the_bucket_before_the_sink(monkeypatch):
    writes = []
    monkeypatch.setattr(google, "rest_write",
                        lambda url, body, fallback, method=None: writes.append((url, body)))
    monkeypatch.setattr(google, "turn_on_audit_logs", lambda project: writes.append("policy"))
    audit(missing=google.AUDIT_SERVICES).apply()
    bucket, sink, policy = writes
    assert bucket[0].endswith(f"/buckets?bucketId={deploy_common.AUDIT_NAME}")
    assert bucket[1]["retentionDays"] == deploy_common.AUDIT_RETENTION_DAYS
    assert sink[1]["name"] == deploy_common.AUDIT_NAME
    assert sink[1]["destination"].endswith(f"/buckets/{deploy_common.AUDIT_NAME}")
    assert policy == "policy"
