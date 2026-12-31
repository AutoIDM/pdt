import base64
import io
import json
import os
import types
import urllib.error
import urllib.parse

import msal
import pytest
import requests
from conftest import add_app
from dotenv import dotenv_values

from pdt import cli, config, deploy, email_alert, email_legacy
from pdt.utils import env_secret, send_email

pytestmark = pytest.mark.filterwarnings("ignore:pdt.utils.send_email:DeprecationWarning")

USER = "reports@example.com"
PASSWORD = {"PDT_SMTP_HOST": "smtp.example.com", "PDT_SMTP_USER": "pdt",
            "PDT_SMTP_PASSWORD": "secret"}
GOOGLE = {"PDT_SMTP_HOST": "smtp.gmail.com", "PDT_SMTP_USER": USER,
          "PDT_SMTP_OAUTH_CLIENT_ID": "client", "PDT_SMTP_OAUTH_CLIENT_SECRET": "hidden"}
MICROSOFT = {"PDT_SMTP_HOST": "smtp.office365.com", "PDT_SMTP_USER": USER,
             "PDT_SMTP_OAUTH_CLIENT_ID": "client"}
GRAPH = {"PDT_GRAPH_MAIL_USER": USER, "PDT_GRAPH_MAIL_CLIENT_ID": "client"}
SES = {"PDT_SES_REGION": "us-east-1", "PDT_SES_ACCESS_KEY_ID": "id",
       "PDT_SES_SECRET_ACCESS_KEY": "key"}
RESEND = {"PDT_RESEND_API_KEY": "re_1"}
ENTRY = ("alerts:\n  - type: email\n    method: smtp\n    from: alerts@example.com\n"
         "    to: [it-ops@example.com]\n    events: [job:run-failed]\n")
RUN = "from pdt.utils.send_email import send_email\n"


def encoded(data: dict) -> str:
    return base64.b64encode(json.dumps(data).encode()).decode()


def unpadded(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def microsoft_answer(access_token: str, refresh_token: str, expires_in: int) -> dict:
    claims = {"preferred_username": USER, "sub": "s", "oid": "o", "tid": "t", "aud": "client",
              "iss": "https://login.microsoftonline.com/t/v2.0", "exp": 4102444800}
    return {"access_token": access_token, "refresh_token": refresh_token, "token_type": "Bearer",
            "expires_in": expires_in, "client_info": unpadded({"uid": "o", "utid": "t"}),
            "id_token": f"{unpadded({'alg': 'none'})}.{unpadded(claims)}.x"}


def microsoft_sign_in(provider: str) -> str:
    """The saved sign-in as pdt 0.1.20 wrote it, with an access token that has expired."""
    cache = msal.SerializableTokenCache()
    cache.add({"client_id": "client", "scope": [email_legacy.SCOPES[provider]],
               "token_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
               "response": microsoft_answer("old", "refresh-1", 0)})
    return encoded({"client_id": "client", "msal": cache.serialize(), "provider": provider,
                    "user": USER})


def google_sign_in() -> str:
    return encoded({"client_id": "client", "provider": "google", "refresh_token": "refresh-1",
                    "user": USER})


@pytest.fixture
def app(project, monkeypatch):
    """An app that calls send_email, in the working folder, with no old setting set."""
    folder = add_app(project, "report", f"config:\n  email_from: {USER}\n", RUN)
    monkeypatch.chdir(folder)
    monkeypatch.setattr(email_legacy, "_access_tokens", {})
    for needed, read in email_legacy.METHODS.values():
        for name in (*needed, *read):
            # setenv first, so that monkeypatch also removes a value that the code sets.
            monkeypatch.setenv(name, "")
            monkeypatch.delenv(name)
    return folder


@pytest.fixture
def sent(monkeypatch):
    """What reached each email service, as (service, sign-in, sender, to, subject, text, html)."""
    found = []

    class Server:
        def __init__(self, host, port, timeout=None):
            self.host = host

        def __enter__(self):
            return self

        def __exit__(self, *_error):
            return False

        def starttls(self, context=None):
            self.greeted = False

        def ehlo(self):
            self.greeted = True

        def login(self, user, password):
            self.by = f"{user}:{password}"

        def auth(self, mechanism, answer):
            assert self.greeted and mechanism == "XOAUTH2"
            self.by = answer()

        def send_message(self, message):
            text, html = (message.get_body((kind,)).get_content().strip()
                          for kind in ("plain", "html"))
            found.append((self.host, self.by, message["From"], message["To"], message["Subject"],
                          text, html))

    def urlopen(request, timeout=None):
        found.append((request.full_url, request.get_header("Authorization"),
                      json.loads(request.data)))
        return io.BytesIO(b"")

    def client(service, **settings):
        return types.SimpleNamespace(
            send_email=lambda **fields: found.append((service, settings, fields)))

    monkeypatch.setattr(email_alert.smtplib, "SMTP", Server)
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    monkeypatch.setattr("boto3.client", client)
    return found


@pytest.fixture
def tokens(monkeypatch):
    """The token services of Google and Microsoft: the refresh tokens they got. A `refused`
    item in it makes Google answer that the sign-in ended."""
    used = []

    def answer(_session, method, url, data=None, **_options):
        status, body = 200, {}
        if method.upper() == "POST":
            fields = data if isinstance(data, dict) else dict(
                urllib.parse.parse_qsl(data.decode() if isinstance(data, bytes) else data))
            if "refused" in used:
                status, body = 400, {"error": "invalid_grant"}
            elif "googleapis" in url:
                body = {"access_token": "new", "expires_in": 3600}
            else:
                body = microsoft_answer("new", "refresh-2", 3600)
            used.append(fields["refresh_token"])
        else:
            base = "https://login.microsoftonline.com/common"
            body = {"authorization_endpoint": f"{base}/authorize", "token_endpoint": f"{base}/token",
                    "issuer": f"{base}/v2.0", "tenant_discovery_endpoint": base, "metadata": []}
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        return response

    monkeypatch.setattr(requests.Session, "request", answer)
    return used


def use(monkeypatch, values: dict) -> None:
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def send() -> str:
    return send_email.send_email(USER, "a@example.com, b@example.com", "Report", "body",
                                 "<p>body</p>")


BOTH = ["a@example.com", "b@example.com"]
MAIL = (USER, "a@example.com, b@example.com", "Report", "body", "<p>body</p>")
XOAUTH2 = f"user={USER}\x01auth=Bearer new\x01\x01"


@pytest.mark.parametrize(("values", "method", "expected"), [
    (PASSWORD, "smtp", ("smtp.example.com", "pdt:secret", *MAIL)),
    ({**GOOGLE, "PDT_SMTP_OAUTH_CACHE_B64": google_sign_in()}, "smtp",
     ("smtp.gmail.com", XOAUTH2, *MAIL)),
    ({**MICROSOFT, "PDT_SMTP_OAUTH_CACHE_B64": microsoft_sign_in("microsoft")}, "smtp",
     ("smtp.office365.com", XOAUTH2, *MAIL)),
    ({**GRAPH, "PDT_GRAPH_MAIL_CACHE_B64": microsoft_sign_in("graph")}, "graph",
     ("https://graph.microsoft.com/v1.0/me/sendMail", "Bearer new", {"message": {
         "subject": "Report", "body": {"contentType": "HTML", "content": "<p>body</p>"},
         "toRecipients": [{"emailAddress": {"address": address}} for address in BOTH]}})),
    (SES, "ses", ("ses", {"region_name": "us-east-1", "aws_access_key_id": "id",
                          "aws_secret_access_key": "key"},
                  {"Source": USER, "Destination": {"ToAddresses": BOTH}, "Message": {
                      "Subject": {"Data": "Report"},
                      "Body": {"Text": {"Data": "body"}, "Html": {"Data": "<p>body</p>"}}}})),
    (RESEND, "resend", ("https://api.resend.com/emails", "Bearer re_1", {
        "from": USER, "to": BOTH, "subject": "Report", "text": "body", "html": "<p>body</p>"})),
], ids=["password", "google", "microsoft", "graph", "ses", "resend"])
def test_each_old_setting_sends_with_no_email_entry(app, sent, tokens, monkeypatch, values, method,
                                                    expected):
    use(monkeypatch, values)
    assert send_email.pick_transport() == method
    assert send() == method
    assert sent == [expected]


def test_no_setting_and_no_entry_prints_the_body(app, sent, capsys):
    assert send() == "stdout"
    assert (sent, capsys.readouterr().out) == ([], "body\n")


def test_an_entry_for_other_events_leaves_the_old_settings_of_the_app_in_use(
        app, project, sent, tokens, monkeypatch):
    (project / "pdt.yml").write_text(ENTRY)
    use(monkeypatch, {**PASSWORD, **GRAPH, "PDT_GRAPH_MAIL_CACHE_B64": microsoft_sign_in("graph")})
    assert send() == "graph"
    assert email_legacy.app_problems(config.merged_app("report"), signed_in=True) == []


@pytest.mark.parametrize(("values", "code", "said"), [
    ({**PASSWORD, **RESEND}, 1, "set only one email option; found smtp, resend"),
    ({"PDT_SMTP_HOST": "smtp.example.com", "PDT_SMTP_USER": "pdt"}, 1, "PDT_SMTP_PASSWORD"),
    (GOOGLE, 1, "Google sign-in for email is missing or expired"),
    ({**GRAPH, "PDT_GRAPH_MAIL_USER": "other@example.com"}, 1, "must match PDT_GRAPH_MAIL_USER"),
    (RESEND, 3, "Resend answered HTTP 422: refused")])
def test_a_failure_with_the_old_settings_ends_the_app(app, monkeypatch, capsys, values, code, said):
    def refuse(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 422, "", {}, io.BytesIO(b"refused"))

    monkeypatch.setattr("urllib.request.urlopen", refuse)
    use(monkeypatch, values)
    with pytest.raises(SystemExit) as ended:
        send()
    assert ended.value.code == code
    assert said in capsys.readouterr().out


def test_an_ended_google_sign_in_with_no_terminal_ends_the_app(app, sent, tokens, monkeypatch,
                                                              capsys):
    use(monkeypatch, {**GOOGLE, "PDT_SMTP_OAUTH_CACHE_B64": google_sign_in()})
    tokens.append("refused")
    with pytest.raises(SystemExit) as ended:
        send()
    assert (ended.value.code, sent) == (1, [])
    assert "run or deploy the app from a terminal" in capsys.readouterr().out


def saved_refresh_token(value: str) -> str:
    cache = json.loads(json.loads(base64.b64decode(value))["msal"])
    return [token["secret"] for token in cache["RefreshToken"].values()][-1]


def test_a_deployed_job_saves_the_renewed_microsoft_sign_in(app, sent, tokens, monkeypatch):
    saved = {}
    monkeypatch.setattr(env_secret, "deployed", lambda: True)
    monkeypatch.setattr(env_secret, "update", saved.__setitem__)
    use(monkeypatch, {**GRAPH, "PDT_GRAPH_MAIL_CACHE_B64": microsoft_sign_in("graph")})
    send()
    assert tokens == ["refresh-1"]
    assert saved_refresh_token(saved["PDT_GRAPH_MAIL_CACHE_B64"]) == "refresh-2"


@pytest.mark.parametrize("command", ["run", "deploy"])
def test_run_and_deploy_renew_the_sign_in_and_save_it_before_the_app_starts(
        app, tokens, monkeypatch, command):
    values = {**GRAPH, "PDT_GRAPH_MAIL_CACHE_B64": microsoft_sign_in("graph")}
    (app / ".env").write_text("".join(f"{name}={value}\n" for name, value in values.items()))
    seen = []

    def start(*_args, **_options):
        seen.append(saved_refresh_token(dotenv_values(app / ".env")["PDT_GRAPH_MAIL_CACHE_B64"]))
        return 1

    if command == "run":
        monkeypatch.setattr(cli.local_runs, "recorded", start)
        cli.cmd_run(types.SimpleNamespace(app="report", deployed=False, kill=False))
    else:
        monkeypatch.setattr(deploy, "choose_schedule", lambda *_args: "")
        monkeypatch.setattr(deploy, "leave_old_place", lambda *_args: 0)
        monkeypatch.setattr(deploy, "_load", lambda name: (config.merged_app(name), "aws"))
        monkeypatch.setattr(deploy.config, "validate_app", lambda name: [])
        monkeypatch.setattr(deploy.regions, "choose_region", lambda *_args: "")
        monkeypatch.setattr(deploy, "provider_step", start)
        deploy.deploy("report", True)
    assert seen == ["refresh-2"]


def test_validate_names_the_missing_sender_and_the_missing_sign_in(app, monkeypatch, capsys):
    use(monkeypatch, GRAPH)
    monkeypatch.setattr("sys.argv", ["pdt", "validate", "report"])
    assert cli.main() == 1
    assert "Microsoft sign-in for email is missing" in " ".join(capsys.readouterr().out.split())
    (app / "pdt.yml").write_text("")
    assert cli.main() == 1
    assert "email_from is required" in capsys.readouterr().out


def test_an_entry_with_email_send_makes_the_old_settings_unused(app, project, monkeypatch):
    use(monkeypatch, GRAPH)
    (project / "pdt.yml").write_text(ENTRY.replace("job:run-failed", "email:send"))
    assert email_legacy.app_problems(config.merged_app("report"), signed_in=True) == []


def test_the_module_sends_its_standard_input(app, sent, monkeypatch, capsys):
    use(monkeypatch, {**RESEND, "PDT_EMAIL_FROM": USER})
    monkeypatch.setattr("sys.argv", ["send_email", "--to", "a@example.com", "--subject", "Hi"])
    monkeypatch.setattr("sys.stdin", io.StringIO("from a script"))
    assert send_email.main() == 0
    assert sent[0][2] == {"from": USER, "to": ["a@example.com"], "subject": "Hi",
                          "text": "from a script"}


def test_the_module_saves_the_renewed_microsoft_sign_in_in_the_env_file(app, sent, tokens,
                                                                        monkeypatch):
    values = {**GRAPH, "PDT_GRAPH_MAIL_CACHE_B64": microsoft_sign_in("graph")}
    (app / ".env").write_text("".join(f"{name}={value}\n" for name, value in values.items()))
    monkeypatch.setattr("sys.argv", ["send_email", "--from", USER, "--to", "a@example.com"])
    monkeypatch.setattr("sys.stdin", io.StringIO("from a script"))
    assert send_email.main() == 0
    assert len(sent) == 1
    assert saved_refresh_token(
        dotenv_values(app / ".env")["PDT_GRAPH_MAIL_CACHE_B64"]) == "refresh-2"
    if os.name != "nt":
        assert (app / ".env").stat().st_mode & 0o777 == 0o600


def test_a_renewed_sign_in_creates_no_env_file_without_a_terminal(app, tokens, monkeypatch):
    use(monkeypatch, {**GRAPH, "PDT_GRAPH_MAIL_CACHE_B64": microsoft_sign_in("graph")})
    email_legacy.sign_in(config.merged_app("report"))
    assert not (app / ".env").exists()
    assert saved_refresh_token(os.environ["PDT_GRAPH_MAIL_CACHE_B64"]) == "refresh-2"


@pytest.mark.parametrize(("app_env", "extra", "used"), [
    ("", {}, "stdout"),
    ("env:\n  required: [PDT_SMTP_HOST, PDT_SMTP_USER, PDT_SMTP_PASSWORD]\n", {}, "smtp"),
    ("", {"PDT_SMTP_AUTH": "password"}, "smtp")],
    ids=["values of the entry", "listed by the app", "a value that no entry reads"])
def test_an_smtp_entry_for_other_events_does_not_turn_on_the_email_of_an_app(
        app, project, sent, monkeypatch, capsys, app_env, extra, used):
    (project / "pdt.yml").write_text(ENTRY)
    (app / "pdt.yml").write_text(app_env)
    use(monkeypatch, {**PASSWORD, **extra})
    assert send() == used
    assert len(sent) == (used == "smtp")
    assert ("body\n" in capsys.readouterr().out) == (used == "stdout")
    no_sender = "email_from is required" in str(email_legacy.app_problems(config.merged_app("report")))
    assert no_sender == (used == "smtp")


@pytest.mark.parametrize(("reason", "said"), [
    ("SmtpClientAuthentication is disabled for the Mailbox", "disabled for this mailbox"),
    ("basic authentication is disabled", "Fix: set PDT_SMTP_AUTH=oauth2"),
    ("something new", "Check that Authenticated SMTP is enabled")])
def test_a_password_that_microsoft_365_refuses_ends_with_what_to_do(app, sent, monkeypatch, capsys,
                                                                    reason, said):
    def login(self, user, password):
        raise email_alert.smtplib.SMTPAuthenticationError(535, f"5.7.139 {reason}".encode())

    monkeypatch.setattr(email_alert.smtplib.SMTP, "login", login)
    use(monkeypatch, PASSWORD)
    with pytest.raises(SystemExit) as ended:
        send()
    assert ended.value.code == 3
    assert said in capsys.readouterr().out


def test_a_refused_graph_send_names_the_permission(app, tokens, monkeypatch, capsys):
    def refuse(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 403, "", {}, io.BytesIO(b"denied"))

    use(monkeypatch, {**GRAPH, "PDT_GRAPH_MAIL_CACHE_B64": microsoft_sign_in("graph")})
    monkeypatch.setattr("urllib.request.urlopen", refuse)
    with pytest.raises(SystemExit) as ended:
        send()
    assert ended.value.code == 3
    assert "Delegated permissions > Mail.Send" in capsys.readouterr().out
