#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pdt-cli[apps]==PDT_VERSION"]
# ///
"""Sample web app. Use as a template to create your own.

It serves at the port in PDT_PORT. The sign-in of the platform signs each visitor in
and sends their email in a header; `pdt.utils.auth.current_user` reads it. The
page header shows that email and a Sign out link to `pdt.utils.auth.sign_out_url`.
A local `pdt run` has no sign-in, so the greeting says "visitor" and there is no
Sign out link. `load_env` sets the env vars that this app's pdt.yml lists.
"""

from __future__ import annotations

import html
import os
import signal
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template

from pdt.config import load_env
from pdt.utils.auth import current_user, sign_out_url
from pdt.utils.log import log


PAGE = Template("""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hello</title>
<style>
body { margin: 0; font: 15px/1.5 system-ui, sans-serif; }
header { display: flex; justify-content: space-between; align-items: center; gap: 16px;
  padding: 12px 16px; border-bottom: 1px solid #8884; }
h1 { font-size: 17px; margin: 0; }
.account { display: flex; align-items: center; gap: 12px; font-size: 13px; }
.account a { color: inherit; }
main { padding: 16px; }
</style>
</head>
<body>
<header><h1>Hello</h1><div class="account">$account</div></header>
<main><p>Hello, $who!</p></main>
</body>
</html>
""")


def account(email: str) -> str:
    """The signed-in visitor and a Sign out link, or a note on a local run."""
    if not email:
        return "<span>Local run, no sign-in</span>"
    return (f"<span>{html.escape(email)}</span>"
            f'<a href="{html.escape(sign_out_url())}">Sign out</a>')


def stop(_signum, _frame) -> None:
    raise KeyboardInterrupt


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/healthz":
            return self.reply("ok")
        email = current_user(self.headers)
        log("info", "page served", path=self.path, user=email or "visitor")
        page = PAGE.substitute(account=account(email), who=html.escape(email or "visitor"))
        self.reply(page, "text/html")

    def reply(self, text: str, kind: str = "text/plain") -> None:
        body = text.encode()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        # The page names the visitor, so no shared cache may keep it.
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        pass


def main() -> int:
    load_env(Path(__file__).resolve().parent)
    port = int(os.environ["PDT_PORT"])
    # PDT_HOST is 127.0.0.1 when `pdt run` signs visitors in in front of the app; deployed, it
    # is unset and the app listens on every interface.
    server = ThreadingHTTPServer((os.environ.get("PDT_HOST") or "0.0.0.0", port), Handler)
    signal.signal(signal.SIGTERM, stop)
    log("info", "serving", port=port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    log("info", "stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
