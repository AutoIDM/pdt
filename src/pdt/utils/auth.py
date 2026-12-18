"""Who is using a web app.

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
app, because Identity-Aware Proxy lets a visitor send them. `pdt run` of an app
with `provider: google` and the project's own OAuth client signs visitors in
with Google and sets X-Goog-Authenticated-User-Email the way Identity-Aware
Proxy does; with no sign-in in front of it, no gate sets the header and
`current_user` returns "" unless the request itself carries one.

    from pdt.utils.auth import current_user
    email = current_user(self.headers)

`sign_out_url` is the address that ends the visitor's session at the gate, for
a Sign out link. The app draws the link itself; see the web-hello example.
"""

from __future__ import annotations

import base64
import json
import os

# The value is "accounts.google.com:<email>".
IAP_EMAIL_HEADER = "X-Goog-Authenticated-User-Email"
AZURE_APP_ENV = "CONTAINER_APP_NAME"
AZURE_CLAIMS_HEADER = "X-MS-CLIENT-PRINCIPAL"
SIGNIN_NAME_CLAIMS = ("preferred_username", "upn",
                      "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn")
# Identity-Aware Proxy ends its session for the app on this query, on any path,
# and sends the browser back through Google's account chooser.
GOOGLE_SIGN_OUT_URL = "/?gcp-iap-mode=CLEAR_LOGIN_COOKIE"
# Container Apps authentication ends its session here, then opens the app at /,
# which sends the browser to the Microsoft sign-in.
AZURE_SIGN_OUT_URL = "/.auth/logout?post_logout_redirect_uri=/"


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


def sign_out_url() -> str:
    """Where a Sign out link points: the gate's sign-out on the cloud the app runs on.

    A local `pdt run` has no gate, so show the link only when `current_user` names
    someone.
    """
    return AZURE_SIGN_OUT_URL if os.environ.get(AZURE_APP_ENV) else GOOGLE_SIGN_OUT_URL
