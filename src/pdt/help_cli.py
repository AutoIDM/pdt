"""`pdt help`: open the AutoIDM help page in the browser.

The page offers a call, the Discord, and a message form. The URL carries
the pdt version and the operating system, so the page can ask the user to
include them in a message.
"""

from __future__ import annotations

import platform
import sys
import webbrowser
from urllib.parse import urlencode

from pdt import __version__, console

HELP_PAGE = "https://www.autoidm.com/help"


def system_name() -> str:
    if sys.platform == "darwin":
        return f"macOS {platform.mac_ver()[0]}"
    return f"{platform.system()} {platform.release()}"


def url() -> str:
    query = {"utm_source": "pdt_cli", "utm_medium": "referral", "utm_campaign": "pdt",
             "version": __version__, "os": system_name()}
    return f"{HELP_PAGE}?{urlencode(query)}"


def main() -> int:
    target = url()
    if webbrowser.open(target):
        console.done(f"Opened {console.value(target)} in your browser.")
    else:
        console.field("Open this in your browser", target)
    return 0
