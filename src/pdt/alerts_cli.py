"""`pdt alerts setup` and `pdt alerts test`.

`deploy` calls `offer` before a deploy of an app with no `alerts:` key in
the project's pdt.yml or the app's own pdt.yml, when a person can answer. pdt offers it once per
computer: `alerts_offered` in .pdt/state records it, and `setup` sets it too.

A Slack entry connects in one of two ways. With the pdt Slack app (CLIENT_ID and
CONNECT_URL set), the browser opens Slack's own "Add to Slack" page, the user
picks a channel and clicks Allow, Slack sends its code to CONNECT_URL, which
sends the browser on to a server on 127.0.0.1 here with that code, and pdt
trades the code at CONNECT_URL for the webhook URL and its channel. CONNECT_URL
holds the app's client secret, so it is a server and not this program. Without
it, the user pastes a webhook URL, and pdt can open Slack with a filled-in app
manifest that makes one.

An Email entry asks for the recipients, the method (EMAIL_METHODS), the sender
address, and the values of the method, which go to the project's .env. The
Microsoft 365 method asks for no value: pdt.email_setup makes the app
registration, the certificate, and the permission after one sign-in. The Azure
Communication Services method asks for no value either: pdt.email_setup makes the
Azure email resources after one sign-in, and an empty sender address means an
Azure address.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Callable

from dotenv import set_key

from pdt import (alert_message, config, console, email_alert, email_setup, lifecycle, slack,
                 teams)
from pdt.config import can_prompt
from pdt.utils.env_secret import private_file

OFFERED = "alerts_offered"
# The pdt Slack app. Both stay empty until the app and its CONNECT_URL server exist;
# until then setup asks for a webhook URL.
CLIENT_ID = ""
CONNECT_URL = ""
CONNECT_SECONDS = 300
MANIFEST = {
    "display_information": {"name": "pdt alerts",
                            "description": "Posts the deploys and runs of pdt jobs.",
                            "background_color": "#1D9BD1"},
    "features": {"bot_user": {"display_name": "pdt-alerts"}},
    "oauth_config": {"scopes": {"bot": ["incoming-webhook"]}},
    "settings": {"incoming_webhooks": {"incoming_webhooks_enabled": True}},
}


@dataclass(frozen=True)
class Setup:
    label: str
    events: tuple[str, ...]
    # The entry's own keys and its .env values, or None when the user gave up.
    configure: Callable[[], tuple[dict, dict[str, str]] | None]
    test: Callable[[dict, str], None] | None
    describe: Callable[[dict], str]


def checkboxes(question: str, options: list[tuple[str, str]], chosen) -> list[str]:
    """The values of `options` the user leaves on. In a menu, Space turns one on or off and
    Enter accepts. Without a menu, each number typed turns one on or off, and an empty
    answer accepts the list as shown."""
    on = set(chosen)
    if console.can_menu():
        console.heading(question)
        marks = console.choose_many([label for _, label in options],
                                    [value in on for value, _ in options])
        return [value for (value, _), mark in zip(options, marks) if mark]
    while True:
        console.heading(question)
        for number, (value, label) in enumerate(options, 1):
            console.choice(number, f"[{'x' if value in on else ' '}] {label}")
        answer = console.ask("Type numbers to turn them on or off, or press Enter to go on")
        if answer == "":
            return [value for value, _ in options if value in on]
        numbers = answer.replace(",", " ").split()
        if not all(n.isdigit() and 1 <= int(n) <= len(options) for n in numbers):
            console.warn(f"Type numbers from 1 to {len(options)}, separated by spaces.")
            continue
        for n in numbers:
            on ^= {options[int(n) - 1][0]}


def slack_configure() -> tuple[dict, dict[str, str]] | None:
    found = connect_slack() if CLIENT_ID and CONNECT_URL else None
    if found is not None:
        url, channel = found
        keys = {"webhook": slack.webhook_id(url), "name": "#" + channel.lstrip("#")}
    else:
        url = paste_webhook()
        if url is None:
            return None
        keys = {"webhook": slack.webhook_id(url)}
    return keys, {slack.secret_name(keys): url}


def connect_slack() -> tuple[str, str] | None:
    """The webhook URL and channel from Slack's "Add to Slack" page, or None."""
    nonce = secrets.token_urlsafe(16)
    answer: dict[str, str] = {}
    answered = threading.Event()

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):
            query = {key: values[0] for key, values in
                     urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).items()}
            if query.get("state") != nonce:
                self.send_error(404)
                return
            answer.update(query)
            text = ("Slack is connected. You can close this tab." if "code" in query else
                    "Slack did not connect. Go back to the terminal.")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(text.encode())
            answered.set()

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Callback)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    authorize = "https://slack.com/oauth/v2/authorize?" + urllib.parse.urlencode({
        "client_id": CLIENT_ID, "scope": "incoming-webhook", "redirect_uri": CONNECT_URL,
        "state": f"{server.server_port}.{nonce}"})
    console.say("pdt opens Slack in your browser. Pick the channel for alerts, then click "
                "Allow.")
    console.command(authorize, "open this if no browser opens")
    try:
        webbrowser.open(authorize)
        with console.waiting("waiting: Slack"):
            answered.wait(CONNECT_SECONDS)
    finally:
        server.shutdown()
        server.server_close()
    if "code" not in answer:
        console.warn(f"Slack did not connect ({console.escape(answer.get('error', 'no answer'))}).")
        return None
    request = urllib.request.Request(
        CONNECT_URL, data=json.dumps({"code": answer["code"]}).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=alert_message.TIMEOUT_SECONDS) as response:
            webhook = json.loads(response.read())
    except (urllib.error.URLError, ValueError) as e:
        console.warn(f"pdt could not get the webhook from Slack: {console.escape(str(e))}")
        return None
    if not str(webhook.get("url", "")).startswith(("https://", "http://")):
        console.warn(f"Slack did not give a webhook: {console.escape(str(webhook.get('error')))}")
        return None
    return webhook["url"], str(webhook.get("channel") or "slack").lstrip("#")


def paste_webhook() -> str | None:
    console.say("pdt posts to Slack through a webhook: a secret link that posts into one "
                "channel.")
    url = console.ask("Paste a webhook URL, or press Enter to make one in your browser")
    if url == "":
        create = ("https://api.slack.com/apps?new_app=1&manifest_json="
                  + urllib.parse.quote(json.dumps(MANIFEST)))
        webbrowser.open(create)
        console.command(create, "open this if no browser opens")
        console.bullet("1. Pick your workspace, click Next, then click Create.")
        console.bullet("2. Click Install to Workspace, pick the channel for alerts, and click "
                       "Allow.")
        console.bullet("3. Click Incoming Webhooks on the left, and copy the webhook URL at the "
                       "bottom.")
        url = console.ask("Paste the webhook URL")
    return paste(url, "Slack webhook", lambda host: host in slack.WEBHOOK_HOSTS,
                 "https://hooks.slack.com/services/")


def paste(url: str, noun: str, known, starts: str) -> str | None:
    link = noun.rpartition(" ")[2]
    while True:
        if url == "":
            return None
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme in ("http", "https") and parsed.hostname:
            if known(parsed.hostname) or console.confirm(
                    f"{url} is not a {console.escape(noun)} address. Use it anyway?"):
                return url
        else:
            console.warn(f"A {console.escape(noun)} URL starts with {console.escape(starts)}. "
                         "Press Enter to stop.")
        url = console.ask(f"Paste the {console.escape(link)} URL")


def slack_test(entry: dict, project: str) -> None:
    slack.send(entry, slack.ready_message(project, entry))


def teams_configure() -> tuple[dict, dict[str, str]] | None:
    console.say("pdt posts to Microsoft Teams through a workflow: a secret link that posts into "
                "one channel.")
    url = console.ask("Paste the workflow URL, or press Enter to see how to make one")
    if url == "":
        console.bullet("1. In Teams, go to the channel for alerts, select More options (...) "
                       "next to its name, then select Workflows.")
        console.bullet("2. Pick the template Send webhook alerts to a channel.")
        console.bullet("3. Check the team and channel, then select Save.")
        console.bullet("4. Copy the webhook link that Teams shows.")
        url = console.ask("Paste the workflow URL")
    url = paste(url, "Teams workflow", lambda host: host.endswith(teams.WEBHOOK_HOST),
                f"https:// and ends in {teams.WEBHOOK_HOST}")
    if url is None:
        return None
    keys = {"webhook": teams.webhook_id(url)}
    return keys, {teams.secret_name(keys): url}


def teams_test(entry: dict, project: str) -> None:
    teams.send(entry, teams.ready_message(project, entry))


# method: (the label of the choice, then each env var as (name, question, typed hidden)).
# The user may leave the answer for a name in email_alert.optional empty.
EMAIL_METHODS = {
    "azure-communication-services": (
        "Azure Communication Services: no mailbox needed; pdt creates the Azure email service",
        ()),
    "microsoft-365": ("Microsoft 365: sign in once, and pdt does the setup", ()),
    "smtp": ("SMTP server: the mail server of your organization or mail service", (
        ("PDT_SMTP_HOST", "SMTP server name, for example smtp.example.com", False),
        ("PDT_SMTP_PORT", "Port, or press Enter for 587", False),
        ("PDT_SMTP_USER", "User name", False),
        ("PDT_SMTP_PASSWORD", "Password", True))),
    "resend": ("Resend", (("PDT_RESEND_API_KEY", "Resend API key", True),)),
}


def email_configure() -> tuple[dict, dict[str, str]] | None:
    to = email_alert.addresses(console.ask(
        "Who gets the alerts? Type one or more email addresses, separated by commas"))
    if not to:
        return None
    methods = list(EMAIL_METHODS)
    console.heading("How should pdt send the email?")
    if console.can_menu():
        answer = str(console.choose_one([EMAIL_METHODS[method][0] for method in methods]) + 1)
    else:
        for number, method in enumerate(methods, 1):
            console.choice(number, EMAIL_METHODS[method][0])
        while True:
            answer = console.ask("Which one?", "1") or "1"
            if answer.isdigit() and 1 <= int(answer) <= len(methods):
                break
            console.say(f"Please answer a number from 1 to {console.value(len(methods))}.")
    method = methods[int(answer) - 1]
    if method == "azure-communication-services":
        sender = console.ask("Which address should the email come from? Press Enter to use an "
                             "Azure address with no setup, or type an address of your own "
                             "domain")
    else:
        sender = console.ask("Which address should the email come from?")
        if sender == "":
            return None
    values: dict[str, str] = {}
    if method in ("azure-communication-services", "microsoft-365"):
        if method == "azure-communication-services":
            found = email_setup.azure_communication_services(sender)
        else:
            found = email_setup.microsoft_365(config.find_project(), sender)
        if found is None:
            return None
        sender, env = found
        values = {name: value for name, value in env.items()
                  if alert_message.secret_value(name) != value}
    for name, question, hidden in EMAIL_METHODS[method][1]:
        saved = alert_message.secret_value(name)
        if hidden and saved:
            answer = console.secret(f"{question} (press Enter to keep the saved one): ")
        elif hidden:
            answer = console.secret(f"{question}: ")
        else:
            answer = console.ask(question, saved)
        if answer != "":
            values[name] = answer
        elif not saved and name not in email_alert.METHODS[method][1]:
            return None
    return {"method": method, "from": sender, "to": to}, values


SETUPS = {
    "slack": Setup("Slack: a message in a Slack channel",
                   (lifecycle.APP_DEPLOY_COMPLETED, lifecycle.APP_DEPLOY_FAILED,
                    lifecycle.JOB_RUN_FAILED),
                   slack_configure, slack_test, lambda entry: f"Slack {slack.label(entry)}"),
    "teams": Setup("Microsoft Teams: a message in a Teams channel",
                   (lifecycle.APP_DEPLOY_COMPLETED, lifecycle.APP_DEPLOY_FAILED,
                    lifecycle.JOB_RUN_FAILED),
                   teams_configure, teams_test, lambda entry: f"Teams {teams.label(entry)}"),
    "email": Setup("Email: a message to one or more addresses",
                   (lifecycle.APP_DEPLOY_COMPLETED, lifecycle.APP_DEPLOY_FAILED,
                    lifecycle.JOB_RUN_FAILED),
                   email_configure, email_setup.send_test,
                   lambda entry: f"email address {email_alert.label(entry)}"),
    "console": Setup("Console: a line in the output of pdt and of each run", lifecycle.EVENTS,
                     lambda: ({}, {}), None, lambda entry: "console"),
}


@dataclass(frozen=True)
class Current:
    index: int
    events: list[str]


def first_valid_not_unhandled(alerts: list) -> dict[str, Current]:
    found = {}
    for index, alert in enumerate(alerts):
        try:
            parsed = lifecycle.parse_entry(alert, config.PROJECT_FILE)
        except config.ConfigError:
            continue
        if (parsed["type"] in SETUPS and parsed["type"] not in found
                and lifecycle.UNHANDLED not in parsed["events"] + parsed["exclude-events"]):
            found[parsed["type"]] = Current(index, [event for event in lifecycle.EVENTS
                                                    if lifecycle.receives(parsed, event)])
    return found


# A value that python-dotenv reads back unchanged with no quotes around it.
PLAIN_ENV_VALUE = re.compile(r"[^\s#'\"\\]*")


def env_value(value: str) -> str:
    """`value` as the text after NAME= in a .env file, so that python-dotenv reads back
    exactly `value`. python-dotenv always replaces `${NAME}`, with or without quotes."""
    if "${" in value:
        raise config.ConfigError(
            "a .env file cannot hold a value with ${ in it, because pdt reads ${NAME} there as "
            "the value of another variable")
    if PLAIN_ENV_VALUE.fullmatch(value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def save(project, alerts: list, old: dict | None, new: dict | None,
         values: dict[str, str]) -> list:
    """Write one type's .env values, then put `new` in the place of `old` in pdt.yml (no
    `old` adds `new`, no `new` removes `old`), and say what changed. The .env values go
    first, so a stop between the two writes never leaves an entry without its webhook."""
    if values:
        env_file = project / ".env"
        written = {key: env_value(value) for key, value in values.items()}
        private_file(env_file)
        for key, value in values.items():
            set_key(env_file, key, written[key], quote_mode="never")
            os.environ[key] = value
        names = ", ".join(map(console.value, values))
        console.done(f"saved  {names} in {console.value(config.shown_path(env_file))}")
    if new is old:
        if new is not None:
            console.say(f"The {console.value(SETUPS[new['type']].describe(new))} entry stays "
                        "as it is.")
        return alerts
    if old is None:
        alerts = alerts + [new]
    elif new is None:
        alerts = [alert for alert in alerts if alert is not old]
    else:
        alerts = [new if alert is old else alert for alert in alerts]
    path = config.save_root_alerts(alerts)
    if new is None:
        console.done(f"removed the {console.value(SETUPS[old['type']].describe(old))}"
                     f" entry from {console.value('alerts:')} in "
                     f"{console.value(config.shown_path(path))}")
    else:
        console.done(f"saved  the {console.value(SETUPS[new['type']].describe(new))} entry "
                     f"under {console.value('alerts:')} in "
                     f"{console.value(config.shown_path(path))}")
    return alerts


def setup() -> int:
    """Take each chosen type in turn through events, connect, save, and test. The entries
    of types the user unchecks go last, so a stop part way keeps them. An entry keeps its
    `exclude-events`, and each name in its `events` that matches none of pdt's own events
    (an app's own event), because the list of events shows only pdt's own."""
    project = config.find_project()
    if not can_prompt(None):
        console.error("pdt alerts setup asks questions; run it in a terminal")
        return 1
    with config.state_locked():
        state = config.read_state()
        state[OFFERED] = True
        config.write_state(state)
    alerts = config.load_yaml(project / config.PROJECT_FILE).get("alerts")
    current = first_valid_not_unhandled(alerts) if isinstance(alerts, list) else {}
    types = checkboxes("Where should pdt send alerts?",
                       [(name, item.label) for name, item in SETUPS.items()],
                       list(current) if isinstance(alerts, list) else list(SETUPS)[:1])
    alerts = alerts if isinstance(alerts, list) else []
    existing = {name: alerts[entry.index] for name, entry in current.items()}
    start = alerts
    code = 0
    for number, name in enumerate(types, 1):
        item = SETUPS[name]
        title = item.label.partition(":")[0]
        old = existing.get(name)
        checked = current[name].events if name in current else list(item.events)
        console.say()
        console.heading(console.escape(f"{title} ({number} of {len(types)})"))
        events = checkboxes(f"Which events should go to {title}?",
                            [(event, f"{alert_message.event_words(event)} ({event})")
                             for event in lifecycle.EVENTS],
                            checked)
        custom = [event for event in (old or {}).get("events", [])
                  if event != lifecycle.ALL
                  and not any(lifecycle.matches(event, own) for own in lifecycle.EVENTS)]
        if not events and not custom:
            console.say(f"No events chosen, so {console.escape(title)} gets no alerts until "
                        f"you add events to its entry in {console.value(config.PROJECT_FILE)}.")
        keys = {key: old[key] for key in sorted(lifecycle.TRANSPORTS[name].keys)
                if key in (old or {})}
        values: dict[str, str] = {}
        if not keys or console.confirm(f"Replace {item.describe(old)} with a new one?"):
            found = item.configure()
            if found is None:
                console.note(f"{console.value(name)} is not set up. Run "
                             f"{console.value('pdt alerts setup')} to try again.")
                code = 1
                continue
            keys, values = found
        same = old is not None and events == checked and all(
            old.get(key) == value for key, value in keys.items())
        entry = old if same else {"type": name, **keys, "events": (
            [lifecycle.ALL] if events == list(lifecycle.EVENTS) else events + custom)}
        if not same and "exclude-events" in (old or {}):
            entry["exclude-events"] = old["exclude-events"]
        alerts = save(project, alerts, old, entry, values)
        if item.test is None:
            continue
        if not console.confirm(f"Send a test message to {item.describe(entry)} now?"):
            console.say(f"Send one later with {console.value('pdt alerts test')}.")
            continue
        console.status(f"Sending a test message to {console.escape(item.describe(entry))}...")
        try:
            item.test(entry, project.name)
            console.done("sent.")
        except Exception as e:
            console.failed(f"not sent: {console.escape(str(e))}")
            code = 1
    gone = [name for name in current if name not in types]
    if gone:
        console.say()
    for name in gone:
        alerts = save(project, alerts, existing[name], None, {})
    console.say()
    if not types and not gone:
        console.say(f"{console.value('alerts:')} stays as it is.")
    if alerts is not start:
        for app in own_alerts_apps():
            console.note(f"{console.value(app)} sets its own {console.value('alerts:')}, so it "
                         "does not use these entries.")
    console.next_steps([
        ("pdt alerts test", "send a test message"),
        ("pdt deploy <app>", "send the new alerts settings to a deployed app"),
    ])
    return code


def own_alerts_apps() -> list[str]:
    """The apps whose apps: entry in the project's pdt.yml or own pdt.yml sets alerts:, so the top-level one
    does not reach them."""
    root_cfg = config.load_yaml(config.find_project() / config.PROJECT_FILE)
    return [app for app in config.app_folders()
            if "alerts" in config.root_app_entry(root_cfg, app)
            or "alerts" in config.load_yaml(config.app_file(config.find_project() / app))]


def entries() -> list[dict]:
    found = lifecycle.alerts_for(None)
    for app in config.app_folders():
        try:
            found += config.merged_app(app)["alerts"]
        except config.ConfigError:
            continue
    unique = {repr(sorted(entry.items())): entry for entry in found
              if entry["type"] in SETUPS and SETUPS[entry["type"]].test}
    return list(unique.values())


def test() -> int:
    project = config.find_project()
    found = entries()
    if not found:
        console.say("No alerts are set up yet.")
        console.command("pdt alerts setup", "choose where alerts go")
        return 1
    code = 0
    for entry in found:
        item = SETUPS[entry["type"]]
        try:
            item.test(entry, project.name)
            console.done(f"Sent the test message to {console.escape(item.describe(entry))}.")
        except Exception as e:
            console.failed(f"{console.escape(item.describe(entry))}: not sent: "
                           f"{console.escape(str(e))}")
            code = 1
    return code


def offer(app_name: str, assume_yes: bool) -> None:
    """Before a deploy, ask once per computer to set up alerts when the project has none."""
    if assume_yes or not can_prompt(None) or config.read_state().get(OFFERED):
        return
    root_cfg = config.load_yaml(config.find_project() / config.PROJECT_FILE)
    if "alerts" in root_cfg or app_name in own_alerts_apps():
        return
    console.say()
    console.say(f"pdt can post to Slack or Microsoft Teams, or send an email, when "
                f"{console.value(app_name)} deploys, or when a run fails.")
    try:
        answer = console.confirm("Set up alerts now?")
    except EOFError:
        answer = False
    if answer:
        setup()
        console.say()
        return
    with config.state_locked():
        state = config.read_state()
        state[OFFERED] = True
        config.write_state(state)
    console.say(f"Set them up later with {console.value('pdt alerts setup')}.")
