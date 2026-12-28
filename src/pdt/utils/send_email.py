"""Deprecated: send an email from an app. Use `pdt.utils.alerts.send`.

When an email entry of the app's `alerts:` list receives `email:send`, `send_email`
sends that alert with the subject, the HTML, and `to_addrs` as its email options. The
entry sends it from its own `from`, so `from_addr` is not used. A
failure is then a warning in the log and does not end the app.

With no such entry, `send_email` works as in pdt 0.1.20: it sends from `from_addr` with
the one email method whose env vars are set (pdt.email_legacy), and prints the body when
none is set. A failure then ends the app, with exit code 1 for a wrong setting or sign-in
and 3 for an email that the service did not take.

`send_email` and `pick_transport` return the method, or "stdout" for a printed body.

`python -m pdt.utils.send_email --from a@x --to b@y --subject "hi"` sends the text of its
standard input. PDT_EMAIL_FROM and PDT_EMAIL_TO replace a missing --from and --to.
"""

from __future__ import annotations

import argparse
import sys
import warnings
from datetime import datetime, timezone
from pathlib import Path

from pdt import config, email_alert, email_legacy, lifecycle
from pdt.utils.log import die, log

EVENT = email_alert.SEND_EMAIL
EXIT_CONFIG = 1
EXIT_EMAIL = 3


def _app() -> dict:
    """The running app, or the project's alerts alone when no app runs or its config does
    not load."""
    try:
        name = config.current_app()
        if name is not None:
            return config.merged_app(name)
    except config.ConfigError:
        pass
    return {"name": None, "alerts": lifecycle.alerts_for(None), "env": {}, "platform": {}}


def _method(app: dict) -> str:
    entry = email_legacy.entry_for(app["alerts"])
    if entry is not None:
        return entry["method"]
    problems = email_legacy.problems(app)
    if problems:
        die(EXIT_CONFIG, "invalid email configuration", problems="; ".join(problems))
    methods = email_legacy.configured(app)
    return methods[0] if methods else "stdout"


def pick_transport(env_file: Path | None = None) -> str:
    warnings.warn("pdt.utils.send_email.pick_transport is deprecated; send an alert with "
                  "pdt.utils.alerts.send", DeprecationWarning, stacklevel=2)
    return _method(_app())


def send_email(from_addr: str, to_addrs, subject: str, body: str, html: str = "") -> str:
    warnings.warn("pdt.utils.send_email.send_email is deprecated; add an email entry with pdt "
                  "alerts setup, and send an alert with pdt.utils.alerts.send",
                  DeprecationWarning, stacklevel=2)
    app = _app()
    method = _method(app)
    to = email_alert.addresses(to_addrs)
    if email_legacy.entry_for(app["alerts"]) is not None:
        params = {"project": config.find_project().name, "text": body if body.strip() else subject,
                  "subject": subject}
        if app["name"] is not None:
            params["app"] = app["name"]
        if app["platform"].get("provider"):
            params["provider"] = app["platform"]["provider"]
        lifecycle.dispatch(lifecycle.Event(
            EVENT, datetime.now(timezone.utc), params,
            {"email": {"subject": subject, "html": html, "to": to}}))
        lifecycle.flush()
        return method
    if method == "stdout":
        if email_legacy.env("PDT_SMTP_HOST"):
            log("warning", "email printed, not sent: the PDT_SMTP_ values are for the alerts "
                           "entry; add email:send to the events of that entry to send it")
        print(body, flush=True)
        return method
    if from_addr.strip() == "":
        die(EXIT_CONFIG, "email from-address is empty")
    if not to:
        die(EXIT_CONFIG, "email to-address is empty")
    try:
        email_legacy.send(method, from_addr, to, subject, body, html)
    except email_legacy.SettingsError as e:
        die(EXIT_CONFIG, "email not sent", method=method, error=str(e))
    except email_alert.SomeRefused as e:
        log("warning", "email not sent to every address", error=str(e))
    except RuntimeError as e:
        for line in email_legacy.refusal_help(method, str(e)):
            log("error", line)
        die(EXIT_EMAIL, "email not sent", method=method, error=str(e))
    return method


def main() -> int:
    folder = config.running_app_dir()
    config.load_env(folder)
    parser = argparse.ArgumentParser(description="Send a plain-text email.")
    parser.add_argument("--from", dest="from_addr", default=email_legacy.env("PDT_EMAIL_FROM"))
    parser.add_argument("--to", dest="to_addrs", default=email_legacy.env("PDT_EMAIL_TO"))
    parser.add_argument("--subject", default="Notification")
    args = parser.parse_args()
    app = _app()
    if email_legacy.entry_for(app["alerts"]) is None and _method(app) != "stdout":
        try:
            email_legacy.renew(app, folder)
        except email_legacy.SettingsError as e:
            die(EXIT_CONFIG, "email not sent", error=str(e))
    used = send_email(args.from_addr, args.to_addrs, args.subject, sys.stdin.read())
    if used == "stdout":
        log("info", "email not configured; printed to stdout")
    else:
        log("info", "alert sent", transport=used, to=email_alert.addresses(args.to_addrs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
