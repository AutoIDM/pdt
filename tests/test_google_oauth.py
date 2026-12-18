"""pdt checks a Google OAuth client from the outside, since Google has no API that reads one.

No test reaches Google: conftest stubs the two calls, and these tests replace the stubs.
"""

import base64
import urllib.parse

from pdt import google_oauth

CLIENT = "123-abc.apps.googleusercontent.com"
LOCAL = "http://127.0.0.1:8080/_pdt/oauth/callback"
IAP = f"https://iap.googleapis.com/v1/oauth/clientIds/{CLIENT}:handleRedirect"
SIGN_IN = "https://accounts.google.com/v3/signin/identifier?client_id=x"
# The authError of Google's answer to a client that does not exist, as Google sent it.
NO_CLIENT = "Cg5pbnZhbGlkX2NsaWVudBIfVGhlIE9BdXRoIGNsaWVudCB3YXMgbm90IGZvdW5kLiCRAw"


def error_page(code: str) -> str:
    encoded = base64.urlsafe_b64encode(
        bytes([0x0A, len(code)]) + code.encode() + b"\x12\x05words").decode().rstrip("=")
    return f"https://accounts.google.com/signin/oauth/error?authError={encoded}&flowName=x"


def google(monkeypatch, listed=(), secret="right", client=True):
    """Google as pdt sees it: the client lists `listed`, and `secret` is its secret."""
    def location(url):
        uri = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["redirect_uri"]
        if not client:
            return f"https://accounts.google.com/signin/oauth/error?authError={NO_CLIENT}"
        return SIGN_IN if uri in listed else error_page("redirect_uri_mismatch")

    def token(body):
        sent = dict(urllib.parse.parse_qsl(body.decode()))
        assert sent["code"] == google_oauth.MADE_UP_CODE
        return "invalid_grant" if sent["client_secret"] == secret else "invalid_client"

    monkeypatch.setattr(google_oauth, "_location", location)
    monkeypatch.setattr(google_oauth, "_token_error", token)


def test_the_error_code_comes_from_googles_error_page():
    assert google_oauth.auth_error(error_page("redirect_uri_mismatch")) == "redirect_uri_mismatch"
    assert google_oauth.auth_error(
        f"https://accounts.google.com/signin/oauth/error?authError={NO_CLIENT}") == "invalid_client"
    assert google_oauth.auth_error(SIGN_IN) == ""
    assert google_oauth.auth_error(
        "https://accounts.google.com/signin/oauth/error?authError=!!") == "unknown_error"


def test_a_client_that_lists_each_uri_and_has_this_secret_has_no_problems(monkeypatch):
    google(monkeypatch, listed=(IAP, LOCAL))
    assert google_oauth.problems(CLIENT, "right", [IAP, LOCAL]) == ([], "")


def test_each_missing_redirect_uri_and_a_wrong_secret_are_problems(monkeypatch):
    google(monkeypatch, listed=(LOCAL,))
    found, unknown = google_oauth.problems(CLIENT, "wrong", [IAP, LOCAL])
    assert unknown == ""
    assert [(p.kind, p.uri) for p in found] == [("redirect", IAP), ("secret", "")]
    assert "wrong" not in " ".join(p.text for p in found)


def test_a_client_google_does_not_know_is_the_only_problem(monkeypatch):
    google(monkeypatch, client=False)
    found, _ = google_oauth.problems(CLIENT, "right", [IAP, LOCAL])
    assert [p.kind for p in found] == ["client"] and "invalid_client" in found[0].text


def test_no_answer_from_google_is_not_a_problem_but_is_said(monkeypatch):
    def offline(url):
        raise google_oauth.Unknown("no network")
    monkeypatch.setattr(google_oauth, "_location", offline)
    assert google_oauth.problems(CLIENT, "right", [IAP]) == ([], "no network")
