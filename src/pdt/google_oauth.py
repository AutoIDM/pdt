"""Check a Google OAuth client from the outside: Google has no API that reads one.

Google Auth Platform (the consent screen, the audience, the clients and their redirect URIs)
has no public API, and the IAP OAuth Admin API that once made clients was shut down in
March 2026. Two of Google's public endpoints still tell pdt what it needs to know:

- The authorization endpoint answers a sign-in request for a redirect URI that the client
  lists by sending the browser on to the sign-in page, and one for a URI it does not list,
  or for a client that does not exist, by sending it to an error page whose `authError`
  names the error (`redirect_uri_mismatch`, `invalid_client`, `deleted_client`). pdt asks
  without following the redirect, so no one signs in.
- The token endpoint answers a made-up authorization code with `invalid_grant` when the
  client ID and secret are right, and with `invalid_client` when they are not. The secret
  goes only to Google, over TLS, which is where it is used.

Neither endpoint shows the audience (External or Internal) or whether the app is published:
Google checks those only after a visitor signs in.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
TIMEOUT = 15
# What the token endpoint says to a made-up code when the client ID and secret are right.
SECRET_RIGHT = "invalid_grant"
# A code no one was given, so the token endpoint can never trade it for tokens.
MADE_UP_CODE = "pdt-check-not-a-code"


class Unknown(Exception):
    """Google did not give an answer pdt can read: no network, or an answer it did not expect."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _location(url: str) -> str:
    """Where Google sends a browser that opens `url`; raises Unknown without an answer."""
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=TIMEOUT) as response:
            return response.headers.get("Location", "")
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308):
            return e.headers.get("Location", "")
        raise Unknown(f"Google answered {e.code}") from e
    except OSError as e:
        raise Unknown(str(e)) from e


def auth_error(location: str) -> str:
    """The error code on Google's sign-in error page, from its `authError`: a protocol buffer
    whose first field is the code. "" when `location` is not that page."""
    url = urllib.parse.urlsplit(location)
    if not url.path.endswith("/oauth/error"):
        return ""
    encoded = urllib.parse.parse_qs(url.query).get("authError", [""])[0]
    try:
        data = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    except (ValueError, TypeError):
        return "unknown_error"
    if len(data) > 2 and data[0] == 0x0A and data[1] < 0x80:
        code = data[2:2 + data[1]].decode("ascii", "replace")
        if re.fullmatch(r"[a-z_]+", code):
            return code
    return "unknown_error"


def redirect_error(client_id: str, redirect_uri: str) -> str:
    """"" when the client lists `redirect_uri`, else Google's error code, such as
    `redirect_uri_mismatch` or `invalid_client`. Raises Unknown without an answer."""
    query = urllib.parse.urlencode({"client_id": client_id, "redirect_uri": redirect_uri,
                                    "response_type": "code", "scope": "openid email"})
    location = _location(f"{AUTH_URL}?{query}")
    if not location:
        raise Unknown("Google sent no redirect")
    return auth_error(location)


def _token_error(body: bytes) -> str:
    """The error code the token endpoint answers `body` with; raises Unknown without one."""
    request = urllib.request.Request(TOKEN_URL, data=body, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT):
            raise Unknown("Google took a made-up code")
    except urllib.error.HTTPError as e:
        try:
            error = str(json.loads(e.read()).get("error") or "")
        except (ValueError, AttributeError, OSError) as parse:
            raise Unknown(f"Google answered {e.code}") from parse
    except OSError as e:
        raise Unknown(str(e)) from e
    if not error:
        raise Unknown("Google gave no error code")
    return error


def secret_error(client_id: str, secret: str, redirect_uri: str) -> str:
    """"" when `secret` is the client's secret, else Google's error code (`invalid_client`).
    Raises Unknown without an answer."""
    body = urllib.parse.urlencode({
        "code": MADE_UP_CODE, "client_id": client_id, "client_secret": secret,
        "redirect_uri": redirect_uri, "grant_type": "authorization_code"}).encode("ascii")
    error = _token_error(body)
    return "" if error == SECRET_RIGHT else error


@dataclass(frozen=True)
class Problem:
    """One thing wrong with the client: `kind` is "client" (Google has no such client),
    "secret" (not the client's secret), or "redirect" (the client does not list `uri`)."""
    kind: str
    text: str
    uri: str = ""


def problems(client_id: str, secret: str, redirect_uris: list[str]) -> tuple[list[Problem], str]:
    """What is wrong with the client, each in a sentence that says how to fix it, and why pdt
    could not check, or "". The redirect URIs are checked first: they also show whether the
    client exists, which tells a missing client apart from a wrong secret."""
    found: list[Problem] = []
    try:
        for uri in redirect_uris:
            error = redirect_error(client_id, uri)
            if error in ("invalid_client", "deleted_client", "disabled_client"):
                return [Problem("client", f"Google has no OAuth client {client_id} ({error}); "
                                "check the client ID in Google Auth Platform, under Clients")], ""
            if error == "redirect_uri_mismatch":
                found.append(Problem(
                    "redirect", f"the OAuth client does not list the authorized redirect URI "
                    f"{uri}; add it to the client in Google Auth Platform, under Clients, and "
                    "save (Google can take a few minutes to use it)", uri))
            elif error:
                found.append(Problem("redirect", f"Google refused a sign-in to {uri} with "
                                     f"{error}", uri))
        if secret and redirect_uris:
            error = secret_error(client_id, secret, redirect_uris[0])
            if error == "invalid_client":
                found.append(Problem("secret", "the client secret in .env is not the secret of "
                                     "the OAuth client; copy it again from the client in Google "
                                     "Auth Platform"))
            elif error:
                found.append(Problem("secret", f"Google refused the client ID and secret with "
                                     f"{error}"))
    except Unknown as e:
        return found, str(e)
    return found, ""
