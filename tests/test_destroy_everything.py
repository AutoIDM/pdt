"""`pdt destroy --everything`, and the "Not deleted:" section every destroy shows before it asks."""

import sys

from conftest import add_app, plain

from pdt import cli, config, deploy, deploy_common
from pdt import deploy_google_cloud as google
from pdt.deploy_common import EVERYTHING_ENV

PROJECT = "my-project"
BUCKET = "pdt-store-abc"


def retained(**changes) -> google.Retained:
    values = {"project": PROJECT, "name": "report", "bucket": BUCKET, "bucket_present": True,
              "objects": 3, "last_app": True, "audit_bucket": {"description": "Managed by PDT"},
              "audit_sink": {"description": "Managed by PDT"}, "audit_on": True, **changes}
    return google.Retained(**values)


def test_the_flag_reaches_the_provider_script_as_an_env_var(project):
    assert deploy.provider_env(everything=True)[EVERYTHING_ENV] == "1"
    assert EVERYTHING_ENV not in deploy.provider_env()


def test_the_cli_passes_the_flag_to_destroy(project, monkeypatch):
    add_app(project, "report")
    calls = []
    monkeypatch.setattr(deploy, "destroy", lambda name, assume_yes=False, everything=False:
                        calls.append((name, everything)) or 0)
    monkeypatch.setattr(sys, "argv", ["pdt", "destroy", "report", "--everything"])
    assert cli.main() == 0
    config.mark_deployed("report", True)
    monkeypatch.setattr(sys, "argv", ["pdt", "destroy", "--all", "--yes", "--everything"])
    assert cli.main() == 0
    assert calls == [("report", True), ("report", True)]


def test_destroy_everything_reads_the_env_var(monkeypatch):
    monkeypatch.delenv(EVERYTHING_ENV, raising=False)
    assert not deploy_common.destroy_everything()
    monkeypatch.setenv(EVERYTHING_ENV, "1")
    assert deploy_common.destroy_everything()


def test_the_hint_names_the_data_store_and_audit_logs_only_after_the_last_app():
    assert deploy_common.everything_hint("report", False) == (
        "pdt destroy report --everything", "also delete the app's stored data")
    assert deploy_common.everything_hint("report", True)[1] == (
        "also delete the app's stored data, the data store, and the audit logs")


def test_the_not_deleted_section_names_each_kept_thing_and_the_command(capsys):
    deploy.confirm(["delete Cloud Run job pdt-report"], assume_yes=True,
                   kept=retained().kept(False), hint=retained().hint(False))
    out = capsys.readouterr().out
    assert out.index("Plan:") < out.index("Not deleted:")
    assert "the app's stored data: 3 objects under report/ in bucket pdt-store-abc" in out
    assert "bucket pdt-store-abc, the data store, which the next deploy uses again" in out
    assert "log bucket pdt-audit, the audit logs: each record is deleted 400 days" in out
    assert "pdt destroy report --everything" in out


def test_nothing_kept_prints_no_section(capsys):
    deploy.show_kept([], None)
    assert capsys.readouterr().out == ""


def test_another_app_keeps_only_its_stored_data():
    state = retained(last_app=False)
    assert plain(state.kept(False)) == [
        "the app's stored data: 3 objects under report/ in bucket pdt-store-abc"]
    assert state.hint(False) == deploy_common.everything_hint("report", False)
    assert plain(state.actions(True)) == [
        "delete the app's stored data: 3 objects under report/ in bucket pdt-store-abc"]


def test_an_app_with_nothing_stored_has_no_hint():
    state = retained(last_app=False, objects=0)
    assert state.kept(False) == [] and state.hint(False) is None
    assert state.actions(True) == []


def test_everything_keeps_nothing_and_plans_each_deletion():
    state = retained()
    assert state.kept(True) == [] and state.hint(True) is None
    assert state.actions(False) == []
    actions = plain(state.actions(True))
    assert actions[0].startswith("delete bucket pdt-store-abc, the data store, and everything")
    assert "3 objects of the app's stored data" in actions[0]
    assert actions[1] == "delete log sink pdt-audit"
    assert actions[2].startswith("delete log bucket pdt-audit and the audit logs in it")
    assert actions[3].startswith("turn off Data Access audit logs for Cloud Storage")


def test_everything_deletes_the_data_store_then_the_audit_logs(monkeypatch):
    calls = []
    monkeypatch.setattr(google, "run_quiet", lambda *args, **kwargs: calls.append(args[:3]))
    monkeypatch.setattr(google, "turn_off_audit_logs", lambda project: calls.append("policy"))
    retained().apply()
    assert calls == [("storage", "rm", "--recursive"), ("logging", "sinks", "delete"),
                     ("logging", "buckets", "delete"), "policy"]


def test_everything_on_another_app_deletes_only_its_folder(monkeypatch):
    calls = []
    monkeypatch.setattr(google, "run_quiet", lambda *args, **kwargs: calls.append(args))
    retained(last_app=False).apply()
    assert [args[3] for args in calls] == [f"gs://{BUCKET}/report/"]


def test_a_deleted_or_foreign_audit_bucket_is_not_counted(monkeypatch):
    answers = {
        ("logging", "buckets"): {"description": "Managed by PDT",
                                 "lifecycleState": "DELETE_REQUESTED"},
        ("logging", "sinks"): {"description": "my own sink"},
        ("projects", "get-iam-policy"): {},
    }
    monkeypatch.setattr(google, "describe_json", lambda *args: answers[args[:2]])
    state = google.retained_state(PROJECT, "report", BUCKET, False, True)
    assert not state.audit_present
    assert state.kept(False) == [] and state.actions(True) == []


def test_turning_off_keeps_all_services_and_other_log_types():
    policy = {"auditConfigs": [
        {"service": "allServices", "auditLogConfigs": [{"logType": "DATA_READ"}]},
        {"service": "storage.googleapis.com", "auditLogConfigs": [
            {"logType": "ADMIN_READ"}, {"logType": "DATA_READ"}, {"logType": "DATA_WRITE"}]},
        {"service": "secretmanager.googleapis.com", "auditLogConfigs": [
            {"logType": "DATA_READ"}, {"logType": "DATA_WRITE"}]},
    ]}
    assert google.without_audit_logs(policy) == [
        {"service": "allServices", "auditLogConfigs": [{"logType": "DATA_READ"}]},
        {"service": "storage.googleapis.com", "auditLogConfigs": [{"logType": "ADMIN_READ"}]},
    ]
    assert len(policy["auditConfigs"]) == 3
