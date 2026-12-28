"""The email alerts type: one email per event, sent with the method the entry names.

An entry is `{type: email, method: <method>, from: <address>, to: [<address>, ...]}`
plus its events. `METHODS` holds, for each method, the env vars it needs and the
ones it reads when they are set. The values are secrets, so they live in `.env`,
and `config.env_spec` adds the names to every app's env spec, so `pdt deploy`
sends them in the app's cloud secret. PDT_EMAIL_PRIVATE_KEY_PATH names a .pfx
file with no password; deploy sends it as PDT_EMAIL_PRIVATE_KEY_B64, as it does
for every `_PATH` variable.

An app's own alert can give the email type `OPTIONS`: `subject`, `html`, the HTML body,
and `to`, the addresses that replace the entry's `to`. An option that is empty or left
out has no effect. With `html`, the event's `text` is the plain body. Without it, both
bodies come from the event's Message (`plain` and `page`): the title, the text, the
fields, and the link. A `SEND_EMAIL` event, from the deprecated pdt.utils.send_email,
sends its `text` alone. Microsoft Graph takes one body, so `microsoft-365` sends the
HTML body when the event has one.
`azure-communication-services` signs its request with the access key of
PDT_ACS_CONNECTION_STRING (`endpoint=...;accesskey=...`) with the standard
library alone.

This module is in deploy_common.LIFECYCLE_MODULES, so it imports only what
lifecycle.py's script header installs.
The file is not named email.py, because lifecycle.py runs as a script from this
folder, where that name would hide the standard library's `email` package.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import replace
from email.message import EmailMessage
from email.utils import formatdate
from html import escape
from pathlib import Path

from pdt import alert_message, config
from pdt.alert_message import Message

KEYS = frozenset({"method", "from", "to"})
OPTIONS = ("subject", "html", "to")
TIMEOUT_SECONDS = 60
METHODS = {
    "azure-communication-services": (("PDT_ACS_CONNECTION_STRING",), ()),
    "microsoft-365": (("PDT_EMAIL_TENANT_ID", "PDT_EMAIL_CLIENT_ID",
                       "PDT_EMAIL_PRIVATE_KEY_PATH"), ("PDT_EMAIL_PRIVATE_KEY_B64",)),
    "smtp": (("PDT_SMTP_HOST", "PDT_SMTP_USER", "PDT_SMTP_PASSWORD"), ("PDT_SMTP_PORT",)),
}
SEND_EMAIL = "email:send"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
CERT_JWT_SECONDS = 60 * 10
# In the first minutes after the grant of Mail.Send, Microsoft gives some tokens without it.
SIGN_IN_TRIES = 5
ACS_API_VERSION = "2023-03-31"
# The sending limits of a subscription, per minute and per hour: an Azure managed domain
# (azurecomm.net), and a custom domain.
ACS_LIMITS = {"azure": (5, 10), "custom": (30, 100)}


def problem(entry: dict) -> str:
    """What is wrong with the entry's method, from, or to, or ""."""
    if entry.get("method") not in METHODS:
        return f"needs method, one of: {', '.join(METHODS)}"
    if not isinstance(entry.get("from"), str) or entry["from"].strip() == "":
        return "needs from, the address the email comes from"
    to = entry.get("to")
    if not (isinstance(to, list) and to and all(isinstance(a, str) and a.strip() for a in to)):
        return "needs to, a list of addresses, for example to: [it-ops@example.com]"
    return ""


def secrets(entry: dict) -> list[str]:
    return list(METHODS[entry["method"]][0])


def optional(entry: dict) -> list[str]:
    return list(METHODS[entry["method"]][1])


def label(entry: dict) -> str:
    return ", ".join(entry["to"])


def addresses(raw: object) -> list[str]:
    parts = raw if isinstance(raw, list) else str(raw or "").split(",")
    return [str(part).strip() for part in parts if str(part).strip()]


def unmarked(text: str) -> str:
    if not isinstance(text, alert_message.Markup):
        return text
    return re.sub(r"\*([^*]+)\*", r"\1", text).replace("`", "")


def marked(text: str) -> str:
    shown = escape(text)
    if isinstance(text, alert_message.Markup):
        shown = re.sub(r"\*([^*]+)\*", r"<b>\1</b>", shown)
        shown = re.sub(r"`([^`]+)`", r"<code>\1</code>", shown)
    return shown.replace("\n", "<br>")


def plain(message: Message) -> str:
    lines = [message.title]
    if message.note:
        lines += ["", unmarked(message.note)]
    if message.text:
        lines += ["", unmarked(message.text)]
    if message.fields:
        lines += ["", *(f"{name}: {unmarked(value)}" for name, value in message.fields)]
    if message.url:
        lines += ["", f"Open: {message.url}"]
    if message.footer:
        lines += ["", unmarked(message.footer)]
    return "\n".join(lines) + "\n"


def page(message: Message) -> str:
    parts = [f'<h2 style="color:{message.tone.colour}">{escape(message.title)}</h2>']
    if message.note:
        parts.append(f"<p>{marked(message.note)}</p>")
    if message.text:
        parts.append(f"<p>{marked(message.text)}</p>")
    if message.fields:
        rows = "".join(f'<tr><td style="padding-right:16px"><b>{escape(name)}</b></td>'
                       f"<td>{marked(value)}</td></tr>" for name, value in message.fields)
        parts.append(f"<table>{rows}</table>")
    if message.url:
        parts.append(f'<p><a href="{escape(message.url)}">Open</a></p>')
    if message.footer:
        parts.append(f'<p style="color:#868686;font-size:small">{marked(message.footer)}</p>')
    return "<html><body>" + "".join(parts) + "</body></html>"


class SomeRefused(RuntimeError):
    """The SMTP server took the email, but not for every address."""


def send_smtp(values: dict, sender: str, to: list[str], subject: str, text: str,
              html: str, access_token: str = "") -> None:
    host = values["PDT_SMTP_HOST"]
    try:
        port = int(values["PDT_SMTP_PORT"] or 587)
    except ValueError:
        raise RuntimeError(f"PDT_SMTP_PORT is {values['PDT_SMTP_PORT']!r}, not a number") from None
    message = EmailMessage()
    message["From"] = sender
    message["To"] = ", ".join(to)
    message["Subject"] = subject
    message.set_content(text)
    if html != "":
        message.add_alternative(html, subtype="html")
    try:
        if port == 465:
            smtp = smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(),
                                    timeout=TIMEOUT_SECONDS)
        else:
            smtp = smtplib.SMTP(host, port, timeout=TIMEOUT_SECONDS)
        with smtp:
            if port != 465:
                smtp.starttls(context=ssl.create_default_context())
            if access_token == "":
                smtp.login(values["PDT_SMTP_USER"], values["PDT_SMTP_PASSWORD"])
            else:
                # smtp.auth() sends no EHLO of its own, and smtplib reads the server's
                # "503 send hello first" as success.
                smtp.ehlo()
                smtp.auth("XOAUTH2", lambda challenge=None: (
                    f"user={values['PDT_SMTP_USER']}\x01auth=Bearer {access_token}\x01\x01"))
            refused = smtp.send_message(message)
    except (smtplib.SMTPException, OSError) as e:
        raise RuntimeError(f"the SMTP server {host} did not take the email: {e}") from None
    if refused:
        reasons = "; ".join(f"{address} ({code} {reason.decode(errors='replace')})"
                            for address, (code, reason) in refused.items())
        raise SomeRefused(f"the SMTP server {host} did not take the email for {reasons}; "
                          "it took the email for the other addresses")


def private_key(values: dict) -> bytes:
    if values["PDT_EMAIL_PRIVATE_KEY_B64"] != "":
        try:
            return base64.b64decode(values["PDT_EMAIL_PRIVATE_KEY_B64"], validate=True)
        except ValueError:
            raise RuntimeError("PDT_EMAIL_PRIVATE_KEY_B64 is not valid base64") from None
    path = Path(values["PDT_EMAIL_PRIVATE_KEY_PATH"]).expanduser()
    if not path.is_absolute():
        try:
            path = config.find_project() / path
        except config.ConfigError:
            path = Path.cwd() / path
    if not path.is_file():
        raise RuntimeError(f"PDT_EMAIL_PRIVATE_KEY_PATH names {path}, which is not a file")
    return path.read_bytes()


def graph_token(values: dict) -> str:
    """An app-only Microsoft Graph token, signed in with the certificate of the .pfx file."""
    try:
        import jwt
        from cryptography.hazmat.primitives.hashes import SHA256
        from cryptography.hazmat.primitives.serialization.pkcs12 import (
            load_key_and_certificates)
    except ImportError:
        raise RuntimeError("the microsoft-365 method needs the pyjwt and cryptography packages, "
                           "and they are not installed where this event was sent from") from None
    client_id = values["PDT_EMAIL_CLIENT_ID"]
    url = (f"https://login.microsoftonline.com/{values['PDT_EMAIL_TENANT_ID']}"
           "/oauth2/v2.0/token")
    try:
        key, cert, _extra = load_key_and_certificates(private_key(values), None)
    except ValueError as e:
        raise RuntimeError(f"the email certificate could not be loaded: {e}") from None
    if key is None or cert is None:
        raise RuntimeError("the email certificate file holds no private key or no certificate")
    now = int(time.time())
    assertion = jwt.encode(
        {"aud": url, "exp": now + CERT_JWT_SECONDS, "iss": client_id, "jti": str(uuid.uuid4()),
         "nbf": now, "sub": client_id}, key, algorithm="PS256",
        headers={"x5t#S256": base64.urlsafe_b64encode(
            cert.fingerprint(SHA256())).rstrip(b"=").decode("ascii")})
    form = {"scope": GRAPH_SCOPE, "client_id": client_id, "grant_type": "client_credentials",
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": assertion}
    request = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(),
                                     method="POST")
    try:
        with urllib.request.urlopen(request, timeout=alert_message.TIMEOUT_SECONDS) as response:
            return str(json.loads(response.read())["access_token"])
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace").strip()
        raise RuntimeError(f"Microsoft sign-in answered HTTP {e.code}: {body or e.reason}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"Microsoft sign-in could not be reached: {e.reason}") from None
    except (ValueError, KeyError):
        raise RuntimeError("Microsoft sign-in gave no access token") from None


def post_graph_mail(mailbox: str, token: str, to: list[str], subject: str, text: str,
                    html: str) -> None:
    """Send as `mailbox`: `users/<address>`, or `me` for the signed-in user."""
    body = {"contentType": "HTML", "content": html} if html != "" else {
        "contentType": "Text", "content": text}
    alert_message.post(
        f"https://graph.microsoft.com/v1.0/{mailbox}/sendMail",
        {"message": {"subject": subject, "body": body, "toRecipients": [
            {"emailAddress": {"address": address}} for address in to]}},
        "Microsoft Graph", {"Authorization": f"Bearer {token}"}, TIMEOUT_SECONDS)


def send_microsoft_365(values: dict, sender: str, to: list[str], subject: str, text: str,
                       html: str) -> None:
    for tries_left in reversed(range(SIGN_IN_TRIES)):
        try:
            post_graph_mail(f"users/{urllib.parse.quote(sender)}", graph_token(values), to,
                            subject, text, html)
            return
        except RuntimeError as e:
            if "Microsoft Graph answered HTTP 403" in str(e) and tries_left:
                continue
            if '"MailboxNotEnabledForRESTAPI"' in str(e):
                raise RuntimeError(f"{sender} has no Exchange Online mailbox. {e}") from None
            if '"ErrorInvalidUser"' not in str(e):
                raise
            raise RuntimeError(f"{sender} is not a mailbox in the Microsoft 365 organization of "
                               f"the app registration. {e}") from None


def acs_headers(url: str, body: bytes, access_key: str, date: str, method: str = "POST") -> dict:
    """The headers that sign a request of `body` to `url` with the access key of a
    Communication Service (HMAC-SHA256 of the verb, path and query, date, host, and body
    hash)."""
    parts = urllib.parse.urlsplit(url)
    content_hash = base64.b64encode(hashlib.sha256(body).digest()).decode()
    signed = f"{method}\n{parts.path}?{parts.query}\n{date};{parts.netloc};{content_hash}"
    try:
        key = base64.b64decode(access_key, validate=True)
    except ValueError:
        raise RuntimeError("the accesskey of PDT_ACS_CONNECTION_STRING is not valid base64") from None
    signature = base64.b64encode(hmac.digest(key, signed.encode(), hashlib.sha256)).decode()
    return {"x-ms-date": date, "x-ms-content-sha256": content_hash,
            "Authorization": "HMAC-SHA256 SignedHeaders=x-ms-date;host;x-ms-content-sha256"
                             f"&Signature={signature}"}


def acs_connection(connection_string: str) -> dict:
    """The endpoint and the accesskey of PDT_ACS_CONNECTION_STRING."""
    parts = {}
    for part in connection_string.split(";"):
        name, _, value = part.partition("=")
        parts[name.strip().lower()] = value.strip()
    if not parts.get("endpoint") or not parts.get("accesskey"):
        raise RuntimeError("PDT_ACS_CONNECTION_STRING needs endpoint=...;accesskey=...")
    return parts


def acs_status(operation_id: str) -> tuple[dict, int]:
    """The send result of the email that Azure Communication Services accepted as
    `operation_id`, and the seconds its Retry-After header names (0 with none)."""
    parts = acs_connection(alert_message.secret_value("PDT_ACS_CONNECTION_STRING"))
    url = (f"{parts['endpoint'].rstrip('/')}/emails/operations/"
           f"{urllib.parse.quote(operation_id, safe='')}?api-version={ACS_API_VERSION}")
    request = urllib.request.Request(url, headers=acs_headers(
        url, b"", parts["accesskey"], formatdate(usegmt=True), "GET"))
    try:
        with urllib.request.urlopen(request, timeout=alert_message.TIMEOUT_SECONDS) as response:
            retry = response.headers.get("Retry-After") or "0"
            return json.loads(response.read()), int(retry) if retry.isdigit() else 0
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace").strip()
        raise RuntimeError(f"Azure Communication Services answered HTTP {e.code}: "
                           f"{body or e.reason}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"Azure Communication Services could not be reached: {e.reason}") from None


def send_azure_communication_services(values: dict, sender: str, to: list[str], subject: str,
                                      text: str, html: str) -> str:
    """Hand the email to Azure Communication Services, and return its answer, which holds the
    id of the send operation. The service answers when it accepted the email, and sends it
    after that."""
    parts = acs_connection(values["PDT_ACS_CONNECTION_STRING"])
    url = f"{parts['endpoint'].rstrip('/')}/emails:send?api-version={ACS_API_VERSION}"
    content = {"subject": subject, "plainText": text}
    if html != "":
        content["html"] = html
    payload = {"senderAddress": sender, "content": content,
               "recipients": {"to": [{"address": address} for address in to]}}
    headers = acs_headers(url, json.dumps(payload).encode(), parts["accesskey"],
                          formatdate(usegmt=True))
    try:
        return alert_message.post(url, payload, "Azure Communication Services", headers,
                                  TIMEOUT_SECONDS)
    except RuntimeError as e:
        if "answered HTTP 429" not in str(e):
            raise
        domain = "azure" if sender.lower().endswith(".azurecomm.net") else "custom"
        minute, hour = ACS_LIMITS[domain]
        raise RuntimeError(f"Azure Communication Services refused the email: the subscription "
                           f"reached its limit of {minute} email messages each minute and "
                           f"{hour} each hour for {sender.rpartition('@')[2]}") from None


SENDERS = {"azure-communication-services": send_azure_communication_services,
           "microsoft-365": send_microsoft_365, "smtp": send_smtp}


def send(entry: dict, to: list[str], subject: str, text: str, html: str = "") -> str | None:
    needed, read = METHODS[entry["method"]]
    values = {name: alert_message.secret_value(name) for name in (*needed, *read)}
    missing = [name for name in needed if not config.is_set(values, name)]
    if missing:
        raise RuntimeError(f"{', '.join(missing)} is not set; run pdt alerts setup to connect "
                           "email")
    return SENDERS[entry["method"]](values, entry["from"], to, " ".join(subject.split()),
                                    text, html)


def send_ready(entry: dict, project: str) -> str | None:
    message = alert_message.ready_message(project, label(entry), entry.get("events", []))
    return send(entry, entry["to"], message.title, plain(message), page(message))


def options_problem(options: dict) -> str:
    for name in ("subject", "html"):
        if not isinstance(options.get(name) or "", str):
            return f"email.{name} must be one text"
    to = options.get("to") or []
    if not isinstance(to, (str, list)) or not all(isinstance(address, str) for address in to):
        return "email.to must be one address or a list of addresses"
    return ""


def deliver(event, entry: dict, unhandled: bool) -> None:
    message = alert_message.event_message(event, unhandled)
    options = event.options.get("email", {})
    text, html = str(event.params.get("text") or ""), options.get("html") or ""
    if html == "" and event.name != SEND_EMAIL:
        # event_message shortens a long text for Slack.
        message = replace(message, text=text)
        text, html = plain(message), page(message)
    send(entry, addresses(options.get("to")) or entry["to"],
         options.get("subject") or message.summary, text, html)
