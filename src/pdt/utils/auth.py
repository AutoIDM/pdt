"""Who is using a web app, and the account block that names them.

Identity-Aware Proxy, the sign-in gate in front of a web app deployed to Google
Cloud, sets X-Goog-Authenticated-User-Email on every request it forwards.
`current_user` reads only that header: a visitor can send any other header,
such as X-Forwarded-Email, so no other header names the visitor. On Azure the
gate is Container Apps built-in authentication, which sets
X-MS-CLIENT-PRINCIPAL to the base64 JSON of the visitor's claims and
X-MS-CLIENT-PRINCIPAL-NAME to the visitor's name, and removes those headers
from a request that carries them. `current_user` returns the first of the
claims in SIGNIN_NAME_CLAIMS that the visitor has, and "" when the claims have
none of them. It never returns the name header, which can hold the display
name ("Bo Lee"): a display name is not unique. It never returns the `email`
claim, which Microsoft Entra does not verify. `current_user` reads the claims
header only on Azure Container Apps, which sets CONTAINER_APP_NAME in each
app, because Identity-Aware Proxy lets a visitor send them. A local `pdt run`
has no gate, so `current_user` returns "" there.

    from pdt.utils.auth import current_user
    email = current_user(self.headers)

`with_account` puts an account block into an HTML page: the visitor's email and
a Sign out link. Put ACCOUNT_MARK in the page where the block goes, for example
in the page's header; a page with no mark gets the block as a bar at the top.

    self.send(with_account(PAGE, self.headers), "text/html; charset=utf-8")

`with_account` reads the page as HTML and takes only a real comment and a real
<body> tag: a copy of the mark or of <body> in a <script>, a <style>, or an
attribute value, for example in data from a visitor, is not a place for the
block. The page holds the visitor's email, so send it with
`Cache-Control: private, no-store`.
"""

from __future__ import annotations

import base64
import html
import json
import os
from functools import lru_cache
from html.parser import HTMLParser

# The value is "accounts.google.com:<email>".
IAP_EMAIL_HEADER = "X-Goog-Authenticated-User-Email"
AZURE_APP_ENV = "CONTAINER_APP_NAME"
AZURE_CLAIMS_HEADER = "X-MS-CLIENT-PRINCIPAL"
SIGNIN_NAME_CLAIMS = ("preferred_username", "upn",
                      "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn")

# IAP ends its session for the app on this query, on any path, and sends the
# browser back to the app through Google's account chooser. The visitor signs in
# again, as the same person or another, or closes the tab.
SIGN_OUT_PATH = "/?gcp-iap-mode=CLEAR_LOGIN_COOKIE"
# On Azure, Container Apps authentication ends the session at /.auth/logout and
# then opens the app at /, which sends the visitor to the Microsoft sign-in.
AZURE_SIGN_OUT_PATH = "/.auth/logout?post_logout_redirect_uri=/"
# Where `with_account` puts the account block.
ACCOUNT_MARK = "<!-- pdt:account -->"

# The block is one round button with the visitor's initial, so it fits in a
# crowded header; a click opens a menu with the email and Sign out. It takes its
# color and font from the page around it, and the menu uses the page's
# color-scheme, so it fits a light or a dark page with no change.
ACCOUNT_STYLE = """<style>
.pdt-account { display: flex; align-items: center; justify-content: flex-end; font-size: 13px;
  line-height: 1.4; flex: none; }
.pdt-account-bar { padding: 6px 16px;
  border-bottom: 1px solid color-mix(in srgb, currentColor 12%, transparent); }
.pdt-account-menu { position: relative; }
.pdt-account-menu > summary { list-style: none; cursor: pointer; border-radius: 50%; }
.pdt-account-menu > summary::-webkit-details-marker { display: none; }
.pdt-account-avatar { display: grid; place-items: center; width: 28px; height: 28px;
  border-radius: 50%; font-size: 12px; font-weight: 600; text-transform: uppercase;
  background: color-mix(in srgb, currentColor 14%, transparent); }
.pdt-account-menu > summary:hover .pdt-account-avatar,
.pdt-account-menu[open] .pdt-account-avatar { background: color-mix(in srgb, currentColor 22%, transparent); }
.pdt-account-panel { position: absolute; right: 0; top: calc(100% + 6px); z-index: 1000;
  min-width: 220px; max-width: min(320px, calc(100vw - 32px)); padding: 12px;
  background: Canvas; color: CanvasText; border-radius: 10px;
  border: 1px solid color-mix(in srgb, CanvasText 14%, transparent);
  box-shadow: 0 6px 24px rgb(0 0 0 / .18); }
.pdt-account-label { font-size: 12px; opacity: .65; }
.pdt-account-note { margin-top: 8px; line-height: 1.35; }
.pdt-account-email { font-weight: 500; overflow-wrap: anywhere; margin-bottom: 10px; }
.pdt-account-panel a { display: block; text-align: center; color: inherit; text-decoration: none;
  padding: 6px 10px; border-radius: 6px;
  border: 1px solid color-mix(in srgb, CanvasText 18%, transparent); }
.pdt-account-panel a:hover { background: color-mix(in srgb, CanvasText 8%, transparent); }
.pdt-account-local { padding: 3px 8px; border-radius: 999px; font-size: 12px; opacity: .75;
  border: 1px dashed color-mix(in srgb, currentColor 30%, transparent); }
</style>"""
# Closes an open menu on a click outside it or on Escape. After the account
# chooser, IAP opens the app at /, so Sign out keeps the page's address (path,
# query, and #view) in sessionStorage, and the next page load puts it back
# before the app's own scripts read it, when the block comes before them.
ACCOUNT_SCRIPT = """<script>
try {
  const back = sessionStorage.getItem("pdt-account-return");
  sessionStorage.removeItem("pdt-account-return");
  const url = back && new URL(back, location.href);
  if (url && url.origin === location.origin) history.replaceState(null, "", url.pathname + url.search + url.hash);
} catch {}
for (const type of ["click", "keydown"]) document.addEventListener(type, (event) => {
  if (type === "keydown" && event.key !== "Escape") return;
  if (type === "click" && event.target.closest?.(".pdt-account-signout")) {
    try {
      sessionStorage.setItem("pdt-account-return", location.pathname + location.search + location.hash);
    } catch {}
  }
  for (const menu of document.querySelectorAll("details.pdt-account-menu[open]"))
    if (type === "keydown" || !menu.contains(event.target)) menu.open = false;
});
</script>"""


class _Places(HTMLParser):
    """Finds the first ACCOUNT_MARK comment and the first <body> tag of a page.

    HTMLParser reads the inside of <script> and <style> as text, as a browser
    does, so a mark or a <body> there is not a comment or a tag.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.mark: tuple[int, int] | None = None
        self.body: tuple[tuple[int, int], int] | None = None

    def handle_comment(self, data: str) -> None:
        if self.mark is None and f"<!--{data}-->" == ACCOUNT_MARK:
            self.mark = self.getpos()

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "body" and self.body is None:
            self.body = (self.getpos(), len(self.get_starttag_text() or ""))

    handle_startendtag = handle_starttag


@lru_cache(maxsize=8)
def _place(text: str) -> tuple[int, int, bool]:
    """Where the block goes: (start, end) of the text it replaces, and whether
    it goes at the mark. (0, 0, False) when the page has neither."""
    parser = _Places()
    parser.feed(text)
    parser.close()
    starts = [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n"]

    def offset(pos: tuple[int, int]) -> int:
        return starts[pos[0] - 1] + pos[1]

    if parser.mark is not None:
        start = offset(parser.mark)
        return start, start + len(ACCOUNT_MARK), True
    if parser.body is not None:
        end = offset(parser.body[0]) + parser.body[1]
        return end, end, False
    return 0, 0, False


def header(headers, name: str) -> str:
    """The value of header `name` in `headers`, with the case of the name ignored, or ""."""
    value = headers.get(name)
    if value is None and hasattr(headers, "items"):
        value = next((item for key, item in headers.items()
                      if str(key).lower() == name.lower()), None)
    return str(value or "").strip()


def current_user(headers) -> str:
    """The signed-in person's email, or "".

    `headers` is any mapping with a `get`, such as
    `http.server.BaseHTTPRequestHandler.headers` or a plain dict.
    """
    if os.environ.get(AZURE_APP_ENV):
        encoded = header(headers, AZURE_CLAIMS_HEADER)
        if not encoded:
            return ""
        try:
            principal = json.loads(base64.b64decode(encoded))
            listed = principal.get("claims") if isinstance(principal, dict) else None
        except ValueError:
            listed = None
        claims = {}
        for claim in listed if isinstance(listed, list) else []:
            if isinstance(claim, dict) and claim.get("val"):
                claims.setdefault(claim.get("typ"), str(claim["val"]).strip())
        return next((claims[name] for name in SIGNIN_NAME_CLAIMS if claims.get(name)), "")
    text = header(headers, IAP_EMAIL_HEADER)
    return text.split(":", 1)[1] if text.startswith("accounts.google.com:") else text


def account_html(headers, bar: bool = False) -> str:
    """The account block: a button with the visitor's initial that opens a menu
    with their email and a Sign out link.

    A local `pdt run` has no sign-in, so the block says so and has no link.
    `bar` makes it a full-width bar, for a page with no ACCOUNT_MARK.
    """
    email = current_user(headers)
    kind = "pdt-account pdt-account-bar" if bar else "pdt-account"
    if not email:
        body = ('<span class="pdt-account-local" title="A local run has no sign-in">'
                'Local run</span>')
        return f'{ACCOUNT_STYLE}<div class="{kind}" role="group" aria-label="Account">{body}</div>'
    if os.environ.get(AZURE_APP_ENV):
        sign_out, note = AZURE_SIGN_OUT_PATH, "Then sign in again with Microsoft, as anyone with access."
    else:
        sign_out, note = SIGN_OUT_PATH, ("Google then shows its account chooser, to sign in again "
                                         "as anyone with access.")
    name = html.escape(email)
    body = (f'<details class="pdt-account-menu"><summary title="Signed in as {name}" '
            f'aria-label="Account: {name}">'
            f'<span class="pdt-account-avatar" aria-hidden="true">{html.escape(email[0])}</span>'
            f'</summary><div class="pdt-account-panel">'
            f'<div class="pdt-account-label">Signed in as</div>'
            f'<div class="pdt-account-email">{name}</div>'
            f'<a class="pdt-account-signout" href="{sign_out}">Sign out</a>'
            f'<div class="pdt-account-label pdt-account-note">{note}</div></div></details>')
    return (f'{ACCOUNT_STYLE}<div class="{kind}" role="group" aria-label="Account">{body}</div>'
            f'{ACCOUNT_SCRIPT}')


def with_account(page: bytes | str, headers) -> bytes:
    """`page` with the account block at ACCOUNT_MARK, or as a bar right after <body>.

    Only a real ACCOUNT_MARK comment and a real <body> tag count: the same text
    inside a <script>, a <style>, or an attribute value does not. A page with
    neither gets the bar first. `page` is UTF-8 when it is bytes.
    """
    text = page.decode("utf-8", "surrogateescape") if isinstance(page, bytes) else page
    start, end, at_mark = _place(text)
    block = account_html(headers, bar=not at_mark)
    return (text[:start] + block + text[end:]).encode("utf-8", "surrogateescape")
