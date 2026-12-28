import json
import re
import threading
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from conftest import add_app

from pdt import alert_message, alerts_cli, cli, config, deploy, lifecycle, slack

AT = datetime(2026, 10, 13, 14, 2, tzinfo=timezone.utc)
PARAMS = {"project": "contoso-jobs", "app": "sync-users", "provider": "aws"}


@pytest.fixture
def webhook():
    seen = []
    answer = {"status": 200, "body": "ok"}

    class Hook(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(answer["status"])
            self.end_headers()
            self.wfile.write(answer["body"].encode())

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/services/T1/B1/x", seen, answer
    server.shutdown()


def answers(monkeypatch, *replies):
    queue = list(replies)
    monkeypatch.setattr(alerts_cli.console, "ask", lambda *_a, **_k: queue.pop(0))
    monkeypatch.setattr(alerts_cli.console, "confirm", lambda *_a, **_k: queue.pop(0) == "y")
    monkeypatch.setattr(alerts_cli, "can_prompt", lambda _interactive: True)
    monkeypatch.setattr(alerts_cli.webbrowser, "open", lambda _url: True)
    return queue


def test_a_failed_scheduled_run_is_red_and_lists_every_parameter_in_order():
    event = lifecycle.Event("job:run-failed", AT, {
        **PARAMS, "run_id": "20261013T140200Z", "deployed": True, "trigger": "schedule",
        "exit_code": 1, "state": "runs/*-20261013T140200Z/"})
    assert slack.message(event) == {
        "text": "Run failed: sync-users (contoso-jobs)",
        "attachments": [{"color": "#E01E5A", "blocks": [
            {"type": "header",
             "text": {"type": "plain_text", "text": ":red_circle: Run failed: sync-users"}},
            {"type": "section", "fields": [
                {"type": "mrkdwn", "text": "*Project*\ncontoso-jobs"},
                {"type": "mrkdwn", "text": "*App*\nsync-users"},
                {"type": "mrkdwn", "text": "*Provider*\naws"},
                {"type": "mrkdwn", "text": "*Where*\nCloud run on AWS"},
                {"type": "mrkdwn", "text": "*Trigger*\nSchedule"},
                {"type": "mrkdwn", "text": "*Exit code*\n1"},
                {"type": "mrkdwn", "text": "*Run id*\n20261013T140200Z"},
                {"type": "mrkdwn", "text": "*Logs*\n`pdt logs sync-users --id 20261013T140200Z`"}]},
            {"type": "context", "elements": [{"type": "mrkdwn", "text":
                "`job:run-failed` at 2026-10-13 14:02 UTC, sent by pdt"}]}]}]}


@pytest.mark.parametrize(("deployed", "provider", "where", "logs"), [
    (False, "aws", "Local run on build-pc", False),
    (True, "windows", "Deployed run on build-pc", True),
    (True, "google-cloud", "Cloud run on Google Cloud", True),
])
def test_where_names_the_computer_or_cloud_and_logs_is_only_for_a_deployed_run(
        monkeypatch, deployed, provider, where, logs):
    monkeypatch.setattr(alert_message.socket, "gethostname", lambda: "build-pc")
    event = lifecycle.Event("job:run-completed", AT, {
        **PARAMS, "provider": provider, "run_id": "c77b2dd0", "deployed": deployed,
        "trigger": "manual", "exit_code": 0, "state": "runs/*-c77b2dd0/"})
    texts = [field["text"] for field in slack.message(event)["attachments"][0]["blocks"][1]["fields"]]
    assert f"*Where*\n{where}" in texts
    assert ("*Logs*\n`pdt logs sync-users --id c77b2dd0`" in texts) is logs
    assert not any("runs/" in text for text in texts)


@pytest.mark.parametrize(("name", "colour", "emoji"), [
    ("app:deploy-completed", "#2EB67D", ":large_green_circle:"),
    ("app:deploy-failed", "#E01E5A", ":red_circle:"),
    ("job:paused", "#1D9BD1", ":large_blue_circle:"),
])
def test_the_colour_and_the_title_say_the_outcome(name, colour, emoji):
    attachment = slack.message(lifecycle.Event(name, AT, PARAMS))["attachments"][0]
    assert attachment["color"] == colour
    assert attachment["blocks"][0]["text"]["text"].startswith(f"{emoji} ")


def test_an_unhandled_event_is_grey_and_says_why_it_came():
    blocks = slack.message(lifecycle.Event("job:run-started", AT, PARAMS), unhandled=True)
    assert blocks["attachments"][0]["color"] == "#868686"
    assert "*Unhandled event.*" in blocks["attachments"][0]["blocks"][1]["elements"][0]["text"]


def test_a_url_parameter_becomes_a_button():
    event = lifecycle.Event("job:run-failed", AT, {**PARAMS, "url": "https://example.com/run/1"})
    blocks = slack.message(event)["attachments"][0]["blocks"]
    assert {"type": "actions", "elements": [{"type": "button", "url": "https://example.com/run/1",
                                             "text": {"type": "plain_text", "text": "Open"}}]} in blocks


@pytest.mark.parametrize(("entry", "target"), [
    ({"webhook": "B1"}, "webhook B1"),
    ({"channel": "it-alerts"}, "#it-alerts"),
    ({"webhook": "B1", "name": "#ops"}, "#ops"),
])
def test_the_ready_footer_and_describe_name_the_entry_by_its_label(entry, target):
    footer = slack.ready_message("contoso-jobs", entry)["attachments"][0]["blocks"][-1]
    assert footer["elements"][0]["text"] == f"Test message to {target}, sent by `pdt alerts test`"
    assert alerts_cli.SETUPS["slack"].describe(entry) == f"Slack {target}"


@pytest.mark.parametrize(("url", "found"), [
    ("https://hooks.slack.com/services/T0123ABC/B0456DEF/xyz", "B0456DEF"),
    ("http://127.0.0.1:8080/services/T1/B1/x", "B1"),
])
def test_the_webhook_id_is_the_b_part_of_the_url(url, found):
    assert slack.webhook_id(url) == found


def test_a_url_with_no_webhook_id_gets_a_stable_hash():
    found = slack.webhook_id("https://example.com/hook")
    assert re.fullmatch("[0-9A-F]{8}", found)
    assert found == slack.webhook_id("https://example.com/hook") == alert_message.url_id(
        "https://example.com/hook")


def test_the_env_var_of_an_entry_comes_from_webhook_or_from_an_old_channel():
    assert slack.secret_name({"webhook": "B0456DEF", "name": "#ops"}) == "SLACK_WEBHOOK_B0456DEF"
    assert slack.secret_name({"channel": "#it-alerts"}) == "SLACK_WEBHOOK_IT_ALERTS"


def test_a_slack_error_raises_with_slacks_answer(webhook, monkeypatch):
    url, _seen, answer = webhook
    answer.update(status=404, body="no_service")
    monkeypatch.setenv("SLACK_WEBHOOK_IT_ALERTS", url)
    with pytest.raises(RuntimeError, match="Slack answered HTTP 404: no_service"):
        slack.deliver(lifecycle.Event("job:paused", AT, PARAMS), {"channel": "it-alerts"}, False)


def test_deliver_posts_to_the_webhook_of_a_webhook_entry(webhook, monkeypatch):
    url, seen, _answer = webhook
    monkeypatch.setenv("SLACK_WEBHOOK_B1", url)
    event = lifecycle.Event("app:deploy-failed", AT, PARAMS)
    slack.deliver(event, {"type": "slack", "webhook": "B1"}, False)
    assert seen == [slack.message(event)]


def test_a_missing_webhook_of_a_webhook_entry_names_its_label(project, monkeypatch):
    monkeypatch.delenv("SLACK_WEBHOOK_B1", raising=False)
    monkeypatch.delenv("PDT_ENV_JSON", raising=False)
    with pytest.raises(RuntimeError, match="SLACK_WEBHOOK_B1 is not set; run pdt alerts setup to "
                                           "connect Slack webhook B1"):
        slack.deliver(lifecycle.Event("job:paused", AT, PARAMS), {"webhook": "B1"}, False)


def test_a_cloud_job_finds_the_webhook_in_its_env_secret(monkeypatch):
    monkeypatch.delenv("SLACK_WEBHOOK_OPS", raising=False)
    monkeypatch.setenv("PDT_ENV_JSON", json.dumps({"SLACK_WEBHOOK_OPS": "https://hooks.slack.com/x"}))
    assert alert_message.secret_value("SLACK_WEBHOOK_OPS") == "https://hooks.slack.com/x"


def test_a_slack_entry_takes_no_other_key(project):
    with pytest.raises(config.ConfigError, match="a slack entry takes: type, events, "
                                                 "exclude-events, channel, name, webhook"):
        lifecycle.parse_alerts([{"type": "slack", "webhook": "B1", "url": "x", "events": ["all"]}],
                               "pdt.yml")


def test_save_root_alerts_replaces_only_the_alerts_block(project):
    (project / "pdt.yml").write_text(
        "# my project\nplatform:\n  provider: azure  # keep\nalerts:\n  - type: console\n"
        "    events: [all]\n\napps:\n  - name: report\n")
    config.save_root_alerts([{"type": "slack", "channel": "it-alerts", "events": ["job:*"]}])
    assert (project / "pdt.yml").read_text() == (
        "# my project\nplatform:\n  provider: azure  # keep\nalerts:\n  - type: slack\n"
        "    channel: it-alerts\n    events: [\"job:*\"]\n\napps:\n  - name: report\n")


@pytest.mark.parametrize("webhook_id", ["01234567", "1E10", "true", "0x1F"])
def test_save_root_alerts_quotes_an_id_that_yaml_reads_as_another_type(project, webhook_id):
    config.save_root_alerts([{"type": "teams", "webhook": webhook_id, "events": ["all"]}])
    assert config.load_yaml(project / "pdt.yml")["alerts"][0]["webhook"] == webhook_id


def test_setup_with_a_pasted_webhook_writes_pdt_yml_and_env_then_sends_the_test_on_yes(
        project, webhook, monkeypatch):
    url, seen, _answer = webhook
    monkeypatch.delenv("SLACK_WEBHOOK_B1", raising=False)
    queue = answers(monkeypatch, "", "1", "", url, "y", "y")
    assert alerts_cli.setup() == 0
    assert queue == []
    assert config.load_yaml(project / "pdt.yml")["alerts"] == [{
        "type": "slack", "webhook": "B1",
        "events": ["app:deploy-started", "app:deploy-completed", "app:deploy-failed",
                   "job:run-failed"]}]
    assert (project / ".env").read_text() == f"SLACK_WEBHOOK_B1={url}\n"
    assert [payload["text"] for payload in seen] == ["Success, you're ready!"]
    assert seen[0]["attachments"][0]["blocks"][-1]["elements"][0]["text"] == (
        "Test message to webhook B1, sent by `pdt alerts test`")
    assert config.read_state()["alerts_offered"] is True


def test_setup_again_for_the_same_webhook_replaces_its_entry(project, webhook, monkeypatch):
    url, _seen, _answer = webhook
    monkeypatch.delenv("SLACK_WEBHOOK_B1", raising=False)
    answers(monkeypatch, "", "", url, "y", "n")
    alerts_cli.setup()
    answers(monkeypatch, "", "4", "", "n", "n")
    alerts_cli.setup()
    assert config.load_yaml(project / "pdt.yml")["alerts"] == [{
        "type": "slack", "webhook": "B1",
        "events": ["app:deploy-completed", "app:deploy-failed", "job:run-started",
                   "job:run-failed"]}]


def test_an_old_channel_entry_stays_as_it_is_on_enter_at_every_question(project, monkeypatch):
    text = "alerts:\n  - type: slack\n    channel: it-alerts\n    events: [all]\n"
    (project / "pdt.yml").write_text(text)
    asked = []
    queue = answers(monkeypatch, "", "", "", "")
    monkeypatch.setattr(alerts_cli.console, "confirm",
                        lambda question, **_k: asked.append(question) or queue.pop(0) == "y")
    assert alerts_cli.setup() == 0
    assert queue == []
    assert asked == ["Replace Slack #it-alerts with a new one?",
                     "Send a test message to Slack #it-alerts now?"]
    assert (project / "pdt.yml").read_text() == text
    assert not (project / ".env").exists()


def test_setup_sends_no_test_message_on_the_default_answer_and_names_pdt_alerts_test(
        project, webhook, monkeypatch, capsys):
    url, seen, _answer = webhook
    monkeypatch.delenv("SLACK_WEBHOOK_B1", raising=False)
    answers(monkeypatch, "", "", url, "y", "n")
    assert alerts_cli.setup() == 0
    assert seen == []
    assert "Send one later with pdt alerts test." in capsys.readouterr().out


def test_setup_connects_and_tests_an_entry_with_no_events(project, webhook, monkeypatch):
    url, seen, _answer = webhook
    monkeypatch.delenv("SLACK_WEBHOOK_B1", raising=False)
    checked = " ".join(str(lifecycle.EVENTS.index(event) + 1)
                       for event in alerts_cli.SETUPS["slack"].events)
    answers(monkeypatch, "", checked, "", url, "y", "y")
    assert alerts_cli.setup() == 0
    assert config.load_yaml(project / "pdt.yml")["alerts"] == [
        {"type": "slack", "webhook": "B1", "events": []}]
    assert "no events yet" in json.dumps(seen)


APP_EVENTS = ["app:deploy-started", "app:deploy-completed", "app:deploy-failed", "app:destroy-started",
      "app:destroy-completed", "app:destroy-failed", "app:secrets-updated"]
SET_UP = ('platform:\n  provider: azure\nalerts:\n'
          '  - type: slack\n    channel: ops\n    events: ["app:*"]\n'
          '  - type: slack\n    channel: other\n    events: [all]\n'
          '  - type: console\n    events: [unhandled]  # by hand\n\napps:\n  - name: report\n')


def first_checked(monkeypatch):
    shown = {}
    questions = []

    def choice(_number, label):
        if questions.count(questions[-1]) == 1 and label.startswith("[x]"):
            shown.setdefault(questions[-1], []).append(label)

    monkeypatch.setattr(alerts_cli.console, "heading", questions.append)
    monkeypatch.setattr(alerts_cli.console, "choice", choice)
    return shown


def test_setup_starts_from_the_entries_in_pdt_yml(project, monkeypatch):
    (project / "pdt.yml").write_text(SET_UP)
    shown = first_checked(monkeypatch)
    answers(monkeypatch, "", "", "n", "n")
    assert alerts_cli.setup() == 0
    assert shown == {
        "Where should pdt send alerts?": ["[x] Slack: a message in a Slack channel"],
        "Which events should go to Slack?": [
            f"[x] {alert_message.event_words(event)} ({event})" for event in APP_EVENTS]}


@pytest.mark.parametrize("events, checked", [
    ("[all]\n    exclude-events: [\"job:*\"]", APP_EVENTS),
    ("[\"job:run-*\", app:deploy-failed]",
     ["app:deploy-failed", "job:run-started", "job:run-completed", "job:run-failed"]),
])
def test_the_events_shown_checked_are_the_ones_the_entry_receives(
        project, monkeypatch, events, checked):
    (project / "pdt.yml").write_text(f"alerts:\n  - type: console\n    events: {events}\n")
    shown = first_checked(monkeypatch)
    answers(monkeypatch, "", "")
    alerts_cli.setup()
    assert shown["Which events should go to Console?"] == [
        f"[x] {alert_message.event_words(event)} ({event})" for event in checked]


def test_an_unchecked_type_loses_its_entry_and_every_other_entry_stays(project, monkeypatch):
    (project / "pdt.yml").write_text(SET_UP)
    answers(monkeypatch, "1", "")
    assert alerts_cli.setup() == 0
    assert config.load_yaml(project / "pdt.yml")["alerts"] == [
        {"type": "slack", "channel": "other", "events": ["all"]},
        {"type": "console", "events": ["unhandled"]}]


def test_unchecking_the_only_entry_leaves_an_empty_list(project, monkeypatch):
    (project / "pdt.yml").write_text("alerts:\n  - type: console\n    events: [all]\n")
    answers(monkeypatch, "3", "")
    alerts_cli.setup()
    assert config.load_yaml(project / "pdt.yml")["alerts"] == []


def test_console_starts_unchecked_and_adds_an_entry_with_no_secret_and_no_test(
        project, monkeypatch):
    shown = first_checked(monkeypatch)
    answers(monkeypatch, "1 3", "", "3 5", "")
    assert alerts_cli.setup() == 0
    assert shown["Where should pdt send alerts?"] == ["[x] Slack: a message in a Slack channel"]
    assert config.load_yaml(project / "pdt.yml")["alerts"] == [{"type": "console", "events": [
        event for event in lifecycle.EVENTS
        if event not in ("app:deploy-failed", "job:run-completed")]}]
    assert not (project / ".env").exists()


def test_every_event_checked_is_written_as_all(project, monkeypatch):
    answers(monkeypatch, "1 3", "", "")
    alerts_cli.setup()
    assert (project / "pdt.yml").read_text().endswith(
        "alerts:\n  - type: console\n    events: [all]\n")


@pytest.mark.parametrize("events, shown", [
    (["all"], "all events"),
    (["app:*", "job:run-failed"], "app:*, Run failed"),
])
def test_the_ready_message_shows_the_events_in_the_words_of_pdt_yml(events, shown):
    payload = slack.ready_message("contoso-jobs", {"webhook": "B1", "events": events})
    assert payload["attachments"][0]["blocks"][1]["text"]["text"] == (
        f"pdt will post here for these events of the project *contoso-jobs*: {shown}.")


def test_setup_through_the_slack_app_names_the_entry_by_the_channel_from_connect_url(
        project, webhook, monkeypatch):
    url, seen, _answer = webhook
    monkeypatch.delenv("SLACK_WEBHOOK_B1", raising=False)
    codes = []

    class Connect(BaseHTTPRequestHandler):
        def do_POST(self):
            codes.append(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["code"])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"url": url, "channel": "#ops"}).encode())

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Connect)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setattr(alerts_cli, "CLIENT_ID", "123.456")
    monkeypatch.setattr(alerts_cli, "CONNECT_URL", f"http://127.0.0.1:{server.server_port}/slack")
    answers(monkeypatch, "", "", "y")
    opened = []

    def browser(authorize):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(authorize).query)
        opened.append(query)
        port, _, _nonce = query["state"][0].partition(".")
        callback = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode(
            {"code": "slack-code", "state": query["state"][0].partition(".")[2]})
        threading.Thread(target=urllib.request.urlopen, args=(callback,), daemon=True).start()
        return True

    monkeypatch.setattr(alerts_cli.webbrowser, "open", browser)
    try:
        assert alerts_cli.setup() == 0
    finally:
        server.shutdown()
    assert opened[0]["scope"] == ["incoming-webhook"]
    assert opened[0]["client_id"] == ["123.456"]
    assert codes == ["slack-code"]
    assert config.load_yaml(project / "pdt.yml")["alerts"] == [{
        "type": "slack", "webhook": "B1", "name": "#ops",
        "events": ["app:deploy-completed", "app:deploy-failed", "job:run-failed"]}]
    assert (project / ".env").read_text() == f"SLACK_WEBHOOK_B1={url}\n"
    assert [payload["text"] for payload in seen] == ["Success, you're ready!"]
    assert seen[0]["attachments"][0]["blocks"][-1]["elements"][0]["text"] == (
        "Test message to #ops, sent by `pdt alerts test`")


def test_alerts_test_sends_the_ready_message_to_every_slack_entry(project, webhook, monkeypatch):
    url, seen, _answer = webhook
    (project / "pdt.yml").write_text("platform:\n  provider: azure\nalerts:\n"
                                     "  - type: slack\n    channel: ops\n    events: [all]\n")
    add_app(project, "report", "alerts:\n  - type: slack\n    channel: report-alerts\n"
                               "    events: [job:run-failed]\n")
    monkeypatch.setenv("SLACK_WEBHOOK_OPS", url)
    monkeypatch.setenv("SLACK_WEBHOOK_REPORT_ALERTS", url)
    assert alerts_cli.test() == 0
    assert [payload["text"] for payload in seen] == ["Success, you're ready!"] * 2
    assert seen[0]["attachments"][0]["blocks"][1]["text"]["text"].endswith(": all events.")


def offer_setup(monkeypatch):
    calls = []
    monkeypatch.setattr(alerts_cli, "setup", lambda: calls.append("setup") or 0)
    return calls


def test_the_first_deploy_offers_setup_once_and_records_it(project, monkeypatch):
    add_app(project, "report")
    calls = offer_setup(monkeypatch)
    answers(monkeypatch, "n")
    alerts_cli.offer("report", assume_yes=False)
    alerts_cli.offer("report", assume_yes=False)
    assert calls == []
    assert config.read_state()["alerts_offered"] is True


def test_yes_at_the_offer_runs_setup(project, monkeypatch):
    add_app(project, "report")
    calls = offer_setup(monkeypatch)
    answers(monkeypatch, "y")
    alerts_cli.offer("report", assume_yes=False)
    assert calls == ["setup"]


@pytest.mark.parametrize("why", ["--yes", "no terminal", "alerts in pdt.yml", "alerts in app"])
def test_no_offer_with_yes_without_a_terminal_or_with_an_alerts_key(project, monkeypatch, why):
    add_app(project, "report", "alerts: []\n" if why == "alerts in app" else "")
    if why == "alerts in pdt.yml":
        (project / "pdt.yml").write_text("platform:\n  provider: azure\nalerts: []\n")
    calls = offer_setup(monkeypatch)
    answers(monkeypatch, "y")
    if why == "no terminal":
        monkeypatch.setattr(alerts_cli, "can_prompt", lambda _interactive: False)
    alerts_cli.offer("report", assume_yes=why == "--yes")
    assert calls == []
    assert "alerts_offered" not in config.read_state()


def test_deploy_offers_alerts_before_it_dispatches(project, monkeypatch):
    add_app(project, "report", "schedule: daily\n")
    order = []
    monkeypatch.setattr(deploy.regions, "choose_region", lambda *_a: "")
    monkeypatch.setattr(deploy.alerts_cli, "offer", lambda app, yes: order.append(("offer", app)))
    monkeypatch.setattr(deploy, "dispatch", lambda *a, **_k: order.append(("dispatch", a[1])) or 1)
    deploy.deploy("report", assume_yes=False, run=False)
    assert order == [("offer", "report"), ("dispatch", "deploy")]


def test_in_a_menu_space_turns_the_marked_box_on_or_off(press, capsys):
    press("space", "down", "down", "space", "enter")
    assert alerts_cli.checkboxes("Where should pdt send alerts?",
                                 [("slack", "Slack"), ("teams", "Teams"), ("console", "Console")],
                                 ["slack", "teams"]) == ["teams", "console"]
    out = capsys.readouterr().out
    assert "Type numbers" not in out
    assert [line for line in out.splitlines() if line][-2:] == ["  [x] Teams", "  [x] Console"]


def test_pdt_alert_posts_the_app_text_fields_and_link_to_each_entry_that_selects_it(
        project, webhook, monkeypatch):
    url, seen, _answer = webhook
    monkeypatch.setenv("SLACK_WEBHOOK_B1", url)
    monkeypatch.setenv("SLACK_WEBHOOK_B2", url)
    (project / "pdt.yml").write_text(
        "platform:\n  provider: aws\nalerts:\n"
        "  - {type: slack, webhook: B1, events: ['reports:*']}\n"
        "  - {type: slack, webhook: B2, events: ['job:*']}\n")
    monkeypatch.chdir(add_app(project, "app1"))
    monkeypatch.setattr("sys.argv", [
        "pdt", "alert", "reports:over-limit", "Two reports are over the limit",
        "--link", "https://example.com/reports", "--field", "total=$1,250.00"])
    assert cli.main() == 0
    [payload] = seen
    blocks = payload["attachments"][0]["blocks"]
    assert blocks[0]["text"]["text"] == ":large_blue_circle: Over limit: app1"
    assert {"type": "section", "text": {
        "type": "mrkdwn", "text": "Two reports are over the limit"}} in blocks
    fields = [field["text"] for block in blocks for field in block.get("fields", [])]
    assert "*App*\napp1" in fields and "*Total*\n$1,250.00" in fields
    assert blocks[-2]["elements"][0]["url"] == "https://example.com/reports"


@pytest.mark.parametrize(("events", "warnings"), [
    ("['license:*']", []),
    ("[job:run-failed, 'billing:*']", [
        "license-findings: the code sends the alert license:waste-over-limit, and no alerts entry "
        "lists it in events; add license:waste-over-limit to the events of an entry",
        "alerts events lists billing:*, and no app sends an alert of that name and pdt sends no "
        "event of that name"]),
])
def test_validate_names_the_alerts_an_app_sends_and_warns_when_no_entry_or_no_app_matches(
        project, monkeypatch, capsys, events, warnings):
    (project / "pdt.yml").write_text(
        f"platform:\n  provider: azure\nalerts:\n  - type: console\n    events: {events}\n")
    add_app(project, "license-findings", run_body=(
        "from pdt.utils import alerts\n\n"
        "def main():\n    alerts.send('license:waste-over-limit', 'text')\n"))
    monkeypatch.setattr("sys.argv", ["pdt", "validate"])
    assert cli.main() == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "alerts the code sends: license:waste-over-limit (run.py line 4)" in out
    for warning in warnings:
        assert warning in out
    assert ("no alerts entry" in out or "no app sends" in out) is bool(warnings)


def test_setup_lists_a_sent_alert_unchecked_and_keeps_a_name_it_does_not_know(
        project, monkeypatch):
    (project / "pdt.yml").write_text(
        "alerts:\n  - type: console\n    events: [job:run-failed, billing:over-budget]\n")
    add_app(project, "license-findings", run_body=(
        "from pdt.utils import alerts\n\n"
        "def main():\n    alerts.send('license:waste-over-limit', 'text')\n"))
    answers(monkeypatch, "", str(len(lifecycle.EVENTS) + 1), "")
    assert alerts_cli.setup() == 0
    assert config.load_yaml(project / "pdt.yml")["alerts"] == [{"type": "console", "events": [
        "job:run-failed", "license:waste-over-limit", "billing:over-budget"]}]
