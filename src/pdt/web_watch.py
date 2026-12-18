"""`pdt run` of a web app: wait until it answers, then open it in the browser.

The deployed app must listen on all interfaces (0.0.0.0) at PDT_PORT, because the
platform reaches the container from outside it. An app that listens on 127.0.0.1
works on this computer and then fails its deploy, so `pdt run` checks for that too:
when the app answers on 127.0.0.1 but not on this computer's network address, it
listens on the loopback address only. An app in a container that listens on
127.0.0.1 never answers through Docker's published port, so it shows as an app
that did not answer at all.
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser

from pdt import console
from pdt import web_app

# How long `pdt run` waits for the first answer: the same limit as a deployed app's startup check.
START_WAIT = 90.0
POLL = 0.5


def answers(url: str) -> bool:
    """Whether an HTTP server answered the URL, with any status."""
    try:
        with urllib.request.urlopen(url, timeout=2):
            return True
    except urllib.error.HTTPError:
        return True
    except (OSError, ValueError):
        return False


def network_address() -> str:
    """This computer's address on its network, or "" with no network. Connecting a UDP socket
    sends nothing; it only picks the interface."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
        except OSError:
            return ""
    return "" if address.startswith("127.") else address


def listens_on_all_interfaces(port: int) -> bool | None:
    """False when nothing accepts a connection on the network address, None with no network."""
    address = network_address()
    if address == "":
        return None
    try:
        with socket.create_connection((address, port), timeout=2):
            return True
    except OSError:
        return False


def can_open_browser() -> bool:
    return console.isatty(sys.stdout) and os.environ.get("CI", "").strip() == ""


def watch(app: dict, local_url: str, container: bool, app_url: str = "") -> threading.Thread:
    """Start a thread that reports when the app answers, and opens local_url once it does.
    app_url is where the app itself answers when pdt's sign-in stands in front of it at
    local_url; the app then listens on 127.0.0.1 on purpose (PDT_HOST)."""
    port = web_app.port(app)
    health = (app_url or local_url).rstrip("/") + web_app.health_path(app)

    def run() -> None:
        deadline = time.monotonic() + START_WAIT
        while time.monotonic() < deadline:
            if answers(health):
                break
            time.sleep(POLL)
        else:
            if app_url and not container:
                console.warn(f"nothing answered {console.value(health)} within "
                             f"{console.value(f'{START_WAIT:.0f}')} s; the app must listen on "
                             f"{console.value(web_app.ENV_HOST)} at "
                             f"{console.value(web_app.ENV_PORT)}")
            else:
                console.warn(f"nothing answered {console.value(health)} within "
                             f"{console.value(f'{START_WAIT:.0f}')} s; the app must listen on "
                             f"{console.value(f'0.0.0.0:{port}')} "
                             f"({console.value(web_app.ENV_PORT)})")
            return
        if not container and not app_url and listens_on_all_interfaces(port) is False:
            console.warn(f"the app listens on {console.value('127.0.0.1')} only; it must "
                         f"listen on {console.value('0.0.0.0')} to deploy")
        console.done(f"{console.value(app['name'])} answers at {console.value(local_url)}")
        if can_open_browser():
            webbrowser.open(local_url)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread
