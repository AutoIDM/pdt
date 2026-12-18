"""`pdt run` puts Google sign-in in front of a web app on this computer, as IAP does deployed.

No test reaches Google: the code exchange is replaced with one that hands back a made-up
ID token.
"""

import base64
import http.client
import json
import threading
import time
import urllib.parse
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from pdt import console, local_signin

CLIENT = "123-abc.apps.googleusercontent.com"


def b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def id_token(**claims) -> str:
    return f"e30.{b64(claims)}.c2ln"


def good_claims(asked_nonce, **changes):
    claims = {"iss": "https://accounts.google.com", "aud": CLIENT, "exp": time.time() + 600,
              "nonce": asked_nonce, "email": "Ann@Example.com", "email_verified": True, "sub": "42"}
    claims.update(changes)
    return {k: v for k, v in claims.items() if v is not None}


def app(**auth):
    return {"name": "dash", "auth": {"provider": "google", **auth}}


class Echo(BaseHTTPRequestHandler):
    """The app: answers with the request it got."""

    def handle_any(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.dumps({"method": self.command, "path": self.path,
                           "headers": dict(self.headers.items()),
                           "body": self.rfile.read(length).decode()}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = handle_any

    def log_message(self, *args):
        pass


@pytest.fixture
def running():
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    tokens = {}

    def exchange(code, client_id, secret, redirect, verifier):
        assert (client_id, secret) == (CLIENT, "s3cret") and verifier
        assert redirect == local_signin.redirect_uri(gate.port)
        return tokens[code]

    gate = local_signin.Gate(app(allowed_users=["ann@example.com"]), local_signin.free_port(),
                             upstream.server_address[1], CLIENT, "s3cret", exchange)
    proxy = local_signin.serve(gate)
    yield gate, tokens
    proxy.shutdown()
    proxy.server_close()
    upstream.shutdown()
    upstream.server_close()


def request(gate, method, path, headers=None, body=None):
    connection = http.client.HTTPConnection("127.0.0.1", gate.port, timeout=10)
    connection.request(method, path, body=body, headers=headers or {})
    response = connection.getresponse()
    data = response.read()
    connection.close()
    return response, data


def set_cookies(response) -> dict:
    found = {}
    for name, value in response.getheaders():
        if name.lower() == "set-cookie":
            key, _, rest = value.partition("=")
            found[key] = rest.split(";")[0]
    return found


def sign_in(gate, tokens, path="/reports?x=1", **claims):
    response, _ = request(gate, "GET", path)
    assert response.status == 302
    google = urllib.parse.urlsplit(response.getheader("Location"))
    query = dict(urllib.parse.parse_qsl(google.query))
    state_cookie = set_cookies(response)[gate.state_cookie]
    tokens["code-1"] = {"id_token": id_token(**good_claims(query["nonce"], **claims))}
    callback = f"{local_signin.CALLBACK_PATH}?" + urllib.parse.urlencode(
        {"state": query["state"], "code": "code-1"})
    return request(gate, "GET", callback, {"Cookie": f"{gate.state_cookie}={state_cookie}"})


def test_a_visitor_with_no_session_goes_to_google_with_pkce_and_a_nonce(running):
    gate, _ = running
    response, _ = request(gate, "GET", "/")
    assert response.status == 302
    target = urllib.parse.urlsplit(response.getheader("Location"))
    query = dict(urllib.parse.parse_qsl(target.query))
    assert f"{target.scheme}://{target.netloc}{target.path}" == local_signin.AUTH_URL
    assert query["client_id"] == CLIENT and query["scope"] == "openid email"
    assert query["redirect_uri"] == f"http://127.0.0.1:{gate.port}/_pdt/oauth/callback"
    assert query["code_challenge_method"] == "S256" and query["nonce"] and query["state"]
    assert set_cookies(response)[gate.state_cookie] == query["state"]


def test_a_post_with_no_session_is_refused_not_redirected(running):
    gate, _ = running
    response, _ = request(gate, "POST", "/api", {"Content-Type": "application/json"}, b"{}")
    assert response.status == 401


def test_an_allowed_account_reaches_the_app_with_iap_headers_only(running):
    gate, tokens = running
    response, _ = sign_in(gate, tokens)
    assert response.status == 302 and response.getheader("Location") == "/reports?x=1"
    session = set_cookies(response)[gate.session_cookie]
    assert "HttpOnly" in str(response.getheaders()) and "SameSite=Lax" in str(response.getheaders())
    response, data = request(gate, "POST", "/explore/api/query", {
        "Cookie": f"theme=dark; {gate.session_cookie}={session}",
        "X-Goog-Authenticated-User-Email": "accounts.google.com:boss@example.com",
        "x-goog-iap-jwt-assertion": "forged", "Host": f"127.0.0.1:{gate.port}",
        "Content-Type": "application/json"}, b'{"sql": "select 1"}')
    seen = json.loads(data)
    headers = {k.lower(): v for k, v in seen["headers"].items()}
    assert response.status == 200 and seen["method"] == "POST"
    assert seen["path"] == "/explore/api/query" and seen["body"] == '{"sql": "select 1"}'
    assert headers["x-goog-authenticated-user-email"] == "accounts.google.com:Ann@Example.com"
    assert headers["x-goog-authenticated-user-id"] == "accounts.google.com:42"
    assert "x-goog-iap-jwt-assertion" not in headers
    assert headers["cookie"] == "theme=dark" and headers["host"] == f"127.0.0.1:{gate.port}"


def test_an_account_web_auth_does_not_name_is_refused(running, capsys):
    gate, tokens = running
    response, data = sign_in(gate, tokens, email="eve@example.com")
    assert response.status == 403 and b"eve@example.com" in data
    # The visitor learns nothing about how the app is set up.
    assert b"web.auth" not in data and b"pdt.yml" not in data and b"allowed_" not in data
    console.drain()  # the proxy's thread queued the note for the main thread
    said = " ".join(capsys.readouterr().out.split())
    assert "eve@example.com may not sign in: web.auth in dash's pdt.yml does not name it" in said
    assert gate.session_cookie not in set_cookies(response)


@pytest.mark.parametrize("change", [
    {"aud": "someone-else"}, {"iss": "https://evil.example"}, {"exp": 1},
    {"email_verified": False}, {"nonce": "another"}, {"email": None}])
def test_a_token_that_does_not_check_out_signs_no_one_in(running, change):
    gate, tokens = running
    response, _ = sign_in(gate, tokens, **change)
    assert response.status == 400
    assert gate.session_cookie not in set_cookies(response)


def test_a_callback_from_another_browser_or_replayed_is_refused(running):
    gate, tokens = running
    response, _ = request(gate, "GET", "/")
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(
        response.getheader("Location")).query))
    tokens["c"] = {"id_token": id_token(**good_claims(query["nonce"]))}
    callback = f"{local_signin.CALLBACK_PATH}?state={query['state']}&code=c"
    assert request(gate, "GET", callback)[0].status == 400  # no state cookie
    cookie = {"Cookie": f"{gate.state_cookie}={query['state']}"}
    assert request(gate, "GET", callback, cookie)[0].status == 302
    assert request(gate, "GET", callback, cookie)[0].status == 400  # used up


def test_a_forged_or_old_session_is_not_a_session(running):
    gate, tokens = running
    session = set_cookies(sign_in(gate, tokens)[0])[gate.session_cookie]
    payload, _, signature = session.partition(".")
    forged = b64({"email": "ann@example.com", "sub": "1", "exp": int(time.time()) + 99})
    for value in (f"{forged}.{signature}", "nonsense", f"{payload}.x"):
        response, _ = request(gate, "GET", "/", {"Cookie": f"{gate.session_cookie}={value}"})
        assert response.status == 302
    assert local_signin.Sessions(gate.sessions.key).read(session, time.time() + 13 * 3600) is None


def test_the_iap_sign_out_link_ends_the_session(running):
    gate, tokens = running
    session = set_cookies(sign_in(gate, tokens)[0])[gate.session_cookie]
    response, _ = request(gate, "GET", "/?gcp-iap-mode=CLEAR_LOGIN_COOKIE",
                          {"Cookie": f"{gate.session_cookie}={session}"})
    assert response.status == 200 and set_cookies(response)[gate.session_cookie] == ""


def test_sign_in_never_sends_the_browser_to_another_site_afterwards():
    assert local_signin.local_path("//evil.example/x") == "/"
    assert local_signin.local_path("/\\evil.example") == "/"
    assert local_signin.local_path("/a?b=c") == "/a?b=c"


def test_domains_go_by_the_workspace_domain_and_groups_cannot_be_checked_here():
    claims = {"email": "Bob@Corp.com", "hd": "corp.com"}
    assert local_signin.allowed(app(allowed_domains=["CORP.com"]), claims)
    assert not local_signin.allowed(app(allowed_domains=["corp.com"]), {"email": "x@corp.com"})
    assert not local_signin.allowed(app(allowed_groups=["staff@corp.com"]), claims)


def test_the_app_not_answering_is_a_502(running):
    gate, tokens = running
    session = set_cookies(sign_in(gate, tokens)[0])[gate.session_cookie]
    gate.upstream_port = local_signin.free_port()
    response, _ = request(gate, "GET", "/", {"Cookie": f"{gate.session_cookie}={session}"})
    assert response.status == 502


def test_local_sign_in_needs_both_the_client_id_and_its_secret(monkeypatch):
    with_client = {"platform": {"oauth_client_id": CLIENT}, "auth": {}}
    monkeypatch.delenv("PDT_GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("PDT_GOOGLE_OAUTH_CLIENT_ID", raising=False)
    assert local_signin.client(with_client) == ("", "")
    monkeypatch.setenv("PDT_GOOGLE_OAUTH_CLIENT_SECRET", "s")
    assert local_signin.client(with_client) == (CLIENT, "s")
    assert local_signin.client({"platform": {}, "auth": {}}) == ("", "")


def web_app_dict(tmp_path, port):
    (tmp_path / "run.py").write_text("")
    return {"name": "dash", "dir": tmp_path, "app_profile": "web", "storage_read": [], "permissions_start": [],
            "web": {"port": port}, "auth": {"provider": "google", "allowed_users": ["a@b.c"]},
            "platform": {"oauth_client_id": CLIENT}}


def capture_run(monkeypatch):
    from pdt import run_container, web_watch
    seen = {}
    monkeypatch.setattr(web_watch, "watch", lambda *a: seen.setdefault("watch", a))
    monkeypatch.setattr(run_container, "start", lambda cmd, cwd, env: seen.setdefault("env", env))
    monkeypatch.setattr(run_container, "serve", lambda name, process: 0)
    monkeypatch.setattr(run_container, "read_root", lambda: Path("/nowhere"))
    return seen


def test_pdt_run_puts_the_sign_in_at_web_port_and_the_app_on_loopback(monkeypatch, tmp_path):
    from pdt import cli
    port = local_signin.free_port()
    monkeypatch.setenv("PDT_GOOGLE_OAUTH_CLIENT_SECRET", "s3cret")
    seen = capture_run(monkeypatch)
    assert cli.run_web(web_app_dict(tmp_path, port)) == 0
    env = seen["env"]
    assert env["PDT_HOST"] == "127.0.0.1" and env["PDT_PORT"] != str(port)
    assert env["PDT_URL"] == f"http://127.0.0.1:{port}/"
    assert "PDT_GOOGLE_OAUTH_CLIENT_SECRET" not in env
    assert seen["watch"][3] == f"http://127.0.0.1:{env['PDT_PORT']}/"


@pytest.mark.parametrize("sign_in, secret", [(False, "s3cret"), (True, "")])
def test_pdt_run_serves_with_no_sign_in_when_asked_or_with_no_client(
        monkeypatch, tmp_path, sign_in, secret):
    from pdt import cli
    port = local_signin.free_port()
    monkeypatch.setenv("PDT_GOOGLE_OAUTH_CLIENT_SECRET", secret)
    seen = capture_run(monkeypatch)
    assert cli.run_web(web_app_dict(tmp_path, port), sign_in=sign_in) == 0
    assert "PDT_HOST" not in seen["env"] and seen["env"]["PDT_PORT"] == str(port)
    assert "PDT_GOOGLE_OAUTH_CLIENT_SECRET" not in seen["env"]


def test_pdt_run_stops_when_the_sign_in_port_is_taken(monkeypatch, tmp_path):
    import socket
    from pdt import cli
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        monkeypatch.setenv("PDT_GOOGLE_OAUTH_CLIENT_SECRET", "s3cret")
        seen = capture_run(monkeypatch)
        assert cli.run_web(web_app_dict(tmp_path, taken.getsockname()[1])) == 1
        assert "env" not in seen


def test_pdt_run_warns_when_google_would_refuse_its_sign_in(monkeypatch):
    from pdt import cli, google_oauth
    warned = []
    monkeypatch.setattr(cli.console, "warn", warned.append)
    monkeypatch.setattr(google_oauth, "_token_error", lambda body: "invalid_client")
    cli.check_local_client(CLIENT, "s3cret", local_signin.redirect_uri(8080))
    assert len(warned) == 1 and "client secret in .env is not the secret" in warned[0]
    assert "s3cret" not in warned[0]


@pytest.mark.parametrize("name, value, passed", [
    ("Content-Type", "text/html", ("Content-Type", "text/html")),
    ("X-Note", "a\r\nSet-Cookie: stolen=1", ("X-Note", "aSet-Cookie: stolen=1")),
    ("X-Folded", "first\r\n second", ("X-Folded", "first second")),
    ("Bad Name", "x", None),
    ("X-Split\r\nSet-Cookie", "x", None),
    ("", "x", None),
])
def test_a_header_passes_through_the_proxy_only_on_one_line(name, value, passed):
    assert local_signin.safe_header(name, value) == passed
