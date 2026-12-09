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
X-MS-CLIENT-PRINCIPAL-NAME to the visitor's sign-in name and removes that
header from a request that carries it. `current_user` reads that header only
on Azure Container Apps, which sets CONTAINER_APP_NAME in each app, because
Identity-Aware Proxy lets a visitor send it. A local `pdt run` has no gate, so
`current_user` returns "" there.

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
ENTRA_NAME_HEADER = "X-MS-CLIENT-PRINCIPAL-NAME"
AZURE_APP_ENV = "CONTAINER_APP_NAME"


def current_user(headers) -> str:
    """The signed-in person's email, or "".

    `headers` is any mapping with a case-insensitive `get`, such as
    `http.server.BaseHTTPRequestHandler.headers`, or a plain dict whose
    keys match the header name as written here.
    """
    if os.environ.get(AZURE_APP_ENV):
        return str(headers.get(ENTRA_NAME_HEADER) or headers.get(ENTRA_NAME_HEADER.lower())
                   or "").strip()
    token = str(headers.get(IAP_JWT_HEADER) or headers.get(IAP_JWT_HEADER.lower()) or "")
    payload = token.split(".")[1] if token.count(".") == 2 else ""
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, binascii.Error):
        claims = {}
    if isinstance(claims, dict) and claims.get("identity_source") == WORKFORCE_IDENTITY:
        return str(claims.get("email") or "").strip()
    value = headers.get(IAP_EMAIL_HEADER) or headers.get(IAP_EMAIL_HEADER.lower())
    if not value:
        return ""
    text = str(value).strip()
    return text.split(":", 1)[1] if text.startswith("accounts.google.com:") else text
