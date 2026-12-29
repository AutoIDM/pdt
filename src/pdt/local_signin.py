"""`pdt run` of a web app: Google sign-in in front of it on this computer, as on Google Cloud.

On Google Cloud, Identity-Aware Proxy signs each visitor in with Google, lets in only the
accounts `web.auth` names, and passes the visitor's email to the app in
X-Goog-Authenticated-User-Email. On this computer pdt does the same with a small proxy:

- the proxy listens on 127.0.0.1 at `web.port`, the URL the browser opens;
- the app listens on 127.0.0.1 at a free port of its own (PDT_HOST and PDT_PORT);
- a visitor with no session goes to Google's sign-in page, through the project's own OAuth
  client (`platform.oauth_client_id`, with PDT_GOOGLE_OAUTH_CLIENT_SECRET in .env), and comes
  back to http://127.0.0.1:<web.port>/_pdt/oauth/callback, which that client must list as an
  authorized redirect URI;
- the proxy checks the account against `allowed_users` and `allowed_domains`, keeps the
  visitor signed in with a signed cookie, and passes each request on with the same
  X-Goog-Authenticated-User-* headers IAP sends, after dropping any the browser sent;
- `?gcp-iap-mode=CLEAR_LOGIN_COOKIE` on any path signs the visitor out, as it does on IAP.

Google cannot tell this computer who is in a group, so members of `allowed_groups` sign in
here only when `allowed_users` or `allowed_domains` names them too.

The ID token comes straight from Google's token endpoint over TLS, in exchange for a code
only this client can redeem (with its secret and the PKCE verifier), so the proxy reads its
claims without checking its signature, as OpenID Connect Core 3.1.3.7 allows.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import http.client
import http.server
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from pdt import console, web_app

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
CALLBACK_PATH = "/_pdt/oauth/callback"
SIGN_OUT_QUERY = ("gcp-iap-mode", "CLEAR_LOGIN_COOKIE")
EMAIL_HEADER = "X-Goog-Authenticated-User-Email"
ID_HEADER = "X-Goog-Authenticated-User-Id"
# IAP prefixes the email and the id with the identity source.
SOURCE = "accounts.google.com:"
SESSION_SECONDS = 12 * 3600
# How long a visitor has to finish signing in with Google.
STATE_SECONDS = 600
TOKEN_TIMEOUT = 20
CHUNK = 64 * 1024
# Headers that describe one connection, not the message: never passed on.
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
              "trailer", "transfer-encoding", "upgrade"}
# An HTTP header name (RFC 9110 5.1 and 5.6.2).
HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


class SignInError(Exception):
    pass


def safe_header(name: str, value: str) -> tuple[str, str] | None:
    """A header as the proxy may pass it on: None when the name is not a header name, else the
    value with each CR and LF taken out, so that no value the browser or the app sent can end a
    header and start another (HTTP response splitting). A folded value, which http.client keeps
    with its line break, becomes one line."""
    if not HEADER_NAME.fullmatch(name):
        return None
    return name, value.replace("\r", "").replace("\n", "")


def redirect_uri(port: int) -> str:
    return f"http://127.0.0.1:{port}{CALLBACK_PATH}"


def free_port() -> int:
    """A port nothing listens on now, for the app behind the proxy."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def pkce_pair() -> tuple[str, str]:
    """A PKCE code verifier and its S256 challenge."""
    verifier = _b64(secrets.token_bytes(32))
    return verifier, _b64(hashlib.sha256(verifier.encode("ascii")).digest())


def token_claims(id_token: str) -> dict:
    """The claims of an ID token, unchecked."""
    parts = id_token.split(".")
    if len(parts) != 3:
        raise SignInError("Google sent an ID token that is not a JWT")
    try:
        claims = json.loads(_unb64(parts[1]))
    except (ValueError, UnicodeDecodeError) as e:
        raise SignInError("Google sent an ID token that pdt cannot read") from e
    if not isinstance(claims, dict):
        raise SignInError("Google sent an ID token that pdt cannot read")
    return claims


def check_claims(claims: dict, client_id: str, nonce: str, now: float) -> dict:
    """The claims of a fresh, verified Google account signed in for this client and request;
    a SignInError for anything else."""
    if claims.get("iss") not in ISSUERS:
        raise SignInError("the ID token was not issued by Google")
    audience = claims.get("aud")
    if audience != client_id and not (isinstance(audience, list) and client_id in audience):
        raise SignInError("the ID token is for another OAuth client")
    if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] <= now:
        raise SignInError("the ID token has expired")
    if not nonce or not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
        raise SignInError("the ID token is not for this sign-in")
    if not isinstance(claims.get("email"), str) or not claims["email"]:
        raise SignInError("Google did not share the account's email address")
    if claims.get("email_verified") is not True:
        raise SignInError(f"Google has not verified {claims['email']}")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise SignInError("the ID token names no account")
    return claims


def allowed(app: dict, claims: dict) -> bool:
    """Whether web.auth lets this account in, as far as this computer can tell: by its address
    in allowed_users, or by its Google Workspace domain (the `hd` claim, which IAP's `domain:`
    grant also goes by) in allowed_domains."""
    auth = app["auth"]
    email = claims["email"].lower()
    if email in {user.lower() for user in auth.get("allowed_users") or []}:
        return True
    domain = str(claims.get("hd") or "").lower()
    return bool(domain) and domain in {d.lower() for d in auth.get("allowed_domains") or []}


def exchange_code(code: str, client_id: str, client_secret: str, redirect: str,
                  verifier: str) -> dict:
    """Trade the authorization code for tokens at Google's token endpoint."""
    body = urllib.parse.urlencode({
        "code": code, "client_id": client_id, "client_secret": client_secret,
        "redirect_uri": redirect, "grant_type": "authorization_code",
        "code_verifier": verifier}).encode("ascii")
    request = urllib.request.Request(TOKEN_URL, data=body, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TOKEN_TIMEOUT) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("error_description") or ""
        except (ValueError, AttributeError, OSError):
            detail = ""
        raise SignInError(f"Google refused the sign-in ({e.code}"
                          f"{': ' + detail if detail else ''})") from e
    except (OSError, ValueError) as e:
        raise SignInError(f"pdt could not reach Google to finish the sign-in: {e}") from e


class Sessions:
    """Signed session cookies, with a key that lives as long as this `pdt run`."""

    def __init__(self, key: bytes | None = None):
        self.key = key or secrets.token_bytes(32)

    def _sign(self, payload: str) -> str:
        return _b64(hmac.new(self.key, payload.encode("ascii"), hashlib.sha256).digest())

    def make(self, email: str, subject: str, now: float) -> str:
        payload = _b64(json.dumps({"email": email, "sub": subject,
                                   "exp": int(now + SESSION_SECONDS)}).encode("utf-8"))
        return f"{payload}.{self._sign(payload)}"

    def read(self, value: str, now: float) -> dict | None:
        payload, _, signature = value.partition(".")
        if not payload or not signature:
            return None
        try:
            if not hmac.compare_digest(signature, self._sign(payload)):
                return None
            session = json.loads(_unb64(payload))
        except (ValueError, UnicodeError):
            return None
        if not isinstance(session, dict) or not isinstance(session.get("exp"), int):
            return None
        return session if session["exp"] > now else None


def cookies(header: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for part in header.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name and name not in found:
            found[name] = value
    return found


def without_cookies(header: str, names: set[str]) -> str:
    """The Cookie header with pdt's own cookies taken out, so the app never sees them."""
    kept = [part.strip() for part in header.split(";")
            if part.strip() and part.strip().partition("=")[0] not in names]
    return "; ".join(kept)


class Gate:
    """What the proxy needs to know, shared by its request handlers."""

    def __init__(self, app: dict, port: int, upstream_port: int, client_id: str,
                 client_secret: str, exchange=exchange_code):
        self.app = app
        self.port = port
        self.upstream_port = upstream_port
        self.client_id = client_id
        self.client_secret = client_secret
        self.exchange = exchange
        self.sessions = Sessions()
        self.session_cookie = f"pdt_session_{port}"
        self.state_cookie = f"pdt_signin_{port}"
        # state -> (nonce, PKCE verifier, path to return to, when it was made)
        self.pending: dict[str, tuple[str, str, str, float]] = {}
        self.lock = threading.Lock()

    def begin(self, return_to: str) -> tuple[str, str]:
        """Google's sign-in URL for a new sign-in, and its state."""
        state = _b64(secrets.token_bytes(24))
        nonce = _b64(secrets.token_bytes(24))
        verifier, challenge = pkce_pair()
        now = time.time()
        with self.lock:
            for old in [s for s, entry in self.pending.items() if entry[3] < now - STATE_SECONDS]:
                del self.pending[old]
            self.pending[state] = (nonce, verifier, return_to, now)
        query = urllib.parse.urlencode({
            "client_id": self.client_id, "redirect_uri": redirect_uri(self.port),
            "response_type": "code", "scope": "openid email", "state": state, "nonce": nonce,
            "code_challenge": challenge, "code_challenge_method": "S256",
            "prompt": "select_account"})
        return f"{AUTH_URL}?{query}", state

    def finish(self, state: str, code: str, browser_state: str) -> tuple[dict, str]:
        """The checked claims of the account that signed in, and the path to return to."""
        if not state or not browser_state or not hmac.compare_digest(state, browser_state):
            raise SignInError("this sign-in did not start in this browser; open the app again")
        with self.lock:
            entry = self.pending.pop(state, None)
        if entry is None or entry[3] < time.time() - STATE_SECONDS:
            raise SignInError("this sign-in has expired; open the app again")
        nonce, verifier, return_to, _ = entry
        tokens = self.exchange(code, self.client_id, self.client_secret,
                               redirect_uri(self.port), verifier)
        id_token = tokens.get("id_token") if isinstance(tokens, dict) else None
        if not isinstance(id_token, str):
            raise SignInError("Google sent no ID token")
        return check_claims(token_claims(id_token), self.client_id, nonce, time.time()), return_to


def local_path(path: str) -> str:
    """The path to come back to after sign-in: the request's own, or / for anything that a
    browser would read as another site (//host, /\\host)."""
    if not path.startswith("/") or path.startswith(("//", "/\\")):
        return "/"
    return path


def page(title: str, body: str) -> bytes:
    return (f"<!doctype html><html lang=en><meta charset=utf-8><title>{html.escape(title)}"
            "</title><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<body style='font:16px system-ui,sans-serif;max-width:36rem;margin:4rem auto;"
            f"padding:0 1rem'><h1 style='font-size:1.4rem'>{html.escape(title)}</h1>{body}"
            "</body></html>").encode("utf-8")


class Handler(http.server.BaseHTTPRequestHandler):
    # HTTP/1.0: one request a connection, so a response with no length ends when it closes,
    # and the proxy can pass on any body as it arrives.
    protocol_version = "HTTP/1.0"
    gate: Gate

    def log_message(self, format, *args):  # noqa: A002 - the app logs its own requests
        pass

    def _send(self, status: int, title: str, body: str, headers: list[tuple[str, str]] = ()):
        content = page(title, body)
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def _cookie(self, name: str, value: str, seconds: int) -> tuple[str, str]:
        return ("Set-Cookie",
                f"{name}={value}; Path=/; Max-Age={seconds}; HttpOnly; SameSite=Lax")

    def handle_any(self):
        gate = self.gate
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qsl(url.query, keep_blank_values=True)
        jar = cookies(self.headers.get("Cookie", ""))
        if SIGN_OUT_QUERY in query:
            self._send(200, "Signed out",
                       "<p>You are signed out of this app.</p><p><a href='/'>Sign in again</a></p>",
                       [self._cookie(gate.session_cookie, "", 0)])
            return
        if url.path == CALLBACK_PATH:
            self.callback(dict(query), jar)
            return
        session = gate.sessions.read(jar.get(gate.session_cookie, ""), time.time())
        if session is None:
            if self.command not in ("GET", "HEAD"):
                self._send(401, "Sign in first", "<p>Open the app again to sign in.</p>")
                return
            target, state = gate.begin(local_path(self.path))
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.send_header(*self._cookie(gate.state_cookie, state, STATE_SECONDS))
            self.end_headers()
            return
        self.forward(session, jar)

    def callback(self, query: dict, jar: dict):
        gate = self.gate
        clear_state = self._cookie(gate.state_cookie, "", 0)
        if "error" in query:
            self._send(403, "Not signed in",
                       f"<p>Google stopped the sign-in: {html.escape(query['error'])}.</p>"
                       "<p><a href='/'>Try again</a></p>", [clear_state])
            return
        try:
            claims, return_to = gate.finish(query.get("state", ""), query.get("code", ""),
                                            jar.get(gate.state_cookie, ""))
        except SignInError as e:
            self._send(400, "Not signed in", f"<p>{html.escape(str(e))}.</p>"
                       "<p><a href='/'>Try again</a></p>", [clear_state])
            return
        if not allowed(gate.app, claims):
            # The visitor sees only that their account has no access; why, and how to let them
            # in, goes to the terminal of whoever runs `pdt run`.
            groups = gate.app["auth"].get("allowed_groups") or []
            console.note(f"{console.value(claims['email'])} may not sign in: web.auth in "
                         f"{console.value(gate.app['name'])}'s pdt.yml does not name it"
                         + ("; pdt cannot see who is in allowed_groups on this computer, so a "
                            "group member signs in here only when allowed_users names them too"
                            if groups else ""))
            self._send(403, "No access",
                       f"<p>{html.escape(claims['email'])} does not have access to this app.</p>"
                       f"<p><a href='/?{SIGN_OUT_QUERY[0]}={SIGN_OUT_QUERY[1]}'>"
                       "Sign in with another account</a></p>", [clear_state])
            return
        value = gate.sessions.make(claims["email"], claims["sub"], time.time())
        self.send_response(302)
        self.send_header("Location", return_to)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.send_header(*self._cookie(gate.session_cookie, value, SESSION_SECONDS))
        self.send_header(*clear_state)
        self.end_headers()

    def forward(self, session: dict, jar: dict):
        gate = self.gate
        headers: list[tuple[str, str]] = []
        connection_named = {name.strip().lower()
                            for name in self.headers.get("Connection", "").split(",")}
        for name, value in self.headers.items():
            lower = name.lower()
            if (lower in HOP_BY_HOP or lower in connection_named or lower.startswith("x-goog-")
                    or lower.startswith("x-forwarded-") or lower == "content-length"):
                continue
            if lower == "cookie":
                value = without_cookies(value, {gate.session_cookie, gate.state_cookie})
                if not value:
                    continue
            safe = safe_header(name, value)
            if safe is not None:
                headers.append(safe)
        headers += [(EMAIL_HEADER, SOURCE + session["email"]), (ID_HEADER, SOURCE + session["sub"]),
                    ("X-Forwarded-Proto", "http"), ("X-Forwarded-For", self.client_address[0])]
        if self.headers.get("Transfer-Encoding"):
            self._send(411, "Length required", "<p>Send the request with a Content-Length.</p>")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            self._send(400, "Bad request", "<p>The request's Content-Length is not a number.</p>")
            return
        body = self.rfile.read(length) if length > 0 else None
        upstream = http.client.HTTPConnection("127.0.0.1", gate.upstream_port, timeout=3600)
        try:
            upstream.putrequest(self.command, self.path, skip_host=True,
                                skip_accept_encoding=True)
            for name, value in headers:
                upstream.putheader(name, value)
            if body is not None:
                upstream.putheader("Content-Length", str(len(body)))
            upstream.endheaders(body)
            response = upstream.getresponse()
        except OSError:
            upstream.close()
            self._send(502, "The app is not answering",
                       "<p>The app did not answer. Its output in the terminal says why.</p>")
            return
        try:
            self.send_response_only(response.status, response.reason)
            for name, value in response.getheaders():
                safe = safe_header(name, value)
                if safe is not None and safe[0].lower() not in HOP_BY_HOP:
                    self.send_header(*safe)
            self.end_headers()
            if self.command != "HEAD":
                while chunk := response.read1(CHUNK):
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except OSError:
            pass  # the browser went away
        finally:
            upstream.close()

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = handle_any


def serve(gate: Gate) -> http.server.ThreadingHTTPServer:
    """Start the proxy on 127.0.0.1 at gate.port, in a thread; OSError when the port is taken."""
    handler = type("GateHandler", (Handler,), {"gate": gate})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", gate.port), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def client(app: dict) -> tuple[str, str]:
    """The OAuth client id and secret for local sign-in, or empty strings with none."""
    client_id = web_app.oauth_client_id(app)
    secret = os.environ.get(web_app.ENV_OAUTH_CLIENT_SECRET, "").strip()
    return (client_id, secret) if client_id and secret else ("", "")
