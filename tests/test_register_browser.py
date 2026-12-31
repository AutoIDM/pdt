import json

import pytest
from service_fixtures import CUSTOMER, INSTALLATION, KEYS, FakePortal

from pdt import config, grants, register_cli
from pdt.utils import autoidm

CODES = {"user_code": "KQ7M-2RTX", "device_code": "a" * 32, "interval": 1, "expires_in": 900}


@pytest.fixture
def portal(tmp_path, monkeypatch):
    for name in (*autoidm.SECRET_NAMES, "PDT_ENV_JSON", "PDT_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(autoidm.DIR_ENV, str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(register_cli.time, "sleep", lambda _seconds: None)
    found = FakePortal()
    found.opened = []
    monkeypatch.setattr(register_cli.webbrowser, "open", found.opened.append)
    found.routes["/v1/device/start"] = lambda _body: (200, {**CODES, "url": f"{found.url}/connect?code=KQ7M-2RTX"})
    yield found
    found.close()


APPROVED = {"state": "approved", "installation_id": INSTALLATION, "customer_id": CUSTOMER,
            "email": "admin@example.com", "command_keys": KEYS, "command_keys_version": 1,
            "commands_approved": True, "grants": []}


def poll_answers(portal, *answers):
    remaining = list(answers)
    portal.routes["/v1/device/poll"] = lambda _body: remaining.pop(0) if len(remaining) > 1 else remaining[0]


def test_the_browser_flow_prints_the_code_waits_and_saves_the_keys(portal, capsys, monkeypatch):
    poll_answers(portal, (200, {"state": "waiting"}), (200, APPROVED))
    keys_at_start = []
    route = portal.routes["/v1/device/start"]

    def start(body):
        keys_at_start.extend(path.name for path in autoidm.folder().glob("*.key"))
        return route(body)

    portal.routes["/v1/device/start"] = start
    assert register_cli.register(None, portal.url + "/") == 0
    out = capsys.readouterr().out
    assert f"{portal.url}/connect?code=KQ7M-2RTX" in out
    assert "Check that the page shows this code: KQ7M-2RTX" in out and "admin@example.com" in out
    assert "type the registration code that AutoIDM gave you" in " ".join(out.split())
    assert portal.opened == [f"{portal.url}/connect?code=KQ7M-2RTX"]
    assert keys_at_start == [register_cli.DEVICE_KEY]
    start_body = portal.bodies("/v1/device/start")[0]
    assert set(start_body) == {"public_key", "hostname", "pdt_version", "platform", "places",
                               "projects"}
    info, key = autoidm.files(CUSTOMER)
    assert json.loads(info.read_text()) == {
        "installation_id": INSTALLATION, "customer_id": CUSTOMER, "api_url": portal.url,
        "command_keys": KEYS, "command_keys_version": 1}
    assert sorted(path.name for path in autoidm.folder().glob("*.key")) == [key.name]
    assert autoidm.public_key(autoidm.load_key(key.read_bytes())) == start_body["public_key"]
    assert portal.seen[-1][2].startswith("Bearer ")
    assert portal.bodies("/v1/device/confirm") == [{"version": 1, "user_code": "KQ7M-2RTX"}]


@pytest.mark.parametrize("answer", [(200, {"state": "denied"}), (404, {"error": "unknown_code"})])
def test_a_denied_or_expired_approval_deletes_the_pending_key(portal, answer):
    poll_answers(portal, answer)
    assert register_cli.register(None, portal.url) == 1
    assert not (autoidm.folder() / register_cli.DEVICE_KEY).exists()


@pytest.mark.skipif(__import__("os").name == "nt", reason="the mode is POSIX")
def test_the_folder_is_only_for_its_owner_on_posix(tmp_path):
    folder = tmp_path / "pdt" / "registrations"
    register_cli.make_folder(folder)
    assert folder.stat().st_mode & 0o777 == 0o700


def test_each_run_sends_a_new_public_key(portal):
    poll_answers(portal, (200, {"state": "denied"}))
    assert register_cli.register(None, portal.url) == 1
    poll_answers(portal, (200, APPROVED))
    assert register_cli.register(None, portal.url) == 0
    bodies = portal.bodies("/v1/device/start")
    assert bodies[0]["public_key"] != bodies[1]["public_key"]


@pytest.mark.parametrize("status", [404, 405])
def test_an_address_that_is_not_a_backend_names_the_address_and_the_flag(portal, capsys, status):
    portal.routes["/v1/device/start"] = lambda _body: (status, {})
    assert register_cli.register(None, portal.url) == 1
    out = " ".join(capsys.readouterr().out.split())
    assert f"The address {portal.url} answered HTTP {status}, so it is not an AutoIDM backend" in out
    assert "pdt register --api-url ADDRESS" in out and "PDT_API_URL=ADDRESS" in out


def test_a_backend_error_is_shown_as_the_backend_said_it(portal, capsys):
    portal.routes["/v1/device/start"] = lambda _body: (400, {"error": "bad_request",
                                                             "message": "hostname is missing"})
    assert register_cli.register(None, portal.url) == 1
    out = capsys.readouterr().out
    assert "hostname is missing" in out and "--api-url" not in out


def test_a_second_registration_for_the_same_customer_revokes_the_new_installation(portal, capsys):
    poll_answers(portal, (200, APPROVED))
    assert register_cli.register(None, portal.url) == 0
    info, key = autoidm.files(CUSTOMER)
    before = key.read_bytes()
    poll_answers(portal, (200, {**APPROVED, "installation_id": "ins_0000000009"}))
    assert register_cli.register(None, portal.url) == 1
    out = " ".join(capsys.readouterr().out.split())
    assert f"already registered to AutoIDM for {CUSTOMER} as {INSTALLATION}" in out
    assert "pdt revoked the new installation ins_0000000009" in out
    assert str(info) in out and str(key) in out and "pdt register" in out
    assert len(portal.bodies("/v1/unregister")) == 1
    assert key.read_bytes() == before
    assert not list(autoidm.folder().glob("pending-*.key"))


def test_confirm_comes_only_after_poll_says_approved(portal):
    answers = [(200, {"state": "waiting"}), (200, {"state": "waiting"}), (200, APPROVED)]
    order = []

    def poll(_body):
        order.append("poll")
        return answers.pop(0)

    def confirm(_body):
        order.append("confirm")
        return 200, {}

    portal.routes["/v1/device/poll"] = poll
    portal.routes["/v1/device/confirm"] = confirm
    assert register_cli.register(None, portal.url) == 0
    assert order == ["poll", "poll", "poll", "confirm"]


def test_a_denied_request_registers_nothing(portal, capsys):
    poll_answers(portal, (200, {"state": "denied"}))
    assert register_cli.register(None, portal.url) == 1
    assert "denied" in capsys.readouterr().out
    assert not autoidm.files(CUSTOMER)[0].exists()


def test_an_expired_code_says_to_run_again(portal, capsys):
    poll_answers(portal, (404, {"error": "unknown_code"}))
    assert register_cli.register(None, portal.url) == 1
    assert "expired" in capsys.readouterr().out


def test_a_poll_that_gets_a_server_error_tries_again(portal):
    poll_answers(portal, (503, {"error": "busy"}), (200, APPROVED))
    assert register_cli.register(None, portal.url) == 0


def test_a_bad_customer_id_saves_nothing(portal, capsys):
    poll_answers(portal, (200, {**APPROVED, "customer_id": "../evil"}))
    assert register_cli.register(None, portal.url) == 1
    assert not list(autoidm.folder().glob("cus_*"))


def test_an_answer_with_a_page_that_is_not_https_opens_nothing(portal, capsys):
    portal.routes["/v1/device/start"] = lambda _body: (200, {**CODES, "url": "http://portal.example/connect"})
    assert register_cli.register(None, portal.url) == 1
    assert portal.opened == []
    assert "not an https address" in capsys.readouterr().out


PLACE = "aws:123456789012:us-east-2"
CONNECT = "https://portal.example.com/#/connect/aws"


def grant_answers(portal, *statuses):
    remaining = list(statuses)
    portal.statuses = []

    def status(body):
        portal.statuses.append(body["place"])
        found = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return 200, {"status": found, "checked_at": None, "message": None, "connect_url": CONNECT}

    portal.routes["/v1/grants/status"] = status


def test_each_place_chosen_in_the_browser_opens_its_connect_page_and_waits(portal, monkeypatch,
                                                                            capsys):
    poll_answers(portal, (200, {**APPROVED, "grants": [PLACE]}))
    grant_answers(portal, "pending", "pending", "active")
    monkeypatch.setattr(register_cli, "can_prompt", lambda _interactive: True)
    assert register_cli.register(None, portal.url) == 0
    assert CONNECT in portal.opened
    assert portal.statuses == [PLACE, PLACE, PLACE]
    assert "Granted" in capsys.readouterr().out


def test_a_place_of_the_project_also_gets_its_connect_page(portal, monkeypatch):
    poll_answers(portal, (200, APPROVED))
    grant_answers(portal, "pending", "active")
    monkeypatch.setattr(register_cli, "can_prompt", lambda _interactive: True)
    monkeypatch.setattr(grants, "places_of_project", lambda: [PLACE])
    assert register_cli.register(None, portal.url) == 0
    assert CONNECT in portal.opened


def test_an_active_grant_opens_nothing(portal, monkeypatch, capsys):
    poll_answers(portal, (200, APPROVED))
    grant_answers(portal, "active")
    monkeypatch.setattr(register_cli, "can_prompt", lambda _interactive: True)
    monkeypatch.setattr(grants, "places_of_project", lambda: [PLACE])
    assert register_cli.register(None, portal.url) == 0
    assert CONNECT not in portal.opened
    assert PLACE in capsys.readouterr().out


def test_a_grant_that_never_becomes_active_says_not_granted(portal, monkeypatch, capsys):
    poll_answers(portal, (200, APPROVED))
    grant_answers(portal, "pending")
    clock = iter(range(0, 10 ** 6, 60))
    monkeypatch.setattr(register_cli.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(register_cli, "can_prompt", lambda _interactive: True)
    monkeypatch.setattr(grants, "places_of_project", lambda: [PLACE])
    assert register_cli.register(None, portal.url) == 1
    assert "Not granted" in capsys.readouterr().out


def test_the_grant_wait_asks_once_each_poll_so_a_busy_answer_does_not_stretch_it(portal, monkeypatch):
    poll_answers(portal, (200, APPROVED))
    grant_answers(portal, "pending")
    monkeypatch.setattr(register_cli, "can_prompt", lambda _interactive: True)
    monkeypatch.setattr(grants, "places_of_project", lambda: [PLACE])
    retries = []
    real = register_cli.autoidm.post
    monkeypatch.setattr(register_cli.autoidm, "post",
                        lambda found, path, body, retry=False: retries.append(retry)
                        or real(found, path, body, retry))
    clock = iter(range(0, 10 ** 6, 300))
    monkeypatch.setattr(register_cli.time, "monotonic", lambda: next(clock))
    assert register_cli.register(None, portal.url) == 1
    assert retries[-1] is False


def test_yes_prints_the_connect_page_and_does_not_wait(portal, monkeypatch, capsys):
    poll_answers(portal, (200, APPROVED))
    grant_answers(portal, "pending")
    monkeypatch.setattr(register_cli, "can_prompt", lambda _interactive: True)
    monkeypatch.setattr(register_cli, "service_wanted", lambda: False)
    monkeypatch.setattr(grants, "places_of_project", lambda: [PLACE])
    assert register_cli.register(None, portal.url, True) == 0
    assert CONNECT in capsys.readouterr().out
    assert CONNECT not in portal.opened
    assert portal.statuses == [PLACE]


def test_no_one_at_a_terminal_does_not_wait(portal, monkeypatch):
    poll_answers(portal, (200, APPROVED))
    grant_answers(portal, "pending")
    monkeypatch.setattr(register_cli, "can_prompt", lambda _interactive: False)
    monkeypatch.setattr(grants, "places_of_project", lambda: [PLACE])
    assert register_cli.register(None, portal.url) == 0
    assert portal.statuses == [PLACE]


def test_the_code_flow_also_saves_the_command_keys(portal):
    portal.routes["/v1/register"] = lambda _body: (200, {
        "installation_id": INSTALLATION, "customer_id": CUSTOMER, "command_keys": KEYS,
        "command_keys_version": 1})
    assert register_cli.register("KQ7M-2RTX", portal.url) == 0
    assert json.loads(autoidm.files(CUSTOMER)[0].read_text())["command_keys"] == KEYS


def test_a_retry_of_the_same_registration_adds_the_keys(portal):
    answer = {"installation_id": INSTALLATION, "customer_id": CUSTOMER}
    portal.routes["/v1/register"] = lambda _body: (200, answer)
    assert register_cli.register("KQ7M-2RTX", portal.url) == 0
    key = autoidm.load_key(autoidm.files(CUSTOMER)[1].read_bytes())
    pending = autoidm.folder() / "pending-x.key"
    register_cli.write_key(pending, key)
    assert register_cli.save_registration(
        {**answer, "command_keys": KEYS, "command_keys_version": 1}, key, portal.url, pending) == 0
    assert json.loads(autoidm.files(CUSTOMER)[0].read_text())["command_keys"] == KEYS


def test_a_second_register_whose_pending_key_the_first_deleted_still_succeeds(portal):
    answer = {"installation_id": INSTALLATION, "customer_id": CUSTOMER}
    portal.routes["/v1/register"] = lambda _body: (200, answer)
    assert register_cli.register("KQ7M-2RTX", portal.url) == 0
    key = autoidm.load_key(autoidm.files(CUSTOMER)[1].read_bytes())
    gone = autoidm.folder() / "pending-gone.key"
    assert register_cli.save_registration(answer, key, portal.url, gone) == 0


def test_a_registration_of_another_customer_than_the_service_is_revoked(portal, capsys):
    from pdt import service
    service.write_settings({"version": 1, "customer": "cus_0000000000", "projects": None,
                            "named_projects": [], "backend": None})
    poll_answers(portal, (200, APPROVED))
    assert register_cli.register(None, portal.url) == 1
    assert len(portal.bodies("/v1/unregister")) == 1
    assert not autoidm.files(CUSTOMER)[0].exists() and not autoidm.files(CUSTOMER)[1].exists()
    out = " ".join(capsys.readouterr().out.split())
    assert "One computer serves one customer" in out


def test_the_project_gets_the_customer(portal, tmp_path, monkeypatch):
    project = tmp_path / "example"
    project.mkdir()
    (project / config.PROJECT_FILE).write_text("apps: []\n")
    monkeypatch.chdir(project)
    poll_answers(portal, (200, APPROVED))
    assert register_cli.register(None, portal.url) == 0
    assert CUSTOMER in (project / config.PROJECT_FILE).read_text()
    assert portal.bodies("/v1/device/start")[0]["projects"] == ["example"]


@pytest.mark.skipif(__import__("os").name == "nt", reason="tests macOS and Linux")
def test_on_macos_and_linux_register_says_the_service_runs_only_on_windows(portal, capsys):
    poll_answers(portal, (200, APPROVED))
    assert register_cli.register(None, portal.url) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "The pdt service runs only on Windows, so portal commands cannot reach this computer." in out
    assert "pdt service install" not in out


@pytest.mark.skipif(__import__("os").name == "nt", reason="tests macOS and Linux")
def test_on_macos_and_linux_service_install_refuses(capsys):
    from pdt import service
    assert service.install(None, None, True) == 1
    assert "runs only on Windows" in " ".join(capsys.readouterr().out.split())
