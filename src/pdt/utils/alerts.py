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
each keyword field, and an Open button for `link`. `send` returns when each
entry has the alert, or after the wait of lifecycle.flush.

`options` holds settings for one alerts type, which no other type reads or shows:

    options={"email": {"subject": "Reports over the limit", "html": "<p>...</p>",
                       "to": ["lead@example.com"]}}

`to`, one address or a list, replaces the `to` of each email entry that gets the
alert. A setting that is left out keeps its default. An unknown section or
setting raises ValueError.

`pdt alert NAME TEXT [--link URL] [--field NAME=VALUE] [--option TYPE.NAME=VALUE]`
does the same for a program in any language.
"""

from __future__ import annotations

from datetime import datetime, timezone

from pdt import config, lifecycle


def send(name: str, text: str, link: str | None = None,
         options: dict[str, dict] | None = None, **fields: object) -> None:
    options = {} if options is None else options
    problem = lifecycle.custom_event_problem(name) or lifecycle.options_problem(options)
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
    if link:
        params["url"] = link
    lifecycle.dispatch(lifecycle.Event(name, datetime.now(timezone.utc), params, options))
    lifecycle.flush()
