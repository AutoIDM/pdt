"""Who is using a web app.

Identity-Aware Proxy (IAP), the sign-in gate in front of a deployed web app,
signs a JWT for every request it forwards and sends it in
X-Goog-IAP-JWT-Assertion. `current_user` returns the email in that token only
when the token checks: an ES256 signature by one of IAP's public keys, the IAP
issuer, an expiry that has not passed, and the audience in PDT_IAP_AUDIENCE,
which a Google Cloud deploy sets to this service. A request with no valid token
names no one, even when it carries X-Goog-Authenticated-User-Email, because a
caller that reaches the service another way can send any header. A local
`pdt run` has no gate and no PDT_IAP_AUDIENCE, so `current_user` returns ""
there.

    from pdt.utils.auth import current_user
    email = current_user(self.headers)
"""

from __future__ import annotations

import os
import urllib.request

# The value is "accounts.google.com:<email>".
IAP_EMAIL_HEADER = "X-Goog-Authenticated-User-Email"
IAP_JWT_HEADER = "X-Goog-IAP-JWT-Assertion"
IAP_AUDIENCE_ENV = "PDT_IAP_AUDIENCE"
IAP_ISSUER = "https://cloud.google.com/iap"
IAP_KEYS_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
# Google allows 30 seconds of clock skew on exp and iat.
LEEWAY = 30

_keys: dict = {}


def current_user(headers) -> str:
    """The signed-in person's email, or "".

    `headers` is any mapping with a case-insensitive `get`, such as
    `http.server.BaseHTTPRequestHandler.headers`, or a plain dict whose
    keys match the header name as written here.
    """
    global _keys
    audience = os.environ.get(IAP_AUDIENCE_ENV)
    token = headers.get(IAP_JWT_HEADER) or headers.get(IAP_JWT_HEADER.lower())
    if not audience or not token:
        return ""
    import jwt

    try:
        kid = jwt.get_unverified_header(str(token)).get("kid")
        if kid not in _keys:
            with urllib.request.urlopen(IAP_KEYS_URL, timeout=10) as resp:
                _keys = {key.key_id: key for key in jwt.PyJWKSet.from_json(resp.read()).keys}
        claims = jwt.decode(str(token), _keys[kid], algorithms=["ES256"], audience=audience,
                            issuer=IAP_ISSUER, leeway=LEEWAY,
                            options={"require": ["exp", "iat", "aud", "iss", "email"]})
    except (jwt.PyJWTError, KeyError, OSError, ValueError):
        return ""
    return str(claims["email"])
