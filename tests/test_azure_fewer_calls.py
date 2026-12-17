import json

import pytest
from rich.text import Text

from conftest import built_image, fake_azure_reads
from pdt import deploy_azure
from pdt import deploy_azure_container_apps as azure
from pdt.deploy_common import CLOUD_NAME_ENV, DEPLOY_TAG, FORCE_ENV, REBUILD_ENV, SECRET_TAG

SUBSCRIPTION = "11111111-1111-1111-1111-111111111111"
SHARED = deploy_azure.Environment("pdt-shared", "pdt-eastus2", True)
APP = {"name": "report", "schedule": "0 0 * * *", "storage": False, "storage_read": [],
       "platform": {}, "pause": False}
MANAGED = {"tags": {"managed-by": "pdt"}}
GROUP = MANAGED | {"location": "eastus2"}
ARM_AUTH = {"properties": {"policies": {"azureADAuthenticationAsArmPolicy": {"status": "enabled"}}}}
JOB = {"tags": {"managed-by": "pdt", "pdt-app": "report"},
       "identity": {"principalId": "job-principal"},
       "properties": {"runningState": "Ready"}}
ASSIGNED = [{"id": "/assignment", "condition": None}]
PRESENT = {
    ("group", "show"): GROUP,
    ("acr", "show"): MANAGED | ARM_AUTH,
    ("containerapp", "env", "show"): MANAGED,
    ("identity", "show"): MANAGED | {"id": "/identity", "properties": {"principalId": "runner"}},
    ("monitor", "log-analytics", "workspace", "show"): MANAGED,
    ("containerapp", "job", "show"): JOB,
    ("lock", "show"): {"name": "held"},
    ("keyvault", "show"): MANAGED,
    ("role", "assignment", "list"): ASSIGNED,
}


def settings() -> dict:
    return {
        "subscription": SUBSCRIPTION, "resource_group": "pdt", "region": "eastus2",
        "registry": "pdtregistry", "environment": SHARED, "identity": "pdt-runner",
        "workspace": "pdt-logs", "vault": "pdt-vault", "deployer_object_id": "deployer",
        "deployer_name": "someone@example.com", "deployer_principal_type": "User", "suffix": "abc1234def", "token": "t", "tenant": "tenant",
    }


MISSING = {("identity", "create"): {"id": "/identity", "principalId": "runner"}}
CHECK_ROLES = azure.check_roles
CONTRIBUTOR = [
    {"actions": ["*"], "notActions": ["Microsoft.Authorization/*/Delete",
                                      "Microsoft.Authorization/*/Write",
                                      "Microsoft.Authorization/elevateAccess/Action"]},
    {"actions": ["Microsoft.Storage/storageAccounts/blobServices/containers/write"],
     "notActions": []},
    {"actions": ["Microsoft.Authorization/*/read"], "notActions": []},
]
OWNER = [{"actions": ["*"], "notActions": []}]


def deploy(monkeypatch, answers, job_after=None, plan_only=False, reconcile=None, target=None,
           app=APP, permissions=None, calls=None):
    calls = [] if calls is None else calls

    def answer(args):
        calls.append(args)
        matches = [key for key in answers if args[:len(key)] == key]
        return answers[max(matches, key=len)] if matches else None

    def tsv(*args):
        calls.append(args)
        return "Registered" if args[:2] == ("provider", "show") else "value"

    fake_azure_reads(monkeypatch, lambda *command: answer(command))
    if permissions is not None:
        monkeypatch.setattr(azure, "check_roles", CHECK_ROLES)
        answers = answers | {("rest", "--method", "get"): permissions}
    if target:
        monkeypatch.setattr(azure, "target_labels", lambda *args: target)
    for module in (azure, deploy_azure):
        monkeypatch.setattr(module, "az_json", lambda *args: answer(args))
        monkeypatch.setattr(module, "az_tsv", tsv)
        monkeypatch.setattr(module, "run_quiet", lambda *args, **kwargs: answer(args) or "")
    monkeypatch.setattr(azure, "preflight", lambda app, requested: settings())
    monkeypatch.setattr(azure, "azure_settings", lambda app: {})
    monkeypatch.setattr(azure, "build_in_cloud", lambda *args: False)
    monkeypatch.setattr(azure, "gather_secrets", lambda app: {})
    monkeypatch.setattr(azure, "check_shared_names", lambda settings, resources: None)
    monkeypatch.setattr(azure, "image_action", lambda app, text, cloud_builder="": text)
    monkeypatch.setattr(azure, "cost_estimate_for", lambda *args: None)
    monkeypatch.setattr(azure, "confirm", lambda *args: True)
    monkeypatch.setattr(azure, "build_image", lambda *args: None)
    monkeypatch.setattr(azure, "ensure_image", built_image)
    monkeypatch.setattr(azure, "pushed_image", lambda settings, name: f"{name}@sha256:1")
    monkeypatch.setattr(azure, "reconcile_job", reconcile or (lambda *args: job_after))
    assert azure.deploy(app, True, plan_only) == 0
    return calls


def ran(calls, *prefix):
    return [call for call in calls if call[:len(prefix)] == prefix]


def test_a_deploy_with_everything_in_place_makes_no_redundant_call(monkeypatch):
    calls = deploy(monkeypatch, PRESENT, job_after=JOB)
    assert ran(calls, "provider") == []
    assert ran(calls, "group", "create") == []
    assert len(ran(calls, "group", "show")) == 2
    assert ran(calls, "monitor", "log-analytics", "workspace", "get-shared-keys") == []
    assert ran(calls, "acr", "config") == []
    assert [call[4] for call in ran(calls, "containerapp", "job", "show")] == [
        azure.job_name(settings(), "report")]
    assert [json.loads(call[6]) for call in ran(calls, "rest")] == [
        {"tags": azure.job_tags("report", "f" * 32) | {DEPLOY_TAG: "target"}}]
    assert [call for call in calls if call[:2] == ("role", "assignment")
            and call[2] != "list"] == []


def test_a_job_with_no_store_of_its_own_gets_read_access_and_the_folder_urls(monkeypatch):
    store = deploy_azure.store_settings(settings())
    container = {"properties": {"metadata": {"managed_by": "pdt"}}}
    answers = PRESENT | {("storage", "account", "show"): MANAGED,
                         ("storage", "container-rm", "show"): container}
    reconciled = []
    calls = deploy(monkeypatch, answers, app=APP | {"storage_read": ["client1"]},
                   reconcile=lambda *args: reconciled.append(args) or JOB)
    [args] = reconciled
    storage_url, read_urls = args[6], args[10]
    assert storage_url is None
    assert read_urls == {"client1": deploy_azure.store_url(store, "client1")}
    conditions = [json.loads(call[4])["condition"]
                  for call in ran(calls, "role", "assignment", "update")]
    assert deploy_azure.store_condition("report", ["client1"], write=False) in conditions


def tagged(value: str) -> dict:
    return PRESENT | {("containerapp", "job", "show"): JOB | {"tags": JOB["tags"] | {DEPLOY_TAG: value}},
                      ("rest", "--method", "patch"): {}}


@pytest.mark.parametrize("plan_only", [False, True])
def test_an_app_unchanged_since_its_last_deploy_reads_one_job_and_writes_nothing(
        monkeypatch, capsys, plan_only):
    monkeypatch.delenv(FORCE_ENV, raising=False)
    monkeypatch.delenv(REBUILD_ENV, raising=False)
    calls = deploy(monkeypatch, tagged("target"), plan_only=plan_only)
    assert calls == [("containerapp", "job", "show", "--name", azure.job_name(settings(), "report"))]
    out = " ".join(capsys.readouterr().out.split())
    if plan_only:
        assert "report is unchanged since its last deploy, so a deploy would change nothing." in out
    else:
        assert "report is unchanged since its last deploy; nothing was changed." in out


@pytest.mark.parametrize("name, reason", [
    ("report", ""),
    ("quarterly-license-usage-report", " (Azure allows at most 32 characters)"),
])
def test_a_deploy_reports_the_job_name_also_when_the_app_is_unchanged(monkeypatch, tmp_path,
                                                                       name, reason):
    monkeypatch.delenv(FORCE_ENV, raising=False)
    monkeypatch.delenv(REBUILD_ENV, raising=False)
    monkeypatch.setenv(CLOUD_NAME_ENV, str(tmp_path / "cloud-name"))
    monkeypatch.setitem(APP, "name", name)
    deploy(monkeypatch, tagged("target"))
    assert Text.from_markup((tmp_path / "cloud-name").read_text()).plain == (
        f"Azure job {name} -> {azure.job_name(settings(), name)}{reason}")


@pytest.mark.parametrize("env, value", [(None, "0" * 32), (FORCE_ENV, "target"),
                                        (REBUILD_ENV, "target")])
def test_a_full_deploy_removes_the_tag_after_its_reads_and_writes_it_last(monkeypatch, env, value):
    monkeypatch.delenv(FORCE_ENV, raising=False)
    monkeypatch.delenv(REBUILD_ENV, raising=False)
    if env:
        monkeypatch.setenv(env, "1")
    calls = deploy(monkeypatch, tagged(value), job_after=JOB)
    writes = ran(calls, "rest", "--method", "patch")
    assert [json.loads(write[6]) for write in writes] == [
        {"tags": JOB["tags"]},
        {"tags": azure.job_tags("report", "f" * 32) | {DEPLOY_TAG: "target"}}]
    assert {write[4] for write in writes} == {azure.job_url(settings(), azure.job_name(settings(),
                                                                                     "report"))}
    assert all({"show", "list"} & set(call[:4]) for call in calls[:calls.index(writes[0])])
    assert calls[-1] == writes[1]


@pytest.mark.parametrize("plan_only", [False, True])
def test_a_change_of_env_values_alone_writes_the_secret_and_the_tags(monkeypatch, plan_only):
    monkeypatch.delenv(FORCE_ENV, raising=False)
    monkeypatch.delenv(REBUILD_ENV, raising=False)
    answers = PRESENT | {("containerapp", "job", "show"): JOB | {"tags": JOB["tags"] | {
        DEPLOY_TAG: "target", SECRET_TAG: "old"}}, ("rest", "--method", "patch"): {}}
    calls = deploy(monkeypatch, answers, plan_only=plan_only,
                   target={DEPLOY_TAG: "target", SECRET_TAG: "new"})
    writes = [call[:3] for call in calls[1:]]
    if plan_only:
        assert writes == []
        return
    assert writes == [("keyvault", "secret", "show"), ("keyvault", "secret", "set"),
                      ("rest", "--method", "patch")]
    assert json.loads(calls[-1][6]) == {
        "tags": JOB["tags"] | {DEPLOY_TAG: "target", SECRET_TAG: "new"}}


def test_a_full_deploy_removes_the_secret_tag_too(monkeypatch):
    answers = PRESENT | {("containerapp", "job", "show"): JOB | {"tags": JOB["tags"] | {
        DEPLOY_TAG: "old", SECRET_TAG: "old"}}, ("rest", "--method", "patch"): {}}
    calls = deploy(monkeypatch, answers, job_after=JOB, target={DEPLOY_TAG: "new", SECRET_TAG: "s"})
    [removed, written] = [json.loads(call[6]) for call in ran(calls, "rest", "--method", "patch")]
    assert removed == {"tags": JOB["tags"]}
    assert written == {"tags": azure.job_tags("report", "f" * 32) | {DEPLOY_TAG: "new",
                                                                    SECRET_TAG: "s"}}


def test_a_deploy_that_fails_at_the_job_writes_no_tag(monkeypatch):
    writes = []
    monkeypatch.setattr(azure, "write_tags",
                        lambda settings, job, tags: writes.append(tags) or True)
    monkeypatch.setattr(azure, "report_job_failure", lambda settings, job: None)
    with pytest.raises(SystemExit):
        deploy(monkeypatch, PRESENT, reconcile=lambda *args: azure.fail("refused"))
    assert writes == []


def test_the_target_covers_each_place_value_and_not_the_token_or_the_deployer():
    values = azure.place_values(settings())
    assert values["environment"] == repr(SHARED)
    assert {"subscription", "region", "resource_group", "identity", "workspace", "registry",
            "vault"} < values.keys()
    assert "token" not in values and "deployer_object_id" not in values


def test_a_first_deploy_registers_providers_and_creates_and_reads_what_it_needs(monkeypatch):
    calls = deploy(monkeypatch, MISSING, job_after=JOB)
    assert [call[3] for call in ran(calls, "provider", "show")] == [
        "Microsoft.KeyVault", "Microsoft.ManagedIdentity", "Microsoft.App",
        "Microsoft.ContainerRegistry", "Microsoft.OperationalInsights"]
    assert [call[3] for call in ran(calls, "group", "create")] == ["pdt-shared", "pdt"]
    assert ran(calls, "monitor", "log-analytics", "workspace", "get-shared-keys")
    assert ran(calls, "containerapp", "env", "create")
    assert ran(calls, "acr", "config", "authentication-as-arm", "update")
    assert [call[4] for call in ran(calls, "containerapp", "job", "show")] == [
        azure.job_name(settings(), "report"), azure.legacy_job_name("report")]
    assert ran(calls, "containerapp", "job", "execution") == []


@pytest.mark.parametrize("missing, provider", [
    (("keyvault", "show"), "Microsoft.KeyVault"),
    (("identity", "show"), "Microsoft.ManagedIdentity"),
    (("acr", "show"), "Microsoft.ContainerRegistry"),
    (("monitor", "log-analytics", "workspace", "show"), "Microsoft.OperationalInsights"),
])
def test_only_a_provider_with_no_resource_found_is_checked(monkeypatch, missing, provider):
    answers = {key: value for key, value in PRESENT.items() if key != missing} | MISSING
    calls = deploy(monkeypatch, answers, job_after=JOB)
    assert [call[3] for call in ran(calls, "provider", "show")] == [provider]


def test_the_app_provider_is_checked_when_neither_the_environment_nor_the_job_exists(
        monkeypatch):
    answers = {key: value for key, value in PRESENT.items()
               if key not in (("containerapp", "env", "show"), ("containerapp", "job", "show"))}
    calls = deploy(monkeypatch, answers | MISSING, job_after=JOB)
    assert [call[3] for call in ran(calls, "provider", "show")] == ["Microsoft.App"]


def test_a_group_in_another_region_goes_to_group_create_so_azure_reports_it(monkeypatch):
    calls = deploy(monkeypatch, PRESENT | {("group", "show"): MANAGED | {"location": "westus"}},
                   job_after=JOB)
    assert [call[3] for call in ran(calls, "group", "create")] == ["pdt-shared", "pdt"]


def test_a_workspace_missing_beside_an_existing_environment_is_created_with_no_key_read(
        monkeypatch):
    answers = {key: value for key, value in PRESENT.items()
               if key != ("monitor", "log-analytics", "workspace", "show")}
    calls = deploy(monkeypatch, answers, job_after=JOB)
    assert ran(calls, "monitor", "log-analytics", "workspace", "create")
    assert ran(calls, "monitor", "log-analytics", "workspace", "get-shared-keys") == []
    assert ran(calls, "containerapp", "env", "create") == []


def test_arm_authentication_is_enabled_only_when_the_registry_has_it_off(monkeypatch):
    off = MANAGED | {"properties": {"policies": {"azureADAuthenticationAsArmPolicy": {
        "status": "disabled"}}}}
    calls = deploy(monkeypatch, PRESENT | {("acr", "show"): off}, job_after=JOB)
    assert ran(calls, "acr", "config", "authentication-as-arm", "update")
    assert not azure.acr_arm_auth_enabled(None)
    assert not azure.acr_arm_auth_enabled(MANAGED)


def test_a_paused_app_suspends_a_ready_job_from_the_state_deploy_read(monkeypatch):
    monkeypatch.setitem(APP, "pause", True)
    calls = deploy(monkeypatch, PRESENT, job_after=JOB)
    assert [call[4].split("?")[0].rsplit("/", 1)[-1]
            for call in ran(calls, "rest", "--method", "post")] == ["suspend"]
    assert ran(calls, "rest", "--method", "get") == []


def test_role_checks_ask_for_one_assignment_by_object_id_and_role_id(monkeypatch):
    calls = []
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: calls.append(args) or ASSIGNED)
    monkeypatch.setattr(deploy_azure, "run_quiet", lambda *args, **kwargs: calls.append(args))
    deploy_azure.assign_role("/scope", "principal", "AcrPull")
    assert calls == [("role", "assignment", "list", "--assignee-object-id", "principal",
                      "--role", "7f951dda-4ed3-4680-a7ca-43fe172d538d", "--scope", "/scope",
                      "--fill-role-definition-name", "false", "--fill-principal-name", "false")]


def test_an_assignment_with_another_condition_is_updated_and_never_deleted(monkeypatch):
    calls = []
    held = [{"id": "/assignment", "name": "guid", "scope": "/scope", "principalId": "principal",
             "condition": "old", "conditionVersion": "2.0"}]
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: calls.append(args) or held)
    monkeypatch.setattr(deploy_azure, "run_quiet", lambda *args, **kwargs: calls.append(args))
    deploy_azure.assign_role("/scope", "principal", deploy_azure.STORE_ROLE, condition="new")
    assert len(calls) == 2
    assert calls[1][:4] == ("role", "assignment", "update", "--role-assignment")
    assert json.loads(calls[1][4]) == {
        "id": "/assignment", "name": "guid", "scope": "/scope", "principalId": "principal",
        "condition": "new", "conditionVersion": "2.0"}
    calls.clear()
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: calls.append(args) or ASSIGNED)
    deploy_azure.assign_role("/scope", "principal", deploy_azure.STORE_ROLE, condition="new")
    assert calls[1][:3] == ("role", "assignment", "update")
    assert json.loads(calls[1][4]) == {"id": "/assignment", "condition": "new",
                                       "conditionVersion": "2.0"}


def test_an_assignment_that_loses_its_condition_is_replaced_by_its_id(monkeypatch):
    calls = []
    held = [{"id": "/assignment", "condition": "old"}]
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: calls.append(args) or held)
    monkeypatch.setattr(deploy_azure, "run_quiet", lambda *args, **kwargs: calls.append(args))
    deploy_azure.assign_role("/scope", "principal", deploy_azure.STORE_ROLE)
    assert calls[1] == ("role", "assignment", "delete", "--ids", "/assignment")
    assert calls[2][:9] == ("role", "assignment", "create", "--assignee-object-id", "principal",
                            "--assignee-principal-type", "ServicePrincipal", "--role",
                            "ba92f5b4-2d11-453d-a403-e96b0029c9fe")


def test_a_missing_assignment_is_created_and_a_missing_one_is_not_revoked(monkeypatch):
    calls = []
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: calls.append(args) or [])
    monkeypatch.setattr(deploy_azure, "run_quiet", lambda *args, **kwargs: calls.append(args))
    deploy_azure.revoke_role("/scope", "principal", deploy_azure.SECRET_ROLE)
    assert len(calls) == 1
    deploy_azure.assign_role("/scope", "principal", deploy_azure.SECRET_ROLE)
    assert calls[-1][:3] == ("role", "assignment", "create")


def test_a_held_assignment_is_revoked_by_its_id(monkeypatch):
    calls = []
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: ASSIGNED)
    monkeypatch.setattr(deploy_azure, "run_quiet", lambda *args, **kwargs: calls.append(args))
    deploy_azure.revoke_role("/scope", "principal", deploy_azure.SECRET_ROLE)
    assert calls == [("role", "assignment", "delete", "--ids", "/assignment")]


def test_roles_read_together_are_filtered_as_az_filters_them_and_used_once(monkeypatch):
    role = deploy_azure.ROLE_IDS["AcrPull"]
    found = [{"id": f"/a{index}", "name": f"a{index}", "properties": {
        "scope": scope, "principalId": principal, "condition": None,
        "roleDefinitionId": f"/subscriptions/s/providers/Microsoft.Authorization/roleDefinitions/{role_id}"}}
        for index, (scope, principal, role_id) in enumerate([
            ("/SCOPE", "runner", role), ("/scope/child", "runner", role), ("/scope", "other", role),
            ("/scope", "runner", deploy_azure.ROLE_IDS["Key Vault Secrets User"])])]
    urls = []
    monkeypatch.setattr(deploy_azure, "arm_list", lambda token, url, command: urls.append(url) or found)
    monkeypatch.setattr(deploy_azure, "READ_ROLES", {})
    deploy_azure.read_roles("t", [("/scope", "runner", "AcrPull")])
    assert urls == [f"{deploy_azure.MANAGEMENT_API}/scope/providers/Microsoft.Authorization/"
                    "roleAssignments?$filter=atScope()&api-version=2022-04-01"]
    monkeypatch.setattr(deploy_azure, "az_json", lambda *args: [{"id": "/from-az"}])
    assert deploy_azure.role_assignments("/scope", "runner", "AcrPull") == [
        {"id": "/a0", "name": "a0", **found[0]["properties"]}]
    assert deploy_azure.role_assignments("/scope", "runner", "AcrPull") == [{"id": "/from-az"}]


def test_a_redeploy_reads_each_role_it_checks_at_once_and_a_first_deploy_reads_none(monkeypatch):
    wanted = []
    monkeypatch.setattr(azure, "read_roles", lambda token, keys: wanted.append(keys))
    store = deploy_azure.store_settings(settings())
    identity = {"properties": {"principalId": "runner"}}
    azure.read_held_roles(settings(), "pdt-report-env", {"TOKEN": "a"}, store, True, True,
                          identity, JOB)
    azure.read_held_roles(settings(), "pdt-report-env", {"TOKEN": "a"}, store, False, False,
                          None, None)
    assert [(principal, role) for _scope, principal, role in wanted[0]] == [
        ("deployer", "Key Vault Secrets Officer"), ("runner", "AcrPull"),
        ("runner", "Key Vault Secrets User"), ("deployer", deploy_azure.STORE_ROLE),
        ("job-principal", "Key Vault Secrets Officer"), ("job-principal", deploy_azure.STORE_ROLE)]
    assert wanted[1] == []


def writes(calls):
    return [call for call in calls if call[:3] != ("rest", "--method", "get") and any(
        word in call for word in ("create", "update", "delete", "set", "patch"))]


@pytest.mark.parametrize("plan_only", [True, False])
def test_an_account_that_may_not_grant_roles_stops_before_any_change(monkeypatch, capsys,
                                                                       plan_only):
    calls = []
    with pytest.raises(SystemExit):
        deploy(monkeypatch, MISSING, job_after=JOB, plan_only=plan_only,
               permissions=CONTRIBUTOR, calls=calls)
    assert writes(calls) == []
    out = " ".join(capsys.readouterr().out.split())
    assert "someone@example.com may not grant roles" in out
    assert "/resourceGroups/pdt/providers/Microsoft.KeyVault/vaults/pdt-vault" in out
    assert "Owner, Role Based Access Control Administrator, or User Access Administrator" in out


def test_an_account_that_may_grant_roles_deploys(monkeypatch):
    calls = deploy(monkeypatch, MISSING, job_after=JOB, permissions=OWNER)
    assert ran(calls, "rest", "--method", "get")
    assert ran(calls, "role", "assignment", "create")


def test_a_deploy_that_creates_no_role_assignment_reads_no_permission(monkeypatch):
    vault = deploy_azure.resource_id(settings(), "Microsoft.KeyVault", "vaults", "pdt-vault")
    registry = deploy_azure.resource_id(settings(), "Microsoft.ContainerRegistry", "registries",
                                        "pdtregistry")
    monkeypatch.setattr(deploy_azure, "READ_ROLES", {
        (vault, "deployer", deploy_azure.SECRET_ROLE): ASSIGNED,
        (registry, "runner", "AcrPull"): ASSIGNED,
        (vault, "runner", "Key Vault Secrets User"): ASSIGNED})
    calls = deploy(monkeypatch, PRESENT, job_after=JOB, permissions=CONTRIBUTOR)
    assert ran(calls, "rest", "--method", "get") == []
    assert ran(calls, "role", "assignment", "create") == []
