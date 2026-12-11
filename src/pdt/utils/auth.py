"""Who is using a web app, and the account block that names them.

Identity-Aware Proxy, the sign-in gate in front of a deployed web app, sets
X-Goog-Authenticated-User-Email on every request it forwards. `current_user`
reads only that header: a visitor can send any other header, such as
X-Forwarded-Email, so no other header names the visitor. A local `pdt run` has
no gate, so `current_user` returns "" there.

    from pdt.utils.auth import current_user
    email = current_user(self.headers)

`with_account` puts an account block into an HTML page: the visitor's email and
a Sign out link. Put ACCOUNT_MARK in the page where the block goes, for example
in the page's header; a page with no mark gets the block as a bar at the top.

    self.send(with_account(PAGE, self.headers), "text/html; charset=utf-8")

Call it on the page template, before the page holds any data from a visitor or
a file. It looks for the mark and for <body> in the whole page, so data that
holds either would move the block into the data, for example into a <script>.
The page holds the visitor's email, so send it with `Cache-Control: private`.
"""

from __future__ import annotations

import html
import re

# The value is "accounts.google.com:<email>".
IAP_EMAIL_HEADER = "X-Goog-Authenticated-User-Email"
# IAP ends its session for the app on this query, on any path, and sends the
# browser back to the app through Google's account chooser. The visitor signs in
# again, as the same person or another, or closes the tab.
SIGN_OUT_PATH = "/?gcp-iap-mode=CLEAR_LOGIN_COOKIE"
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
_BODY = re.compile(rb"<body\b[^>]*>", re.IGNORECASE)


def current_user(headers) -> str:
    """The signed-in person's email, or "".

    `headers` is any mapping with a case-insensitive `get`, such as
    `http.server.BaseHTTPRequestHandler.headers`, or a plain dict whose
    keys match the header name as written here.
    """
    value = headers.get(IAP_EMAIL_HEADER) or headers.get(IAP_EMAIL_HEADER.lower())
    if not value:
        return ""
    text = str(value).strip()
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
    name = html.escape(email)
    body = (f'<details class="pdt-account-menu"><summary title="Signed in as {name}" '
            f'aria-label="Account: {name}">'
            f'<span class="pdt-account-avatar" aria-hidden="true">{html.escape(email[0])}</span>'
            f'</summary><div class="pdt-account-panel">'
            f'<div class="pdt-account-label">Signed in as</div>'
            f'<div class="pdt-account-email">{name}</div>'
            f'<a class="pdt-account-signout" href="{SIGN_OUT_PATH}">Sign out</a>'
            f'<div class="pdt-account-label pdt-account-note">Google then shows its account '
            f'chooser, to sign in again as anyone with access.</div></div></details>')
    return (f'{ACCOUNT_STYLE}<div class="{kind}" role="group" aria-label="Account">{body}</div>'
            f'{ACCOUNT_SCRIPT}')


def with_account(page: bytes | str, headers) -> bytes:
    """`page` with the account block at ACCOUNT_MARK, or as a bar right after <body>.

    `page` is the app's own template: put data into the result, never into `page`.
    """
    data = page.encode() if isinstance(page, str) else page
    mark = ACCOUNT_MARK.encode()
    if mark in data:
        return data.replace(mark, account_html(headers).encode(), 1)
    block = account_html(headers, bar=True).encode()
    found = _BODY.search(data)
    if not found:
        return block + data
    return data[:found.end()] + block + data[found.end():]
