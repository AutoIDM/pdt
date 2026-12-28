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
from pathlib import Path

from pdt import config, email_alert, email_legacy, lifecycle
from pdt.utils import alerts
from pdt.utils.log import die, log

EVENT = email_alert.SEND_EMAIL
EXIT_CONFIG = 1
EXIT_EMAIL = 3


def _entries() -> list[dict]:
    return lifecycle.alerts_for(config.running_app_dir().name)


def _method(entries: list[dict]) -> str:
    entry = email_legacy.entry_for(entries)
    if entry is not None:
        return entry["method"]
    problems = email_legacy.problems(entries)
    if problems:
        die(EXIT_CONFIG, "invalid email configuration", problems="; ".join(problems))
    methods = email_legacy.configured(entries)
    return methods[0] if methods else "stdout"


def pick_transport(env_file: Path | None = None) -> str:
    warnings.warn("pdt.utils.send_email.pick_transport is deprecated; send an alert with "
                  "pdt.utils.alerts.send", DeprecationWarning, stacklevel=2)
    return _method(_entries())


def send_email(from_addr: str, to_addrs, subject: str, body: str, html: str = "") -> str:
    warnings.warn("pdt.utils.send_email.send_email is deprecated; add an email entry with pdt "
                  "alerts setup, and send an alert with pdt.utils.alerts.send",
                  DeprecationWarning, stacklevel=2)
    entries = _entries()
    method = _method(entries)
    to = email_alert.addresses(to_addrs)
    if email_legacy.entry_for(entries) is not None:
        try:
            # `send` refuses an alert with no text, and an old call may have an empty body.
            alerts.send(EVENT, body if body.strip() else subject, subject=subject,
                        options={"email": {"subject": subject, "html": html, "to": to}})
            return method
        except Exception as e:
            log("warning", "email not sent", error=str(e))
            return "stdout"
    if method == "stdout":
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
        die(EXIT_EMAIL, "email not sent", method=method, error=str(e))
    return method


def main() -> int:
    config.load_env(config.running_app_dir())
    parser = argparse.ArgumentParser(description="Send a plain-text email.")
    parser.add_argument("--from", dest="from_addr", default=email_legacy.env("PDT_EMAIL_FROM"))
    parser.add_argument("--to", dest="to_addrs", default=email_legacy.env("PDT_EMAIL_TO"))
    parser.add_argument("--subject", default="Notification")
    args = parser.parse_args()
    used = send_email(args.from_addr, args.to_addrs, args.subject, sys.stdin.read())
    if used == "stdout":
        log("info", "email not configured; printed to stdout")
    else:
        log("info", "alert sent", transport=used, to=email_alert.addresses(args.to_addrs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
