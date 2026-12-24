"""Send an alert of the app's own through the app's `alerts:` list.

Used as a library (`from pdt.utils import alerts`):

    alerts.send("reports:over-limit", "Two reports are over the limit",
                link="https://example.com/reports", total="$1,250.00")

The name is `<group>:<name>` in lowercase letters, digits, and hyphens. The
groups `app` and `job` hold pdt's own events, so a name in them raises
ValueError. An empty or blank text also raises ValueError, so a run that
found nothing to say sends nothing. Each `alerts:` entry whose `events`
selects the name, by the exact name, a pattern such as `reports:*`, or `all`,
gets the alert; with no such entry it goes to each entry that lists
`unhandled`. The message names the app, shows the text, one labelled line for
each keyword field, and an Open button for `link`. `title` replaces the words
of the name in the message and is the subject of an email. `html` is the HTML
body of an email; Slack, Teams, and the console do not show it. `to_emails`,
one address or a list, replaces the `to` of each email entry that gets the
alert, and no message shows it. `send` returns when each entry has the alert,
or after lifecycle.FLUSH_SECONDS. `pdt alert NAME TEXT [--link URL]
[--field NAME=VALUE]` does the same for a program in any language.
"""

from __future__ import annotations

from pdt import config, lifecycle


def send(name: str, text: str, link: str | None = None, title: str = "", html: str = "",
         to_emails: str | list[str] = "", **fields: object) -> None:
    problem = lifecycle.custom_event_problem(name)
    if problem:
        raise ValueError(problem)
    if not text or not text.strip():
        raise ValueError(f"the alert {name} has no text, so pdt sent nothing; give the text "
                         "that a person must read")
    app = config.current_app()
    if app is None:
        raise config.ConfigError("an alert needs an app; run it from the app's folder")
    params = {**fields, "project": config.find_project().name, "app": app, "text": text}
    try:
        provider = config.merged_app(app)["platform"].get("provider")
    except config.ConfigError:
        provider = None
    if provider:
        params["provider"] = provider
    params.update({key: value for key, value in
                   {"url": link, "title": title, "html": html,
                    "to_emails": to_emails}.items() if value})
    lifecycle.emit(name, **params)
    lifecycle.flush()
