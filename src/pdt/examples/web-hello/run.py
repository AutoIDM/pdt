#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pdt-cli[apps]==PDT_VERSION"]
# ///
"""Sample web app. Use as a template to create your own.

It serves at the port in PDT_PORT. Identity-Aware Proxy signs each visitor in
and sends their email in a header; `pdt.utils.auth.current_user` reads it. A
local `pdt run` has no sign-in, so the greeting says "visitor".
`with_account` adds the visitor's email and a Sign out link to the page.
"""

from __future__ import annotations

import html
import os
import signal
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pdt.utils.auth import current_user, with_account
from pdt.utils.log import log


# `with_account` replaces <!-- pdt:account --> with the visitor's email and a
# Sign out link. It runs on this template first; the data goes in after it.
PAGE = """<!doctype html>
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
main { padding: 16px; }
</style>
</head>
<body>
<header><h1>Hello</h1><!-- pdt:account --></header>
<main><p>Hello, <!-- who -->!</p></main>
</body>
</html>
"""


def stop(_signum, _frame) -> None:
    raise KeyboardInterrupt


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/healthz":
            return self.reply("ok")
        who = current_user(self.headers) or "visitor"
        log("info", "page served", path=self.path, user=who)
        page = with_account(PAGE, self.headers)
        self.reply(page.replace(b"<!-- who -->", html.escape(who).encode()), "text/html")

    def reply(self, body: str | bytes, kind: str = "text/plain") -> None:
        body = body.encode() if isinstance(body, str) else body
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
    port = int(os.environ["PDT_PORT"])
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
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
