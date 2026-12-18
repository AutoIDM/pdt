"""`pdt help`: open the AutoIDM help page in the browser.

The page offers a call, the Discord, and a message form.
"""

from __future__ import annotations

import webbrowser

from pdt import console

HELP_URL = "https://www.autoidm.com/help?utm_source=pdt_cli&utm_medium=referral&utm_campaign=pdt"


def main() -> int:
    if webbrowser.open(HELP_URL):
        console.done(f"Opened {console.value(HELP_URL)} in your browser.")
    else:
        console.field("Open this in your browser", HELP_URL)
    return 0
