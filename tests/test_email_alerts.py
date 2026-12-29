import time
import types
from datetime import datetime, timezone

import pytest
from conftest import add_app

from pdt import alert_message, alerts_cli, cli, config, email_alert, lifecycle, slack, teams
from pdt.utils import alerts, send_email

AT = datetime(2026, 10, 13, 14, 2, tzinfo=timezone.utc)
ENTRY = ("alerts:\n  - type: email\n    method: smtp\n    from: pdt-alerts@example.com\n"
         "    to: [it-ops@example.com]\n    events: [job:run-failed, compliance:changed, "
         "email:send]\n")
SMTP_ENV = {"PDT_SMTP_HOST": "smtp.example.com", "PDT_SMTP_USER": "pdt",
            "PDT_SMTP_PASSWORD": "secret"}


@pytest.fixture
def smtp(monkeypatch):
    """A stand-in for smtplib.SMTP that records each login and each message."""
    sent = []

    class Server:
        def __init__(self, host, port, timeout=None):
            self.at = (host, port)

        def __enter__(self):
            return self

        def __exit__(self, *_error):
            return False

        def starttls(self, context=None):
            pass

        def login(self, user, password):
            self.user = (user, password)

        def send_message(self, message):
            sent.append((self.at, self.user, message))
            return {address: (550, b"no such mailbox") for address in message["To"].split(", ")
                    if address == "gone@example.com"}

    monkeypatch.setattr(email_alert.smtplib, "SMTP", Server)
    for name, value in SMTP_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("PDT_SMTP_PORT", raising=False)
    return sent


def parts(message) -> tuple[str, str]:
    return (message.get_body(("plain",)).get_content(), message.get_body(("html",)).get_content())


def test_a_custom_event_of_an_app_reaches_the_email_type_with_subject_text_and_html(
        project, smtp, monkeypatch, capsys):
    (project / "pdt.yml").write_text("platform:\n  provider: azure\n" + ENTRY)
    monkeypatch.chdir(add_app(project, "compliance"))
    alerts.send("compliance:changed", "3 devices changed.", link="https://example.com/report",
                devices=3, options={"email": {"subject": "Compliance changed",
                                              "html": "<p>3 devices changed.</p>"}})
    (at, user, message), = smtp
    assert at == ("smtp.example.com", 587) and user == ("pdt", "secret")
    assert (message["From"], message["To"], message["Subject"]) == (
        "pdt-alerts@example.com", "it-ops@example.com", "Compliance changed")
    assert parts(message) == ("3 devices changed.\n", "<p>3 devices changed.</p>\n")
    assert "[alert]" not in capsys.readouterr().out


def test_an_app_alert_with_no_html_keeps_its_fields_its_link_and_a_long_text(
        project, smtp, monkeypatch):
    (project / "pdt.yml").write_text(ENTRY.replace("compliance:changed", "reports:over-limit"))
    monkeypatch.chdir(add_app(project, "report"))
    long = "Two reports are over the limit. " + "x" * alert_message.MAX_TEXT
    alerts.send("reports:over-limit", long, link="https://example.com/reports", total="$1,250.00")
    for body in parts(smtp[0][2]):
        body = body.replace("\n", "")
        assert long in body and "$1,250.00" in body and "https://example.com/reports" in body


@pytest.mark.parametrize("to", ["lead@example.com, cto@example.com",
                                ["lead@example.com", "cto@example.com"]])
def test_the_email_option_to_replaces_the_recipients_and_no_body_shows_it(
        project, smtp, monkeypatch, to):
    (project / "pdt.yml").write_text(ENTRY.replace("compliance:changed", "access:changed"))
    monkeypatch.chdir(add_app(project, "report"))
    alerts.send("access:changed", "Moved.", to="Finance")
    alerts.send("access:changed", "Moved.", to="Finance", options={"email": {"to": to}})
    assert [message["To"] for _at, _user, message in smtp] == [
        "it-ops@example.com", "lead@example.com, cto@example.com"]
    for _at, _user, message in smtp:
        for body in parts(message):
            assert "Finance" in body and "lead@example.com" not in body


def test_fields_named_like_an_email_setting_are_plain_fields_everywhere(project, smtp,
                                                                       monkeypatch):
    (project / "pdt.yml").write_text(ENTRY.replace("compliance:changed", "access:changed"))
    monkeypatch.chdir(add_app(project, "report"))
    fields = {"title": "Finance", "html": "page.html", "to_emails": "sam@example.com"}
    alerts.send("access:changed", "Moved.", **fields)
    message = smtp[0][2]
    assert (message["To"], message["Subject"]) == (
        "it-ops@example.com", f"Changed: report ({project.name})")
    assert "Title: Finance\nHtml: page.html\nTo emails: sam@example.com\n" in parts(message)[0]
    event = lifecycle.Event("access:changed", AT, {"app": "report", "text": "Moved.", **fields})
    assert alert_message.event_message(event).fields == (
        ("App", "report"), ("Title", "Finance"), ("Html", "page.html"),
        ("To emails", "sam@example.com"))
    assert alert_message.event_sentence(event) == "Changed: report: Moved."


def test_an_address_that_the_smtp_server_refuses_is_named(project, smtp, monkeypatch, capsys):
    (project / "pdt.yml").write_text(ENTRY)
    monkeypatch.chdir(add_app(project, "report"))
    alerts.send("compliance:changed", "Moved.",
                options={"email": {"to": ["lead@example.com", "gone@example.com"]}})
    shown = capsys.readouterr()
    assert "for gone@example.com (550 no such mailbox)" in shown.out + shown.err
    assert len(smtp) == 1


def test_send_email_continues_when_the_smtp_server_refuses_one_address(project, smtp,
                                                                       monkeypatch, capsys):
    monkeypatch.chdir(add_app(project, "report"))
    with pytest.warns(DeprecationWarning):
        assert send_email.send_email("pdt@example.com", "lead@example.com, gone@example.com",
                                     "Report", "Moved.") == "smtp"
    shown = capsys.readouterr()
    assert "for gone@example.com (550 no such mailbox)" in shown.out + shown.err


def test_slack_and_teams_do_not_show_the_email_options():
    event = lifecycle.Event("access:changed", AT, {"app": "report", "text": "Moved."},
                            {"email": {"subject": "Secret", "html": "Secret", "to": "Secret"}})
    for payload in (slack.message(event), teams.message(event)):
        assert "Moved." in str(payload) and "Secret" not in str(payload)


@pytest.mark.parametrize(("options", "error"), [
    ({"email": {"subjct": "Report"}},
     "email.subjct is not an option; use one of: email.subject, email.html, email.to"),
    ({"emial": {"subject": "Report"}},
     "no alerts type named 'emial' takes options; use one of: email"),
    ({"slack": {"subject": "Report"}},
     "no alerts type named 'slack' takes options; use one of: email"),
    ({"email": "Report"}, "the email options must be names and values: subject, html, to"),
    ({"email": {"subject": ["A", "B"]}}, "email.subject must be one text"),
    ({"email": {"to": [1]}}, "email.to must be one address or a list of addresses"),
    ("Report", "options must hold one section for each alerts type")])
def test_a_wrong_option_stops_the_alert_and_names_the_right_ones(project, smtp, monkeypatch,
                                                                 options, error):
    (project / "pdt.yml").write_text(ENTRY)
    monkeypatch.chdir(add_app(project, "report"))
    with pytest.raises(ValueError) as raised:
        alerts.send("compliance:changed", "Moved.", options=options)
    assert str(raised.value).startswith(error)
    assert smtp == []


def test_pdt_alert_takes_the_options_of_each_type(project, smtp, monkeypatch, capsys):
    (project / "pdt.yml").write_text(ENTRY)
    monkeypatch.chdir(add_app(project, "report"))
    command = ["pdt", "alert", "compliance:changed", "Moved.", "--field", "title=Finance"]
    monkeypatch.setattr("sys.argv", [
        *command, "--option", "email.subject=a=b", "--option", "email.to=lead@example.com",
        "--option", "email.to=cto@example.com"])
    assert cli.main() == 0
    message = smtp[0][2]
    assert (message["Subject"], message["To"]) == ("a=b", "lead@example.com, cto@example.com")
    assert "Title: Finance" in parts(message)[0]
    for option, error in (("subject=Report", "--option subject=Report: use TYPE.NAME=VALUE"),
                          ("email.subjct=Report", "email.subjct is not an option")):
        monkeypatch.setattr("sys.argv", [*command, "--option", option])
        assert cli.main() == 1
        assert f"error: {error}" in capsys.readouterr().out
    assert len(smtp) == 1


def test_a_built_in_event_gets_a_plain_and_an_html_body_from_its_message(project, smtp):
    (project / "pdt.yml").write_text(ENTRY)
    lifecycle.emit("job:run-failed", project="contoso-jobs", app="sync-users", provider="aws",
                   exit_code=1)
    lifecycle.flush()
    message = smtp[0][2]
    text, html = parts(message)
    assert message["Subject"] == "Run failed: sync-users (contoso-jobs)"
    assert text.startswith("Run failed: sync-users\n\nProject: contoso-jobs\nApp: sync-users\n")
    assert "Exit code: 1" in text and "job:run-failed at " in text
    assert "<b>Exit code</b></td><td>1</td>" in html and "<code>job:run-failed</code>" in html


def test_send_email_is_deprecated_and_sends_the_event_to_its_own_recipients(project, smtp,
                                                                           monkeypatch):
    (project / "pdt.yml").write_text(ENTRY)
    monkeypatch.chdir(add_app(project, "report"))
    with pytest.warns(DeprecationWarning, match="pdt.utils.alerts.send"):
        used = send_email.send_email("ignored@example.com", "a@example.com, b@example.com",
                                     "Report", "body", "<p>body</p>")
    lifecycle.flush()
    message = smtp[0][2]
    assert used == "smtp"
    assert (message["From"], message["To"], message["Subject"]) == (
        "pdt-alerts@example.com", "a@example.com, b@example.com", "Report")
    assert parts(message) == ("body\n", "<p>body</p>\n")
    with pytest.warns(DeprecationWarning, match="pdt.utils.alerts.send"):
        assert send_email.pick_transport() == "smtp"


def test_a_send_failure_is_a_warning_and_the_console_line_and_not_an_exit(project, smtp,
                                                                         monkeypatch, capsys):
    (project / "pdt.yml").write_text(ENTRY)
    monkeypatch.delenv("PDT_SMTP_PASSWORD")
    lifecycle.emit("job:run-failed", app="report")
    lifecycle.flush()
    out, err = capsys.readouterr()
    assert "The email alert could not send job:run-failed: PDT_SMTP_PASSWORD is not set" in err
    assert "[alert] not delivered to email: Run of report failed\n" in out


@pytest.mark.parametrize(("keys", "error"), [
    ("from: a@example.com\n    to: [b@example.com]",
     "needs method, one of: azure-communication-services, microsoft-365"),
    ("method: ses\n    from: a@example.com\n    to: [b@example.com]",
     "needs method, one of: azure-communication-services, microsoft-365, smtp"),
    ("method: smtp\n    to: [b@example.com]", "needs from"),
    ("method: smtp\n    from: a@example.com\n    to: b@example.com", "needs to, a list"),
])
def test_an_email_entry_needs_a_known_method_a_from_and_a_to_list(keys, error):
    entry = {"type": "email", "events": ["all"]}
    for line in keys.split("\n"):
        key, _, value = line.strip().partition(": ")
        entry[key] = [value[1:-1]] if value.startswith("[") else value
    with pytest.raises(config.ConfigError, match=f"the email alerts entry {error}"):
        lifecycle.parse_entry(entry, "pdt.yml")


@pytest.mark.parametrize(("method", "required", "optional"), [
    ("azure-communication-services", ["PDT_ACS_CONNECTION_STRING"], []),
    ("smtp", ["PDT_SMTP_HOST", "PDT_SMTP_USER", "PDT_SMTP_PASSWORD"], ["PDT_SMTP_PORT"]),
    ("microsoft-365", ["PDT_EMAIL_TENANT_ID", "PDT_EMAIL_CLIENT_ID", "PDT_EMAIL_PRIVATE_KEY_PATH"],
     ["PDT_EMAIL_PRIVATE_KEY_B64"]),
])
def test_every_app_gets_the_env_vars_of_the_method_and_lists_none_of_them(
        project, method, required, optional):
    (project / "pdt.yml").write_text(ENTRY.replace("smtp", method))
    add_app(project, "report")
    app = config.merged_app("report")
    spec = config.env_spec(app)
    assert (spec["required"], spec.get("optional", [])) == (required, optional)
    assert config.found_env_lines(app) == []


def test_a_b64_key_satisfies_the_key_path_of_microsoft_365(project):
    (project / "pdt.yml").write_text(ENTRY.replace("smtp", "microsoft-365"))
    add_app(project, "report")
    values = {"PDT_EMAIL_TENANT_ID": "t", "PDT_EMAIL_CLIENT_ID": "c",
              "PDT_EMAIL_PRIVATE_KEY_B64": "AAAA"}
    assert config.check_env(config.env_spec(config.merged_app("report")), values) == []


def test_microsoft_365_posts_to_send_mail_of_the_sender_with_the_html_body(monkeypatch):
    posted = []
    monkeypatch.setattr(email_alert, "graph_token", lambda values: "token")
    monkeypatch.setattr(alert_message, "post", lambda *args: posted.append(args[:4]))
    for name in ("PDT_EMAIL_TENANT_ID", "PDT_EMAIL_CLIENT_ID", "PDT_EMAIL_PRIVATE_KEY_B64"):
        monkeypatch.setenv(name, "x")
    entry = {"type": "email", "method": "microsoft-365", "from": "pdt-alerts@example.com",
             "to": ["it-ops@example.com"]}
    email_alert.send(entry, entry["to"], "Subject", "text", "<p>html</p>")
    (url, payload, _service, headers), = posted
    assert url == "https://graph.microsoft.com/v1.0/users/pdt-alerts%40example.com/sendMail"
    assert headers == {"Authorization": "Bearer token"}
    assert payload == {"message": {
        "subject": "Subject", "body": {"contentType": "HTML", "content": "<p>html</p>"},
        "toRecipients": [{"emailAddress": {"address": "it-ops@example.com"}}]}}


@pytest.mark.parametrize(("code", "message", "said"), [
    ("ErrorInvalidUser", "The requested user 'pdt-alerts@example.com' is invalid.",
     "pdt-alerts@example.com is not a mailbox in the Microsoft 365 organization of the app "
     "registration."),
    ("MailboxNotEnabledForRESTAPI",
     "The mailbox is either inactive, soft-deleted, or is hosted on-premise.",
     "pdt-alerts@example.com has no Exchange Online mailbox.")])
def test_a_send_from_an_address_with_no_mailbox_says_so_before_the_answer(monkeypatch, code,
                                                                          message, said):
    answer = f'Microsoft Graph answered HTTP 404: {{"error":{{"code":"{code}","message":"{message}"}}}}'

    def post(*_args):
        raise RuntimeError(answer)

    monkeypatch.setattr(email_alert, "graph_token", lambda values: "token")
    monkeypatch.setattr(alert_message, "post", post)
    for name in ("PDT_EMAIL_TENANT_ID", "PDT_EMAIL_CLIENT_ID", "PDT_EMAIL_PRIVATE_KEY_B64"):
        monkeypatch.setenv(name, "x")
    entry = {"type": "email", "method": "microsoft-365", "from": "pdt-alerts@example.com",
             "to": ["it-ops@example.com"]}
    with pytest.raises(RuntimeError) as raised:
        email_alert.send(entry, entry["to"], "Subject", "text")
    assert str(raised.value) == f"{said} {answer}"


@pytest.mark.parametrize(("status", "refusals", "sign_ins", "sent"), [
    (403, 4, 5, True), (403, 5, 5, False), (404, 1, 1, False)])
def test_a_send_that_microsoft_refuses_signs_in_again_for_a_maximum_of_five_times(
        monkeypatch, status, refusals, sign_ins, sent):
    tokens, posted = [], []

    def graph_token(_values):
        tokens.append(f"token-{len(tokens) + 1}")
        return tokens[-1]

    def post(_url, _payload, service, headers, _timeout):
        if len(tokens) <= refusals:
            raise RuntimeError(f"{service} answered HTTP {status}: refused")
        posted.append(headers["Authorization"])

    monkeypatch.setattr(email_alert, "graph_token", graph_token)
    monkeypatch.setattr(alert_message, "post", post)
    for name in ("PDT_EMAIL_TENANT_ID", "PDT_EMAIL_CLIENT_ID", "PDT_EMAIL_PRIVATE_KEY_B64"):
        monkeypatch.setenv(name, "x")
    entry = {"type": "email", "method": "microsoft-365", "from": "pdt-alerts@example.com",
             "to": ["it-ops@example.com"]}
    if sent:
        email_alert.send(entry, entry["to"], "Subject", "text")
    else:
        with pytest.raises(RuntimeError, match=f"HTTP {status}"):
            email_alert.send(entry, entry["to"], "Subject", "text")
    assert len(tokens) == sign_ins
    assert posted == (["Bearer token-5"] if sent else [])


ACS_CONNECTION = ("endpoint=https://contoso.communication.azure.com/;"
                  "accesskey=cGR0LXRlc3Qta2V5LTAxMjM0NTY3ODk=")


def test_the_acs_signature_matches_a_vector_computed_with_openssl():
    # Computed apart from pdt with openssl, by the steps of
    # https://learn.microsoft.com/en-us/azure/communication-services/tutorials/hmac-header-tutorial
    headers = email_alert.acs_headers(
        "https://contoso.communication.azure.com/emails:send?api-version=2023-03-31",
        b'{"senderAddress": "DoNotReply@example.com"}', "cGR0LXRlc3Qta2V5LTAxMjM0NTY3ODk=",
        "Fri, 13 Nov 2026 10:00:00 GMT")
    assert headers == {
        "x-ms-date": "Fri, 13 Nov 2026 10:00:00 GMT",
        "x-ms-content-sha256": "btDrQ0Njn+p5KMGlrCZ5kKISL1/qeT+qatzY5ambmbM=",
        "Authorization": "HMAC-SHA256 SignedHeaders=x-ms-date;host;x-ms-content-sha256"
                         "&Signature=R2wR6DwDWrel3HfqlwXmGPCSQbBKJ2Afh6a6PoTSBCc="}


def test_acs_posts_the_signed_email_to_the_endpoint_of_the_connection_string(monkeypatch):
    posted = []
    monkeypatch.setattr(alert_message, "post", lambda *args: posted.append(args))
    monkeypatch.setenv("PDT_ACS_CONNECTION_STRING", ACS_CONNECTION)
    entry = {"type": "email", "method": "azure-communication-services",
             "from": "DoNotReply@example.com", "to": ["it-ops@example.com"]}
    email_alert.send(entry, entry["to"], "Subject", "text", "<p>html</p>")
    (url, payload, service, headers, _timeout), = posted
    assert (url, service) == ("https://contoso.communication.azure.com/emails:send"
                              "?api-version=2023-03-31", "Azure Communication Services")
    assert payload == {"senderAddress": "DoNotReply@example.com",
                       "content": {"subject": "Subject", "plainText": "text",
                                   "html": "<p>html</p>"},
                       "recipients": {"to": [{"address": "it-ops@example.com"}]}}
    assert headers == email_alert.acs_headers(url, email_alert.json.dumps(payload).encode(),
                                              "cGR0LXRlc3Qta2V5LTAxMjM0NTY3ODk=",
                                              headers["x-ms-date"])


@pytest.mark.parametrize("sender, limit", [
    ("DoNotReply@0f1e2d3c.azurecomm.net", "5 email messages each minute and 10 each hour for "
                                          "0f1e2d3c.azurecomm.net"),
    ("alerts@example.com", "30 email messages each minute and 100 each hour for example.com")])
def test_an_acs_answer_429_names_the_limit(monkeypatch, sender, limit):
    def post(*_args):
        raise RuntimeError("Azure Communication Services answered HTTP 429: Too Many Requests")

    monkeypatch.setattr(alert_message, "post", post)
    monkeypatch.setenv("PDT_ACS_CONNECTION_STRING", ACS_CONNECTION)
    entry = {"type": "email", "method": "azure-communication-services", "from": sender,
             "to": ["it-ops@example.com"]}
    with pytest.raises(RuntimeError) as raised:
        email_alert.send(entry, entry["to"], "Subject", "text")
    assert str(raised.value) == ("Azure Communication Services refused the email: the "
                                 f"subscription reached its limit of {limit}")


def test_the_sign_in_assertion_names_the_certificate_as_microsoft_specifies(monkeypatch):
    import base64
    import io
    import json
    import urllib.parse

    import jwt
    from cryptography import x509
    from cryptography.hazmat.primitives.hashes import SHA256

    from pdt import email_setup
    pfx, der = email_setup.new_certificate()
    posted = []

    def urlopen(request, timeout=None):
        posted.append(urllib.parse.parse_qs(request.data.decode()))
        return io.BytesIO(json.dumps({"access_token": "token"}).encode())

    monkeypatch.setattr(email_alert.urllib.request, "urlopen", urlopen)
    values = {"PDT_EMAIL_TENANT_ID": "tenant", "PDT_EMAIL_CLIENT_ID": "client",
              "PDT_EMAIL_PRIVATE_KEY_B64": base64.b64encode(pfx).decode(),
              "PDT_EMAIL_PRIVATE_KEY_PATH": ""}
    assert email_alert.graph_token(values) == "token"
    assertion = posted[0]["client_assertion"][0]
    certificate = x509.load_der_x509_certificate(der)
    thumbprint = base64.urlsafe_b64encode(certificate.fingerprint(SHA256())).rstrip(b"=").decode()
    assert jwt.get_unverified_header(assertion) == {
        "alg": "PS256", "typ": "JWT", "x5t#S256": thumbprint}
    claims = jwt.decode(assertion, certificate.public_key(), algorithms=["PS256"],
                        audience="https://login.microsoftonline.com/tenant/oauth2/v2.0/token")
    assert (claims["iss"], claims["sub"]) == ("client", "client")


@pytest.mark.parametrize("value", [
    "example # password", "a#b", "it's", 'say "hi"', "back\\slash", "two\\\\slash", "end\\",
    "pa$$word", "$HOME", "'quoted'", "two words", "https://x.example/w?a=1&sig=ab%2F~"])
def test_a_saved_value_reads_back_from_the_env_file_exactly_as_typed(project, monkeypatch, value):
    from dotenv import dotenv_values
    monkeypatch.delenv("PDT_SMTP_PASSWORD", raising=False)
    alerts_cli.save(project, [], None, None, {"PDT_SMTP_PASSWORD": value})
    assert dotenv_values(project / ".env", encoding="utf-8-sig") == {"PDT_SMTP_PASSWORD": value}
    monkeypatch.delenv("PDT_SMTP_PASSWORD")
    config.load_env(project)
    assert alert_message.secret_value("PDT_SMTP_PASSWORD") == value
    assert config.os.environ["PDT_SMTP_PASSWORD"] == value


def test_a_value_that_needs_no_quotes_is_written_without_quotes(project, monkeypatch):
    monkeypatch.delenv("TEAMS_WEBHOOK_W1", raising=False)
    url = "https://a.environment.api.powerplatform.com/workflows/w1?api-version=1&sig=ab%2Fc~d"
    alerts_cli.save(project, [], None, None, {"TEAMS_WEBHOOK_W1": url})
    assert (project / ".env").read_text() == f"TEAMS_WEBHOOK_W1={url}\n"


def test_a_value_that_a_dot_env_file_cannot_hold_is_refused_before_anything_is_written(
        project, monkeypatch):
    with pytest.raises(config.ConfigError, match="cannot hold a value with"):
        alerts_cli.save(project, [], None, None, {"PDT_SMTP_PASSWORD": "a${HOME}b"})
    assert not (project / ".env").exists()


def test_setup_keeps_the_custom_event_names_and_exclude_events_when_the_events_change(
        project, smtp, monkeypatch):
    (project / "pdt.yml").write_text(
        "alerts:\n  - type: email\n    method: smtp\n    from: pdt-alerts@example.com\n"
        "    to: [it-ops@example.com]\n"
        "    events: [job:run-failed, report:ready, compliance:*, app:deploy-*]\n"
        "    exclude-events: [app:deploy-started]\n")
    queue = ["", "6 4", "", "n", "n"]
    monkeypatch.setattr(alerts_cli.console, "ask", lambda *_a, **_k: queue.pop(0))
    monkeypatch.setattr(alerts_cli.console, "confirm", lambda *_a, **_k: queue.pop(0) == "y")
    monkeypatch.setattr(alerts_cli, "can_prompt", lambda _interactive: True)
    assert alerts_cli.setup() == 0
    assert queue == []
    assert config.load_yaml(project / "pdt.yml")["alerts"] == [{
        "type": "email", "from": "pdt-alerts@example.com", "method": "smtp",
        "to": ["it-ops@example.com"],
        "events": ["app:deploy-completed", "app:deploy-failed", "job:run-started",
                   "report:ready", "compliance:*"],
        "exclude-events": ["app:deploy-started"]}]


def test_setup_keeps_an_entry_with_only_custom_events_when_no_event_is_checked(
        project, smtp, monkeypatch):
    (project / "pdt.yml").write_text(
        "alerts:\n  - type: email\n    method: smtp\n    from: pdt-alerts@example.com\n"
        "    to: [it-ops@example.com]\n    events: [job:run-failed, report:ready]\n")
    queue = ["", "6", "", "n", "n"]
    monkeypatch.setattr(alerts_cli.console, "ask", lambda *_a, **_k: queue.pop(0))
    monkeypatch.setattr(alerts_cli.console, "confirm", lambda *_a, **_k: queue.pop(0) == "y")
    monkeypatch.setattr(alerts_cli, "can_prompt", lambda _interactive: True)
    assert alerts_cli.setup() == 0
    assert config.load_yaml(project / "pdt.yml")["alerts"][0]["events"] == ["report:ready"]


def test_in_a_menu_setup_takes_the_email_method_the_marker_is_on(project, smtp, monkeypatch,
                                                                 press):
    for name in SMTP_ENV:
        monkeypatch.delenv(name)
    keys = press("space", "down", "down", "space", "enter", "enter", "down", "down", "enter")
    queue = ["it-ops@example.com", "pdt-alerts@example.com", "smtp.example.com", "", "pdt",
             "secret", "n"]
    monkeypatch.setattr(alerts_cli.console, "ask", lambda *_a, **_k: queue.pop(0))
    monkeypatch.setattr(alerts_cli.console, "secret", lambda *_a, **_k: queue.pop(0))
    monkeypatch.setattr(alerts_cli.console, "confirm", lambda *_a, **_k: queue.pop(0) == "y")
    monkeypatch.setattr(alerts_cli, "can_prompt", lambda _interactive: True)
    assert alerts_cli.setup() == 0
    assert (keys, queue) == ([], [])
    assert config.load_yaml(project / "pdt.yml")["alerts"][0]["method"] == "smtp"
    assert (project / ".env").read_text() == (
        "PDT_SMTP_HOST=smtp.example.com\nPDT_SMTP_USER=pdt\nPDT_SMTP_PASSWORD=secret\n")


def test_setup_asks_for_email_writes_pdt_yml_and_env_and_test_sends_to_each_entry(
        project, smtp, monkeypatch):
    for name in SMTP_ENV:
        monkeypatch.delenv(name)
    queue = ["3 1", "", "", "it-ops@example.com, lead@example.com", "3", "pdt-alerts@example.com",
             "smtp.example.com", "", "pdt", "secret", "n"]
    monkeypatch.setattr(alerts_cli.console, "ask", lambda *_a, **_k: queue.pop(0))
    monkeypatch.setattr(alerts_cli.console, "secret", lambda *_a, **_k: queue.pop(0))
    monkeypatch.setattr(alerts_cli.console, "confirm", lambda *_a, **_k: queue.pop(0) == "y")
    monkeypatch.setattr(alerts_cli, "can_prompt", lambda _interactive: True)
    assert alerts_cli.setup() == 0
    assert queue == []
    assert config.load_yaml(project / "pdt.yml")["alerts"] == [{
        "type": "email", "method": "smtp", "from": "pdt-alerts@example.com",
        "to": ["it-ops@example.com", "lead@example.com"],
        "events": ["app:deploy-completed", "app:deploy-failed", "job:run-failed"]}]
    assert (project / ".env").read_text() == (
        "PDT_SMTP_HOST=smtp.example.com\nPDT_SMTP_USER=pdt\nPDT_SMTP_PASSWORD=secret\n")
    assert alerts_cli.test() == 0
    message = smtp[0][2]
    assert message["To"] == "it-ops@example.com, lead@example.com"
    assert message["Subject"] == "Success, you're ready!"


@pytest.mark.parametrize("folder", ["project", "outside"])
def test_send_email_uses_the_entry_when_run_py_works_in_another_folder(project, smtp, monkeypatch,
                                                                       folder):
    (project / "pdt.yml").write_text(ENTRY)
    run_py = add_app(project, "report") / "run.py"
    monkeypatch.setitem(config.sys.modules, "__main__", types.SimpleNamespace(__file__=str(run_py)))
    monkeypatch.chdir(project if folder == "project" else project.parent)
    with pytest.warns(DeprecationWarning):
        assert send_email.send_email("", "lead@example.com", "Report", "body") == "smtp"
    assert [message["To"] for _at, _user, message in smtp] == ["lead@example.com"]


def test_send_email_with_no_recipient_ends_the_app_and_sends_nothing(project, smtp, monkeypatch,
                                                                     capsys):
    (project / "pdt.yml").write_text(ENTRY)
    monkeypatch.chdir(add_app(project, "report"))
    with pytest.warns(DeprecationWarning), pytest.raises(SystemExit) as ended:
        send_email.send_email("pdt@example.com", [], "Report", "body")
    assert (ended.value.code, smtp) == (1, [])
    assert "email to-address is empty" in capsys.readouterr().out


def test_an_email_shows_the_asterisks_and_backticks_of_the_app_and_formats_those_of_pdt(
        project, smtp, monkeypatch):
    (project / "pdt.yml").write_text(ENTRY.replace("compliance:changed", "unhandled"))
    monkeypatch.chdir(add_app(project, "report"))
    text = "Cron 0 2 * * 1 failed; 2*3*4 rows; files *.csv and *.txt; `id`"
    alerts.send("report:checked", text, size="2*3*4")
    plain, html = parts(smtp[0][2])
    for body in (plain, html):
        assert text in body and body.count("2*3*4") == 2
    assert "Unhandled event. No alerts entry lists report:checked" in plain
    assert "<b>Unhandled event.</b> No alerts entry lists <code>report:checked</code>" in html


def test_an_email_gets_more_time_than_the_other_alerts(project, smtp, monkeypatch, capsys):
    (project / "pdt.yml").write_text(ENTRY)
    monkeypatch.setattr(lifecycle, "FLUSH_SECONDS", 0.05)
    server = email_alert.smtplib.SMTP
    fast = server.send_message

    def slow(self, message):
        time.sleep(0.4)
        return fast(self, message)

    monkeypatch.setattr(server, "send_message", slow)
    lifecycle.emit("job:run-failed", app="report")
    lifecycle.flush()
    assert len(smtp) == 1
    assert "not delivered" not in capsys.readouterr().out
