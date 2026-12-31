import io
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from test_autoidm import backend, folder, pem, registered  # noqa: F401
from test_aws_shared_deletes import fake_clients
from test_azure_shared_locks import APP, LAST_APP, fake_destroy
from test_google_cloud_build import destroy_app, destroy_fake

from conftest import add_app
from pdt import config, deploy, deploy_common, managed_services
from pdt.utils import autoidm

CUSTOMER = "cus_7a1c09e4b2"
REGISTRATION = {autoidm.ID_ENV: "ins_0000000007", autoidm.KEY_ENV: "-----PEM-----",
                autoidm.URL_ENV: "https://api.example", autoidm.CUSTOMER_ENV: CUSTOMER}
AWS = {"provider": "aws", "account": "123456789012", "region": "us-east-2"}


@pytest.fixture
def warned(monkeypatch):
    monkeypatch.setenv(managed_services.WARNED_ENV, "")


def app(tmp_path):
    return {"name": "demo", "dir": tmp_path, "platform": {"provider": "aws"}}


def managed(project):
    (project / "pdt.yml").write_text(f"platform:\n  provider: aws\nmanaged_services:\n"
                                     f"  customer: {CUSTOMER}\n")


def test_diff_and_save_leave_the_registration_out_and_save_keeps_it(project, monkeypatch,
                                                                    capsys):
    monkeypatch.setattr(deploy_common, "gather_secrets", lambda app: {"A": "new"})
    current = json.dumps({"A": "old", **REGISTRATION})
    written = []
    assert deploy_common.run_secrets("diff", app(project), current, written.append, True) == 0
    out = capsys.readouterr().out
    assert "updated" in out and "PDT_INSTALLATION" not in out and "PDT_API_URL" not in out
    assert deploy_common.run_secrets("save", app(project), current, written.append, True) == 0
    assert written == [{"A": "new", **REGISTRATION}]


def test_save_says_unchanged_when_only_the_registration_differs(project, monkeypatch, capsys):
    monkeypatch.setattr(deploy_common, "gather_secrets", lambda app: {"A": "1"})
    written = []
    deploy_common.run_secrets("save", app(project), json.dumps({"A": "1", **REGISTRATION}),
                              written.append, True)
    assert written == []
    assert "already match" in capsys.readouterr().out


def test_get_never_copies_the_registration_into_an_env_file(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy_common, "can_prompt", lambda interactive: False)
    deploy_common.run_secrets("get", app(tmp_path), json.dumps({"A": "1", **REGISTRATION}),
                              None, True)
    assert (tmp_path / ".env.aws").read_text() == "A=1\n"


def test_set_keeps_the_registration_and_refuses_its_names(project, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("v\n"))
    written = []
    current = json.dumps({"A": "1", **REGISTRATION})
    assert deploy_common.run_secrets("set", app(project), current, written.append, True,
                                     "B") == 0
    assert written == [{"A": "1", "B": "v", **REGISTRATION}]
    with pytest.raises(SystemExit):
        deploy_common.run_secrets("set", app(project), current, written.append, True,
                                  autoidm.ID_ENV)
    assert "pdt keeps PDT_INSTALLATION_ID in the secret itself" in capsys.readouterr().out
    assert len(written) == 1


@pytest.mark.parametrize("ci", ["true", ""])
def test_a_deploy_keeps_the_registration_the_secret_holds(project, folder, warned, monkeypatch,
                                                          capsys, ci):
    managed(project)
    monkeypatch.setenv("CI", ci)
    current = json.dumps({"A": "1", **REGISTRATION})
    assert deploy_common.registration_secrets(current) == REGISTRATION
    assert deploy_common.make_registration("report", {"A": "1", **REGISTRATION}, AWS) == {
        "A": "1", **REGISTRATION}
    out = " ".join(capsys.readouterr().out.split())
    assert ("This computer is not registered to AutoIDM" in out) == (ci == "")
    assert ("its runs still send to AutoIDM" in out) == (ci == "")
    assert "its runs send nothing" not in out


def test_a_deploy_replaces_a_registration_of_another_customer(project, backend, warned, capsys):
    url, seen, answers = backend
    managed(project)
    registered(url)
    other = {**REGISTRATION, autoidm.CUSTOMER_ENV: "cus_0000000002"}
    values = {"A": "1", **deploy_common.registration_secrets(json.dumps({"A": "1", **other}))}
    assert values == {"A": "1", **dict.fromkeys(autoidm.SECRET_NAMES, "")}
    assert "ins_0000000007 of another customer" in " ".join(capsys.readouterr().out.split())
    answers.append((200, {"installation_id": "ins_0000000008"}))
    made = deploy_common.make_registration("report", values, AWS)
    assert (made[autoidm.ID_ENV], made[autoidm.CUSTOMER_ENV]) == ("ins_0000000008", CUSTOMER)
    assert seen[0]["path"] == "/v1/installations"


def test_in_ci_a_registration_of_another_customer_is_dropped(project, folder, warned,
                                                              monkeypatch, capsys):
    managed(project)
    monkeypatch.setenv("CI", "true")
    other = {**REGISTRATION, autoidm.CUSTOMER_ENV: "cus_0000000002"}
    assert deploy_common.registration_secrets(json.dumps({"A": "1", **other})) == {}
    assert deploy_common.make_registration("report", {"A": "1"}, AWS) == {"A": "1"}
    out = " ".join(capsys.readouterr().out.split())
    assert "replaces it" not in out and "its runs send nothing to AutoIDM" in out


def test_an_installation_answer_without_an_id_is_a_warning(project, backend, warned, capsys):
    url, _seen, answers = backend
    managed(project)
    registered(url)
    answers.append((200, {"customer_id": CUSTOMER}))
    assert deploy_common.make_registration(
        "report", {"A": "1", **dict.fromkeys(autoidm.SECRET_NAMES, "")}, AWS) == {"A": "1"}
    assert "/v1/installations without installation_id" in " ".join(
        capsys.readouterr().out.split())


def test_a_deploy_without_managed_services_or_in_ci_adds_nothing(project, backend, warned,
                                                                  monkeypatch, capsys):
    url, seen, _answers = backend
    registered(url)
    assert deploy_common.registration_secrets(None) == {}
    assert deploy_common.make_registration("report", {"A": "1"}, AWS) == {"A": "1"}
    assert capsys.readouterr().out == ""
    managed(project)
    monkeypatch.setenv("CI", "true")
    assert deploy_common.registration_secrets(None) == {}
    assert deploy_common.make_registration("report", {"A": "1"}, AWS) == {"A": "1"}
    assert f"registered to AutoIDM for {CUSTOMER}" in " ".join(capsys.readouterr().out.split())
    assert seen == []


def test_an_unregistered_deploying_computer_warns_once_and_adds_nothing(project, folder, warned,
                                                                        capsys):
    managed(project)
    assert deploy_common.registration_secrets(None) == {}
    assert deploy_common.make_registration("report", {"A": "1"}, AWS) == {"A": "1"}
    out = " ".join(capsys.readouterr().out.split())
    assert out.count("This computer is not registered to AutoIDM") == 1
    assert out.count("its runs send nothing to AutoIDM") == 1


def test_a_deploy_makes_a_cloud_registration_signed_by_this_computer(project, backend, warned,
                                                                     capsys):
    url, seen, answers = backend
    managed(project)
    registered(url)
    values = {"A": "1", **deploy_common.registration_secrets(None)}
    assert values == {"A": "1", **dict.fromkeys(autoidm.SECRET_NAMES, "")}
    assert seen == []
    answers.append((200, {"installation_id": "ins_0000000008", "customer_id": CUSTOMER}))
    made = deploy_common.make_registration("report", values, AWS)
    body = seen[0]["body"]
    assert seen[0]["path"] == "/v1/installations"
    assert body["version"] == 1 and body["hostname"] is None
    assert (body["project"], body["app"]) == (project.name, "report")
    assert body["place"] == "aws:123456789012:us-east-2"
    assert (made["A"], made[autoidm.ID_ENV], made[autoidm.URL_ENV],
            made[autoidm.CUSTOMER_ENV]) == ("1", "ins_0000000008", url, CUSTOMER)
    key = load_pem_private_key(made[autoidm.KEY_ENV].encode(), password=None)
    assert autoidm.public_key(key) == body["public_key"]
    assert "made AutoIDM cloud registration ins_0000000008" in capsys.readouterr().out
    assert sorted(path.suffix for path in autoidm.folder().iterdir()) == [".json", ".key"]


def test_a_runner_deploy_adds_a_registration_made_with_the_run_token(project, backend, warned,
                                                                       monkeypatch):
    url, seen, answers = backend
    managed(project)
    monkeypatch.setenv(autoidm.RUNNER_ENV, json.dumps(
        {"api_url": url, "command_id": "cmd_1", "run_token": "run-token"}))
    answers.append((200, {"installation_id": "ins_0000000009", "customer_id": CUSTOMER}))
    written = []

    assert deploy_common.run_secrets(deploy_common.REGISTER_ACTION, app(project),
                                     json.dumps({"A": "1"}), written.append, True) == 0

    assert seen[0]["path"] == "/v1/runner/installations"
    assert seen[0]["authorization"] == "Bearer run-token"
    assert seen[0]["body"]["command_id"] == "cmd_1"
    assert written[0]["A"] == "1"
    assert (written[0][autoidm.ID_ENV], written[0][autoidm.URL_ENV]) == ("ins_0000000009", url)
    deploy_common.run_secrets(deploy_common.REGISTER_ACTION, app(project),
                              json.dumps(written[0]), written.append, True)
    assert len(seen) == 1 and len(written) == 1


def test_a_refused_cloud_registration_is_a_warning_and_the_deploy_goes_on(project, backend,
                                                                          warned, capsys):
    url, _seen, answers = backend
    managed(project)
    registered(url)
    answers.append((401, {"error": "unauthorized"}))
    assert deploy_common.make_registration(
        "report", {"A": "1", **dict.fromkeys(autoidm.SECRET_NAMES, "")}, AWS) == {"A": "1"}
    out = " ".join(capsys.readouterr().out.split())
    assert "AutoIDM did not make a cloud registration for aws:123456789012:us-east-2" in out
    assert f"AutoIDM refused the registration in {autoidm.files(CUSTOMER)[0]}" in out


@pytest.mark.parametrize(("platform", "place"), [
    (AWS, "aws:123456789012:us-east-2"),
    ({"provider": "azure", "subscription": "0f1e2d3c-aaaa-bbbb-cccc-123456789abc",
      "region": "eastus", "resource_group": "pdt"},
     "azure:0f1e2d3c-aaaa-bbbb-cccc-123456789abc:eastus"),
    ({"provider": "google-cloud", "project": "example-jobs", "region": "us-central1"},
     "google-cloud:example-jobs:us-central1"),
    ({"provider": "windows"}, None),
])
def test_the_place_names_the_provider_the_account_and_the_region(platform, place):
    assert managed_services.place(platform) == place


def test_a_forced_deploy_replaces_the_registration_only_on_a_registered_computer(
        project, folder, warned, monkeypatch):
    managed(project)
    monkeypatch.setenv(deploy_common.FORCE_ENV, "1")
    current = json.dumps(REGISTRATION)
    assert deploy_common.registration_secrets(current) == REGISTRATION
    registered("https://api.example")
    assert deploy_common.registration_secrets(current) == dict.fromkeys(autoidm.SECRET_NAMES, "")


def test_a_deploy_replaces_a_registration_at_another_address(project, folder, warned, capsys):
    managed(project)
    registered("https://pdt.example")
    current = json.dumps(REGISTRATION)
    assert deploy_common.registration_secrets(current) == dict.fromkeys(autoidm.SECRET_NAMES, "")
    assert "ins_0000000007 of another AutoIDM address" in " ".join(
        capsys.readouterr().out.split())
    autoidm.files(CUSTOMER)[0].unlink()
    registered("https://api.example")
    assert deploy_common.registration_secrets(current) == REGISTRATION


@pytest.mark.parametrize(("registered_now", "in_ci", "had_registration", "skipped"), [
    (True, False, True, True),
    (True, False, False, False),
    (False, False, False, True),
    (False, True, True, True),
])
def test_an_unchanged_job_is_skipped_unless_this_computer_can_add_a_registration(
        project, folder, warned, monkeypatch, registered_now, in_ci, had_registration, skipped):
    managed(project)
    add_app(project, "report")
    values = {"TOKEN": "a"}
    held = {**values, **REGISTRATION} if had_registration else values
    deployed = deploy_common.target_labels(config.merged_app("report"), "linux/amd64", held, {})
    if registered_now:
        registered("https://api.example")
    if in_ci:
        monkeypatch.setenv("CI", "true")
    target = deploy_common.job_target(config.merged_app("report"), "linux/amd64", values, {},
                                      deployed)
    assert (target == deployed) == skipped


def deployed_secret(url):
    key = Ed25519PrivateKey.generate()
    return json.dumps({"A": "1", **REGISTRATION, autoidm.URL_ENV: url,
                       autoidm.KEY_ENV: pem(key).decode()})


def destroy_on_aws(project, monkeypatch, secret, happened):
    from pdt import deploy_aws_batch
    clients = fake_clients()
    clients["batch"].definitions = [{"jobDefinitionName": "pdt-report", "revision": 1,
                                     "jobDefinitionArn": "arn:1", "tags": {"managed-by": "pdt"}}]

    class Secrets:
        def describe_secret(self, SecretId):
            return {"Tags": [{"Key": "managed-by", "Value": "pdt"}]}

        def get_secret_value(self, SecretId):
            return {"SecretString": secret()}

        def delete_secret(self, **kwargs):
            happened.append("secret deleted")

    clients["secretsmanager"] = Secrets()
    monkeypatch.setattr(deploy_aws_batch, "deregister_job_definitions",
                        lambda *args: happened.append("job deleted"))
    monkeypatch.setattr(deploy_aws_batch, "ensure_session", lambda app: None)
    monkeypatch.setattr(deploy_aws_batch, "aws_settings",
                        lambda app, session: ("123456789012", "us-east-1"))
    monkeypatch.setattr(deploy_aws_batch, "preflight",
                        lambda *args: ("123456789012", lambda: None))
    monkeypatch.setattr(deploy_aws_batch, "batch_clients", lambda session: clients)
    return deploy_aws_batch.destroy({"name": "report", "storage": False}, True)


def destroy_on_google_cloud(project, monkeypatch, secret, happened):
    from pdt import deploy_google_cloud
    fake = destroy_fake()
    fake.found[("run", "jobs", "describe")] = {"metadata": {"labels": {"managed-by": "pdt"}}}
    fake.found[("secrets", "describe")] = {"labels": {"managed-by": "pdt"}}
    app = destroy_app(project, monkeypatch, fake)
    managed(project)
    monkeypatch.setattr(deploy_google_cloud, "secret_value",
                        lambda project, sid, required=True: secret())
    run_quiet = deploy_google_cloud.run_quiet

    def write(*args, **kwargs):
        if args[:3] == ("run", "jobs", "delete"):
            happened.append("job deleted")
        if args[:2] == ("secrets", "delete"):
            happened.append("secret deleted")
        return run_quiet(*args, **kwargs)

    monkeypatch.setattr(deploy_google_cloud, "run_quiet", write)
    return deploy_google_cloud.destroy(app, True)


def destroy_on_azure(project, monkeypatch, secret, happened, locked_by=None):
    from pdt import deploy_azure_container_apps
    settings = managed_services.settings
    fake_destroy(monkeypatch, LAST_APP, locked_by or {})
    monkeypatch.setattr(managed_services, "settings", settings)
    monkeypatch.setattr(deploy_azure_container_apps, "secret_owned", lambda *args: True)
    monkeypatch.setattr(deploy_azure_container_apps, "secret_reads",
                        lambda *args: ({}, {"value": secret()}, []))
    monkeypatch.setattr(deploy_azure_container_apps, "purge_secret",
                        lambda *args: happened.append("secret deleted"))
    group = deploy_azure_container_apps.destroy_group

    def destroy_group(*args):
        gone = group(*args)
        if gone:
            happened.extend(["job deleted", "secret deleted"])
        return gone

    def run_quiet(*args, **kwargs):
        if args[:3] == ("containerapp", "job", "delete"):
            happened.append("job deleted")
        return ""

    monkeypatch.setattr(deploy_azure_container_apps, "destroy_group", destroy_group)
    monkeypatch.setattr(deploy_azure_container_apps, "run_quiet", run_quiet)
    return deploy_azure_container_apps.destroy(APP, True)


def destroy_in_a_locked_azure_group(project, monkeypatch, secret, happened):
    return destroy_on_azure(project, monkeypatch, secret, happened,
                            {("group", "delete"): "pdt-other"})


DESTROYS = [destroy_on_aws, destroy_on_google_cloud, destroy_on_azure,
            destroy_in_a_locked_azure_group]


@pytest.mark.parametrize("destroy", DESTROYS)
def test_a_destroy_cancels_the_registration_after_the_job_and_its_secret_are_gone(
        project, backend, warned, monkeypatch, destroy):
    url, seen, _answers = backend
    managed(project)
    happened = []
    post = autoidm.post

    def recorded(found, path, body):
        assert found.installation_id == "ins_0000000007"
        happened.append(path)
        return post(found, path, body)

    monkeypatch.setattr(autoidm, "post", recorded)
    assert destroy(project, monkeypatch, lambda: deployed_secret(url), happened) == 0
    assert happened == ["job deleted", "secret deleted", "/v1/events", "/v1/unregister"]
    event = seen[0]["body"]["event"]
    assert (event["name"], event["params"]["app"]) == ("app:destroy-completed", "report")
    assert seen[1]["body"] == {"version": 1}


@pytest.mark.parametrize("destroy", DESTROYS)
def test_a_destroy_goes_on_when_pdt_cannot_read_the_registration(
        project, backend, warned, monkeypatch, capsys, destroy):
    _url, seen, _answers = backend
    managed(project)
    happened = []

    def denied():
        raise RuntimeError("access denied")

    assert destroy(project, monkeypatch, denied, happened) == 0
    assert happened == ["job deleted", "secret deleted"]
    assert seen == []
    assert "could not read the app's secret" in " ".join(capsys.readouterr().out.split())


def test_a_failed_cancel_is_a_warning(project, backend, warned, capsys):
    url, seen, answers = backend
    managed(project)
    registered(url)
    kept = deploy_common.split_registration(deployed_secret(url))[0]
    answers.append((503, {"error": "unavailable", "message": "try later"}))
    deploy_common.cancel_registration("report", "aws", kept)
    # A registered computer reports the destroy itself.
    assert [request["path"] for request in seen] == ["/v1/unregister"]
    out = " ".join(capsys.readouterr().out.split())
    assert ("pdt did not cancel the AutoIDM cloud registration ins_0000000007: AutoIDM answered "
            "HTTP 503: try later") in out


def test_a_destroy_event_that_fails_does_not_stop_the_cancel(project, backend, warned, capsys):
    url, seen, answers = backend
    managed(project)
    kept = deploy_common.split_registration(deployed_secret(url))[0]
    answers.append((503, {"error": "unavailable", "message": "try later"}))
    deploy_common.cancel_registration("report", "aws", kept)
    assert [request["path"] for request in seen] == ["/v1/events", "/v1/unregister"]
    out = " ".join(capsys.readouterr().out.split())
    assert ("AutoIDM did not get the app:destroy-completed event: AutoIDM answered HTTP 503: "
            "try later") in out
    assert "cancelled AutoIDM cloud registration ins_0000000007" in out


@pytest.mark.parametrize("name", [autoidm.ID_ENV, autoidm.URL_ENV, autoidm.KEY_ENV])
def test_a_number_in_the_registration_does_not_stop_a_destroy(project, backend, warned, capsys,
                                                              name):
    url, _seen, answers = backend
    managed(project)
    registered(url)
    kept = deploy_common.split_registration(deployed_secret(url))[0]
    answers.append((401, {"error": "unauthorized"}))
    deploy_common.cancel_registration("report", "aws", {**kept, name: 7})
    assert "pdt did not cancel the AutoIDM cloud registration" in " ".join(
        capsys.readouterr().out.split())


@pytest.mark.parametrize("code", [0, 1])
def test_a_registered_computer_reports_a_destroy_that_succeeded(project, backend, warned,
                                                                monkeypatch, code):
    url, seen, _answers = backend
    add_app(project, "report")
    managed(project)
    registered(url)
    monkeypatch.setattr(deploy, "dispatch", lambda *args, **kwargs: code)
    monkeypatch.setattr(config, "deployed_platform", lambda name: AWS)
    assert deploy.provider_step("destroy", "aws", "report", True) == code
    events = [request["body"]["event"] for request in seen]
    assert [(event["name"], event["params"]["place"]) for event in events] == (
        [("app:destroy-completed", "aws:123456789012:us-east-2")] if code == 0 else [])
