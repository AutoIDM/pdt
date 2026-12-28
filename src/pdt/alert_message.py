"""What every alerts type says: the content of a lifecycle event, before a transport lays it out.

`event_message` and `ready_message` build a Message: a title, a tone, an optional note,
body text, labelled fields, an "Open" link, and a footer. pdt.slack turns a Message into
Block Kit, pdt.teams turns it into an Adaptive Card, and pdt.email_alert turns it into an
email. The note, text, footer, and field values use one markup, `*bold*` and `code`, which
Slack shows as written and Teams converts. An event can carry four content parameters
(`CONTENT`): `title` replaces the words of the event in the title, after the app name
(`<app>: <title>`), `text` is the body text, `url` is the "Open" link, and `html` is a
body that only the email type sends. None of them, and not `to_emails`, the recipients of
the email type, becomes a field. `event_sentence` is the one line the console type prints
for an event. A Tone (`OUTCOMES`, `OTHER`, `UNHANDLED`, `READY`) holds the colour and icon
of an outcome for both types. The title also says the outcome in words, so the tone is
never the only sign of it.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

from pdt import config

TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class Tone:
    colour: str
    slack_emoji: str
    emoji: str
    style: str


@dataclass(frozen=True)
class Message:
    title: str
    summary: str
    tone: Tone
    note: str = ""
    text: str = ""
    fields: tuple[tuple[str, str], ...] = ()
    url: str = ""
    footer: str = ""


OUTCOMES = {
    "completed": Tone("#2EB67D", ":large_green_circle:", "\U0001F7E2", "good"),
    "failed": Tone("#E01E5A", ":red_circle:", "\U0001F534", "attention"),
}
OTHER = Tone("#1D9BD1", ":large_blue_circle:", "\U0001F535", "accent")
UNHANDLED = Tone("#868686", ":white_circle:", "⚪", "emphasis")
READY = Tone("#2EB67D", ":white_check_mark:", "✅", "good")
FIELDS = {"project": "Project", "app": "App", "provider": "Provider", "deployed": "Where",
          "trigger": "Trigger", "exit_code": "Exit code", "run_id": "Run id", "state": "Logs"}
CONTENT = ("title", "text", "html", "url")
HIDDEN = {*CONTENT, "to_emails"}
# Slack refuses a section text above 3000 characters.
MAX_TEXT = 2900
CLOUDS = {"aws": "AWS", "azure": "Azure", "google-cloud": "Google Cloud"}
MAX_FIELDS = 10
SENTENCES = {
    "app:deploy-started": "Deploying {app}{to}",
    "app:deploy-completed": "Deployed {app}{to}",
    "app:deploy-failed": "Deploy of {app}{to} failed",
    "app:destroy-started": "Destroying {app}{on}",
    "app:destroy-completed": "Destroyed {app}{on}",
    "app:destroy-failed": "Destroy of {app}{on} failed",
    "job:run-started": "Run of {app} started",
    "job:run-completed": "Run of {app} completed",
    "job:run-failed": "Run of {app} failed",
    "job:paused": "Paused {app}",
    "job:unpaused": "Unpaused {app}",
    "app:secrets-updated": "Updated the secrets of {app}{on}: {count} changed",
}


def env_name(prefix: str, key: str) -> str:
    return prefix + re.sub(r"[^A-Z0-9]+", "_", key.lstrip("#").upper()).strip("_")


def url_id(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:8].upper()


def event_words(name: str) -> str:
    words = name.partition(":")[2] or name
    return words.replace("-", " ").replace("_", " ").capitalize()


def event_label(name: str) -> str:
    if name == "all":
        return "all events"
    return name if any(c in name for c in "*?[") else event_words(name)


def event_message(event, unhandled: bool = False) -> Message:
    params = event.params
    tone = UNHANDLED if unhandled else OUTCOMES.get(event.name.rsplit("-", 1)[-1], OTHER)
    words = event_words(event.name)
    title = f"{words}: {params['app']}" if "app" in params else words
    if params.get("title"):
        title = f"{params['app']}: {params['title']}" if "app" in params else str(params["title"])
    text = str(params.get("text") or "")
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + "..."
    keys = [key for key in FIELDS if key in params and (key != "state" or params.get("deployed"))]
    keys += [key for key in params if key not in FIELDS and key not in HIDDEN]
    fields = []
    for key in keys[:MAX_FIELDS]:
        shown = str(params[key])
        if key == "deployed":
            cloud = CLOUDS.get(str(params.get("provider"))) if params[key] else None
            shown = (f"Cloud run on {cloud}" if cloud else
                     f"{'Deployed' if params[key] else 'Local'} run on {socket.gethostname()}")
        elif key == "state":
            shown = f"`pdt logs {params.get('app')} --id {params.get('run_id')}`"
        elif key == "trigger":
            shown = shown.capitalize()
        fields.append((FIELDS.get(key, event_words(key)), shown))
    return Message(
        title=title,
        summary=f"{title} ({params['project']})" if "project" in params else title,
        tone=tone,
        note=(f"*Unhandled event.* No alerts entry lists `{event.name}`, so it came here "
              "through `unhandled`." if unhandled else ""),
        text=text,
        fields=tuple(fields),
        url=str(params["url"]) if "url" in params else "",
        footer=f"`{event.name}` at {event.at:%Y-%m-%d %H:%M} UTC, sent by pdt")


def event_sentence(event) -> str:
    """One event as the console says it, such as `Run of hello-world failed (interrupted, exit code 130)`.
    An event that SENTENCES does not name, or one without an `app`, says the title of
    event_message on one line, then its `text` when the event has no `title` of its own."""
    params = event.params
    if event.name not in SENTENCES or "app" not in params:
        title = " ".join(event_message(event).title.split())
        return f"{title}: {params['text']}" if params.get("text") and not params.get("title") else title
    provider = str(params.get("provider"))
    place = CLOUDS.get(provider) or ("this computer" if provider == "windows" else "")
    sentence = SENTENCES[event.name].format(
        app=params["app"], to=f" to {place}" if place else "",
        on=f" on {place}" if place else "", count=params.get("count"))
    details = [str(params["reason"])] if "reason" in params else []
    if event.name == "job:run-failed" and "exit_code" in params:
        details.append(f"exit code {params['exit_code']}")
    return f"{sentence} ({', '.join(details)})" if details else sentence


def ready_message(project: str, target: str, events: list[str]) -> Message:
    names = ", ".join(map(event_label, events)) or "no events yet"
    return Message(
        title="Success, you're ready!", summary="Success, you're ready!", tone=READY,
        text=f"pdt will post here for these events of the project *{project}*: {names}.",
        footer=f"Test message to {target}, sent by `pdt alerts test`")


def secret_value(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if value:
        return value
    try:
        value = str(json.loads(os.environ.get("PDT_ENV_JSON") or "{}").get(name) or "")
    except (ValueError, AttributeError):
        value = ""
    if value.strip():
        return value.strip()
    starts = [Path.cwd()]
    try:
        starts.append(config.find_project())
    except config.ConfigError:
        pass
    for start in starts:
        for path in config.find_env_files(start):
            value = (dotenv_values(path, encoding="utf-8-sig").get(name) or "").strip()
            if value:
                return value
    return ""


def post(url: str, payload: dict, service: str, headers: dict | None = None,
         timeout: float = TIMEOUT_SECONDS) -> str:
    try:
        request = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                         headers={"Content-Type": "application/json",
                                                  **(headers or {})})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode(errors="replace").strip()
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace").strip()
        raise RuntimeError(f"{service} answered HTTP {e.code}: {body or e.reason}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"{service} could not be reached: {e.reason}") from None
    except (ValueError, http.client.InvalidURL):
        raise RuntimeError(f"the {service} webhook URL is not a valid web address; run "
                           "pdt alerts setup to connect it again") from None
