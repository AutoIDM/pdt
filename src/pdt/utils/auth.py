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
app, because Identity-Aware Proxy lets a visitor send them. A local `pdt run`
has no gate, so `current_user` returns "" there.

    from pdt.utils.auth import current_user
    email = current_user(self.headers)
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


def current_user(headers) -> str:
    """The signed-in person's email, or "".

    `headers` is any mapping with a case-insensitive `get`, such as
    `http.server.BaseHTTPRequestHandler.headers`, or a plain dict whose
    keys match the header name as written here.
    """
    if os.environ.get(AZURE_APP_ENV):
        try:
            principal = json.loads(base64.b64decode(
                headers.get(AZURE_CLAIMS_HEADER) or headers.get(AZURE_CLAIMS_HEADER.lower())))
            claims = {claim.get("typ"): claim.get("val") for claim in principal.get("claims") or []}
        except (TypeError, ValueError, AttributeError):
            claims = {}
        for name in SIGNIN_NAME_CLAIMS:
            if claims.get(name):
                return str(claims[name]).strip()
        return ""
    value = headers.get(IAP_EMAIL_HEADER) or headers.get(IAP_EMAIL_HEADER.lower())
    if not value:
        return ""
    text = str(value).strip()
    return text.split(":", 1)[1] if text.startswith("accounts.google.com:") else text
