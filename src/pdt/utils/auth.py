"""Who is using a web app.

Identity-Aware Proxy, the sign-in gate in front of a web app deployed to Google
Cloud, sets X-Goog-Authenticated-User-Email on every request it forwards.
`current_user` reads only that header: a visitor can send any other header,
such as X-Forwarded-Email, so no other header names the visitor. On Azure the
gate is Container Apps built-in authentication, which sets
X-MS-CLIENT-PRINCIPAL-NAME to the visitor's sign-in name and removes that
header from a request that carries it. `current_user` reads that header only
on Azure Container Apps, which sets CONTAINER_APP_NAME in each app, because
Identity-Aware Proxy lets a visitor send it. With Google sign-in on Azure
(X-MS-CLIENT-PRINCIPAL-IDP is `google`) it returns the email claim of
X-MS-CLIENT-PRINCIPAL, the base64 JSON of the visitor's claims that the gate
also sets, and the sign-in name when that has no email. A local `pdt run` has
no gate, so `current_user` returns "" there.

    from pdt.utils.auth import current_user
    email = current_user(self.headers)
"""

from __future__ import annotations

import base64
import json
import os

# The value is "accounts.google.com:<email>".
IAP_EMAIL_HEADER = "X-Goog-Authenticated-User-Email"
ENTRA_NAME_HEADER = "X-MS-CLIENT-PRINCIPAL-NAME"
AZURE_APP_ENV = "CONTAINER_APP_NAME"
AZURE_IDP_HEADER = "X-MS-CLIENT-PRINCIPAL-IDP"
AZURE_CLAIMS_HEADER = "X-MS-CLIENT-PRINCIPAL"
EMAIL_CLAIMS = ("email", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress")


def current_user(headers) -> str:
    """The signed-in person's email, or "".

    `headers` is any mapping with a case-insensitive `get`, such as
    `http.server.BaseHTTPRequestHandler.headers`, or a plain dict whose
    keys match the header name as written here.
    """
    if os.environ.get(AZURE_APP_ENV):
        if str(headers.get(AZURE_IDP_HEADER) or headers.get(AZURE_IDP_HEADER.lower())) == "google":
            try:
                principal = json.loads(base64.b64decode(
                    headers.get(AZURE_CLAIMS_HEADER) or headers.get(AZURE_CLAIMS_HEADER.lower())))
            except (TypeError, ValueError):
                principal = {}
            for claim in principal.get("claims") or []:
                if claim.get("typ") in EMAIL_CLAIMS and claim.get("val"):
                    return str(claim["val"]).strip()
        return str(headers.get(ENTRA_NAME_HEADER) or headers.get(ENTRA_NAME_HEADER.lower())
                   or "").strip()
    value = headers.get(IAP_EMAIL_HEADER) or headers.get(IAP_EMAIL_HEADER.lower())
    if not value:
        return ""
    text = str(value).strip()
    return text.split(":", 1)[1] if text.startswith("accounts.google.com:") else text
