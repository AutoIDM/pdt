"""Who is using a web app.

Identity-Aware Proxy, the sign-in gate in front of a web app deployed to Google
Cloud, sets X-Goog-Authenticated-User-Email on every request it forwards.
`current_user` reads only that header: a visitor can send any other header,
such as X-Forwarded-Email, so no other header names the visitor. With Microsoft
sign-in, Identity-Aware Proxy signs the visitor in through Workforce Identity
Federation and names the visitor only in the `email` claim of the JWT it sends in
X-Goog-IAP-JWT-Assertion, whose `identity_source` is WORKFORCE_IDENTITY; Google
Cloud removes both headers from a request that carries them. On Azure the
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
"""

from __future__ import annotations

import base64
import binascii
import json
import os

# The value is "accounts.google.com:<email>".
IAP_EMAIL_HEADER = "X-Goog-Authenticated-User-Email"
IAP_JWT_HEADER = "X-Goog-IAP-JWT-Assertion"
WORKFORCE_IDENTITY = "WORKFORCE_IDENTITY"
AZURE_APP_ENV = "CONTAINER_APP_NAME"
AZURE_CLAIMS_HEADER = "X-MS-CLIENT-PRINCIPAL"
SIGNIN_NAME_CLAIMS = ("preferred_username", "upn",
                      "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn")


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
    token = header(headers, IAP_JWT_HEADER)
    payload = token.split(".")[1] if token.count(".") == 2 else ""
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, binascii.Error):
        claims = {}
    if isinstance(claims, dict) and claims.get("identity_source") == WORKFORCE_IDENTITY:
        return str(claims.get("email") or "").strip()
    text = header(headers, IAP_EMAIL_HEADER)
    return text.split(":", 1)[1] if text.startswith("accounts.google.com:") else text
