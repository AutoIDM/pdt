"""Email from the settings of pdt 0.1.20, for an app that calls pdt.utils.send_email.

`METHODS` holds, for each method, the env vars it needs and the ones it reads when they
are set. `send` sends one email with the one method whose env vars are set, through
pdt.email_alert where that module has the method. These methods are not in
email_alert.METHODS, so no entry in pdt.yml takes them and `pdt alerts setup` does not
offer them. An email entry that receives `email:send` replaces them (`entry_for`).

`smtp` signs in with a password or, for Google and Microsoft, with OAuth; `graph` sends as
the signed-in user. The browser sign-in runs in `pdt run` and `pdt deploy` (`sign_in`). It
is saved as base64 of JSON in the env var `SignIn.saved_in`, in `.env` or, in a deployed
job, in the app's cloud secret. pdt 0.1.20 wrote the same JSON, so an existing sign-in
continues to work.
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from pathlib import Path

from pdt import alert_message, config, console, email_alert, lifecycle

METHODS = {
    "smtp": (("PDT_SMTP_HOST", "PDT_SMTP_USER"),
             ("PDT_SMTP_PORT", "PDT_SMTP_PASSWORD", "PDT_SMTP_AUTH", "PDT_SMTP_OAUTH_CLIENT_ID",
              "PDT_SMTP_OAUTH_CLIENT_SECRET", "PDT_SMTP_OAUTH_TENANT_ID",
              "PDT_SMTP_OAUTH_CACHE_B64")),
    "ses": (("PDT_SES_REGION",), ("PDT_SES_ACCESS_KEY_ID", "PDT_SES_SECRET_ACCESS_KEY")),
    "resend": (("PDT_RESEND_API_KEY",), ()),
    "graph": (("PDT_GRAPH_MAIL_USER", "PDT_GRAPH_MAIL_CLIENT_ID"),
              ("PDT_GRAPH_MAIL_TENANT_ID", "PDT_GRAPH_MAIL_CACHE_B64")),
}
OAUTH_HOSTS = {"smtp.gmail.com": "google", "smtp.office365.com": "microsoft",
               "smtp-mail.outlook.com": "microsoft"}
SCOPES = {"google": "https://mail.google.com/",
          "microsoft": "https://outlook.office.com/SMTP.Send",
          "graph": "https://graph.microsoft.com/Mail.Send"}
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
# Microsoft 365 answers 5.7.139 when it refuses a password, with one of these reasons.
PASSWORD_HELP = (
    ("disabled for the mailbox", (
        "SMTP AUTH is disabled for this mailbox.",
        "Fix: Microsoft 365 admin center > Users > Active users > <user> > Mail > Manage email "
        "apps > check Authenticated SMTP.",
        "Or PowerShell: Set-CASMailbox -Identity <user> -SmtpClientAuthenticationDisabled $false")),
    ("disabled for the tenant", (
        "SMTP AUTH is disabled for the whole tenant.",
        "Fix: Exchange admin center > Settings > Mail flow > uncheck 'Turn off SMTP AUTH protocol "
        "for your organization'.",
        "Or PowerShell: Set-TransportConfig -SmtpClientAuthenticationDisabled $false")),
    ("basic authentication is disabled", (
        "Basic authentication is turned off for this tenant, so SMTP AUTH with a password cannot "
        "work.",
        "Fix: set PDT_SMTP_AUTH=oauth2 and authorize the Microsoft account.")),
    ("security defaults", (
        "Security defaults or a Conditional Access policy blocks legacy (password) "
        "authentication.",
        "Fix: set PDT_SMTP_AUTH=oauth2 and authorize the Microsoft account.")),
    ("credentials were incorrect", (
        "Microsoft rejected the username or password.",
        "Fix: check the SMTP credentials, or set PDT_SMTP_AUTH=oauth2.")),
    ("", (
        "Microsoft 365 rejected SMTP AUTH for this account.",
        "Check that Authenticated SMTP is enabled for the mailbox.",
        "Use PDT_SMTP_AUTH=oauth2 if Microsoft rejects password authentication.")),
)
GRAPH_HELP = (
    "Microsoft Graph denied the send. Required permission: Microsoft Graph delegated Mail.Send.",
    "Fix: Entra admin center > App registrations > API permissions > Microsoft Graph > Delegated "
    "permissions > Mail.Send.",
    "Grant admin consent if the tenant requires it.",
)
_access_tokens: dict[tuple[str, str, str], str] = {}


class SettingsError(Exception):
    pass


@dataclass(frozen=True)
class SignIn:
    provider: str
    user: str
    client_id: str
    client_secret: str
    tenant: str
    saved_in: str

    @property
    def name(self) -> str:
        return "Google" if self.provider == "google" else "Microsoft"


def env(name: str) -> str:
    return os.environ.get(name, "").strip()


def entry_for(entries: list[dict]) -> dict | None:
    """The first email entry that receives `email:send`."""
    for entry, _unhandled in lifecycle.receivers(entries, email_alert.SEND_EMAIL):
        if entry["type"] == "email":
            return entry
    return None


def smtp_is_of_the_app(app: dict) -> bool:
    """Whether the PDT_SMTP_ values are old settings of the app, and not only the values of
    an `smtp` entry in its alerts list."""
    if not any(entry.get("method") == "smtp" for entry in app["alerts"]):
        return True
    needed, read = METHODS["smtp"]
    of_entries = {name for names in email_alert.METHODS["smtp"] for name in names}
    listed = [*(app["env"].get("required") or []), *(app["env"].get("optional") or [])]
    return (any(env(name) for name in read if name not in of_entries)
            or any(name in listed for name in (*needed, *read)))


def configured(app: dict) -> list[str]:
    """The methods with an env var set."""
    return [method for method, (needed, read) in METHODS.items()
            if any(env(name) for name in (*needed, *read))
            and (method != "smtp" or smtp_is_of_the_app(app))]


def refusal_help(method: str, error: str) -> tuple[str, ...]:
    """What to do about a password or a permission that Microsoft refused."""
    if method == "smtp" and "5.7.139" in error:
        return next(lines for reason, lines in PASSWORD_HELP if reason in error.lower())
    if method == "graph" and ("HTTP 403" in error or "ErrorAccessDenied" in error):
        return GRAPH_HELP
    return ()


def smtp_provider() -> str:
    """The OAuth provider of the SMTP server, or "" for a sign-in with the password."""
    provider = OAUTH_HOSTS.get(env("PDT_SMTP_HOST").lower().rstrip("."), "")
    password = env("PDT_SMTP_PASSWORD")
    auth = env("PDT_SMTP_AUTH").lower() or ("oauth2" if provider and not password else "password")
    if auth not in ("password", "oauth2"):
        raise SettingsError("PDT_SMTP_AUTH must be password or oauth2")
    if auth == "password":
        if password == "":
            raise SettingsError("missing required env var PDT_SMTP_PASSWORD")
        return ""
    if provider == "":
        raise SettingsError(f"SMTP OAuth works only with {', '.join(OAUTH_HOSTS)}")
    return provider


def sign_in_of(method: str) -> SignIn | None:
    if method == "graph":
        return SignIn("graph", env("PDT_GRAPH_MAIL_USER"), env("PDT_GRAPH_MAIL_CLIENT_ID"), "",
                      env("PDT_GRAPH_MAIL_TENANT_ID") or "common", "PDT_GRAPH_MAIL_CACHE_B64")
    provider = smtp_provider() if method == "smtp" else ""
    if provider == "":
        return None
    return SignIn(provider, env("PDT_SMTP_USER"), env("PDT_SMTP_OAUTH_CLIENT_ID"),
                  env("PDT_SMTP_OAUTH_CLIENT_SECRET"), env("PDT_SMTP_OAUTH_TENANT_ID") or "common",
                  "PDT_SMTP_OAUTH_CACHE_B64")


def problems(app: dict) -> list[str]:
    methods = configured(app)
    if len(methods) > 1:
        return [f"set only one email option; found {', '.join(methods)}"]
    if not methods:
        return []
    missing = [name for name in METHODS[methods[0]][0] if env(name) == ""]
    if methods == ["ses"]:
        keys = [name for name in METHODS["ses"][1] if env(name) == ""]
        missing += keys if len(keys) == 1 else []
    if not missing:
        try:
            signin = sign_in_of(methods[0])
        except SettingsError as e:
            return [str(e)]
        if signin and signin.client_id == "":
            missing.append("PDT_SMTP_OAUTH_CLIENT_ID")
        if signin and signin.provider == "google" and signin.client_secret == "":
            missing.append("PDT_SMTP_OAUTH_CLIENT_SECRET")
    return [f"missing required env var {name}" for name in missing]


def sender_problem(sender: str) -> str:
    """Why Microsoft Graph cannot send from this address, or ""."""
    if sender.strip().casefold() == env("PDT_GRAPH_MAIL_USER").casefold():
        return ""
    return ("the sender (email_from) must match PDT_GRAPH_MAIL_USER, because Microsoft Graph "
            "sends as the signed-in user")


def uses(app: dict) -> bool:
    run_py = app["dir"] / "run.py"
    return (run_py.is_file() and "pdt.utils.send_email" in run_py.read_text(encoding="utf-8")
            and entry_for(app["alerts"]) is None)


def app_problems(app: dict, signed_in: bool = False) -> list[str]:
    """What stops `send_email` in this app. `signed_in` also asks for a saved sign-in."""
    methods = configured(app) if uses(app) else []
    if not methods:
        return []
    found = problems(app)
    sender = str(app["config"].get("email_from") or "").strip()
    if sender == "":
        found.append("email_from is required when sending email; set it in the app's pdt.yml")
    elif methods == ["graph"] and env("PDT_GRAPH_MAIL_USER") and sender_problem(sender):
        found.append(sender_problem(sender))
    if signed_in and not found:
        signin = sign_in_of(methods[0])
        if signin and env(signin.saved_in) == "":
            found.append(f"the {signin.name} sign-in for email is missing; run or deploy the app "
                         "from a terminal")
    return found


def sign_in(app: dict) -> None:
    if uses(app):
        renew(app, app["dir"])


def renew(app: dict, folder: Path) -> None:
    """Renew the saved sign-in and save it in the .env file that `folder` reads, or ask for
    a new sign-in in the browser."""
    methods = configured(app)
    signin = sign_in_of(methods[0]) if methods else None
    if signin is None:
        return
    files = config.find_env_files(folder)
    # With no .env and no terminal, as in CI, pdt must not create one.
    new = folder / ".env" if config.can_prompt(None) else None
    access_token(signin, files[0] if files else new)


def saved(signin: SignIn) -> dict:
    raw = env(signin.saved_in)
    if raw == "":
        return {}
    try:
        data = json.loads(base64.b64decode(raw, validate=True))
        same = (data.get("provider"), str(data.get("user") or "").casefold(),
                data.get("client_id")) == (signin.provider, signin.user.casefold(),
                                           signin.client_id)
    except (ValueError, AttributeError):
        raise SettingsError(f"{signin.saved_in} is invalid; remove it and run the app "
                            "again") from None
    return data if same else {}


def save(signin: SignIn, secret: dict, env_file: Path | None) -> None:
    from pdt.utils import env_secret
    data = {"client_id": signin.client_id, "provider": signin.provider, "user": signin.user,
            **secret}
    value = base64.b64encode(
        json.dumps(data, separators=(",", ":"), sort_keys=True).encode()).decode()
    os.environ[signin.saved_in] = value
    try:
        if env_file is not None:
            from dotenv import set_key
            env_secret.private_file(env_file)
            set_key(str(env_file), signin.saved_in, value, quote_mode="never")
            console.done(f"Saved email authorization in {console.value(env_file)}.")
        elif env_secret.deployed():
            env_secret.update(signin.saved_in, value)
    except Exception as e:
        raise SettingsError(f"could not save {signin.saved_in}: {e}") from e


def confirm(signin: SignIn) -> None:
    if not config.can_prompt(None):
        raise SettingsError(f"the {signin.name} sign-in for email is missing or expired; run or "
                            "deploy the app from a terminal")
    console.say()
    console.say(f"{signin.name} must let pdt send email as {console.value(signin.user)}.")
    if signin.provider == "google":
        console.say("Google asks for full Gmail permission. pdt uses it only to send email.")
    try:
        answer = console.confirm(f"Open {signin.name} sign-in now?", default=True)
    except EOFError:
        answer = False
    if not answer:
        raise SettingsError("the email sign-in was not completed")


def google_token(signin: SignIn, env_file: Path | None) -> str:
    from google.auth.exceptions import GoogleAuthError, RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    refresh_token = str(saved(signin).get("refresh_token") or "")
    if refresh_token != "":
        credentials = Credentials(
            token=None, refresh_token=refresh_token, token_uri=GOOGLE_TOKEN_URL,
            client_id=signin.client_id, client_secret=signin.client_secret,
            scopes=[SCOPES["google"]])
        try:
            credentials.refresh(Request())
            if credentials.refresh_token != refresh_token:
                save(signin, {"refresh_token": credentials.refresh_token}, env_file)
            return credentials.token
        except RefreshError:
            console.warn("The Google sign-in for email has expired.")
        except GoogleAuthError as e:
            raise SettingsError(f"the Google sign-in for email could not be renewed: {e}") from e
    confirm(signin)
    flow = InstalledAppFlow.from_client_config({"installed": {
        "client_id": signin.client_id, "client_secret": signin.client_secret,
        "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": GOOGLE_TOKEN_URL,
        "redirect_uris": ["http://localhost"]}}, [SCOPES["google"]])
    try:
        credentials = flow.run_local_server(
            port=0, access_type="offline", prompt="consent", login_hint=signin.user,
            authorization_prompt_message="Opening Google sign-in in your browser...",
            success_message="Google authorization completed. You can close this window.")
    except Exception as e:
        raise SettingsError(f"the Google sign-in failed: {e}") from e
    if not credentials.refresh_token:
        raise SettingsError("Google did not return a refresh token; remove the app's access in "
                            "your Google account and try again")
    save(signin, {"refresh_token": credentials.refresh_token}, env_file)
    return credentials.token


def microsoft_token(signin: SignIn, env_file: Path | None) -> str:
    import msal
    scopes = [SCOPES[signin.provider]]
    cache = msal.SerializableTokenCache()
    try:
        cache.deserialize(str(saved(signin).get("msal") or ""))
    except ValueError as e:
        raise SettingsError(f"{signin.saved_in} is invalid; remove it and run the app "
                            "again") from e
    client = msal.PublicClientApplication(
        signin.client_id, authority=f"https://login.microsoftonline.com/{signin.tenant}",
        token_cache=cache)

    def refresh_tokens() -> list:
        return list(cache.search(msal.TokenCache.CredentialType.REFRESH_TOKEN))

    before = refresh_tokens()
    accounts = client.get_accounts(username=signin.user)
    result = client.acquire_token_silent(scopes, account=accounts[0]) if accounts else None
    if result and "access_token" in result:
        if refresh_tokens() != before:
            save(signin, {"msal": cache.serialize()}, env_file)
        return result["access_token"]
    confirm(signin)
    try:
        result = client.acquire_token_interactive(scopes, login_hint=signin.user,
                                                  prompt="select_account")
    except Exception as e:
        raise SettingsError(f"the Microsoft sign-in failed: {e}") from e
    if "access_token" not in result:
        raise SettingsError("the Microsoft sign-in failed: "
                            f"{result.get('error_description') or result.get('error')}")
    save(signin, {"msal": cache.serialize()}, env_file)
    return result["access_token"]


def access_token(signin: SignIn, env_file: Path | None = None) -> str:
    key = (signin.provider, signin.user.casefold(), signin.client_id)
    if key not in _access_tokens:
        get = google_token if signin.provider == "google" else microsoft_token
        _access_tokens[key] = get(signin, env_file)
    return _access_tokens[key]


def send_ses(values: dict, sender: str, to: list[str], subject: str, text: str,
             html: str) -> None:
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError
    keys = {}
    if values["PDT_SES_ACCESS_KEY_ID"] != "":
        keys = {"aws_access_key_id": values["PDT_SES_ACCESS_KEY_ID"],
                "aws_secret_access_key": values["PDT_SES_SECRET_ACCESS_KEY"]}
    body = {"Text": {"Data": text}}
    if html != "":
        body["Html"] = {"Data": html}
    try:
        boto3.client("ses", region_name=values["PDT_SES_REGION"], **keys).send_email(
            Source=sender, Destination={"ToAddresses": to},
            Message={"Subject": {"Data": subject}, "Body": body})
    except (BotoCoreError, ClientError) as e:
        raise RuntimeError(f"Amazon SES did not take the email: {e}") from None


def send_resend(values: dict, sender: str, to: list[str], subject: str, text: str,
                html: str) -> None:
    fields = {"from": sender, "to": to, "subject": subject, "text": text}
    if html != "":
        fields["html"] = html
    alert_message.post("https://api.resend.com/emails", fields, "Resend", {
        "Authorization": f"Bearer {values['PDT_RESEND_API_KEY']}", "User-Agent": "pdt/1.0"},
        email_alert.TIMEOUT_SECONDS)


def send(method: str, sender: str, to: list[str], subject: str, text: str, html: str) -> None:
    """Send one email. A SettingsError is a wrong setting or sign-in; a RuntimeError is an
    email that the service did not take."""
    if method == "graph" and sender_problem(sender):
        raise SettingsError(sender_problem(sender))
    values = {name: env(name) for names in METHODS[method] for name in names}
    signin = sign_in_of(method)
    token = access_token(signin) if signin else ""
    subject = " ".join(subject.split())
    if method == "smtp":
        email_alert.send_smtp(values, sender, to, subject, text, html, token)
    elif method == "graph":
        email_alert.post_graph_mail("me", token, to, subject, text, html)
    elif method == "ses":
        send_ses(values, sender, to, subject, text, html)
    else:
        send_resend(values, sender, to, subject, text, html)
