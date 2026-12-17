import base64
import json
from email.message import Message

import pytest

from pdt.utils.auth import (ACCOUNT_MARK, AZURE_APP_ENV, AZURE_CLAIMS_HEADER,
                            AZURE_SIGN_OUT_PATH, IAP_EMAIL_HEADER, SIGN_OUT_PATH, account_html,
                            current_user, with_account)


def test_the_iap_header_names_the_visitor():
    headers = Message()
    headers[IAP_EMAIL_HEADER] = " accounts.google.com:bo@example.com "
    assert current_user(headers) == "bo@example.com"
    assert current_user({IAP_EMAIL_HEADER.lower(): "accounts.google.com:cy@example.com"}) \
        == "cy@example.com"


def test_no_gate_means_no_user():
    assert current_user({}) == ""
    assert current_user(Message()) == ""


def test_a_header_the_visitor_can_send_names_no_one():
    headers = Message()
    headers["X-Forwarded-Email"] = "admin@example.com"
    headers[IAP_EMAIL_HEADER] = "accounts.google.com:bo@example.com"
    assert current_user(headers) == "bo@example.com"
    assert current_user({"X-Forwarded-Email": "admin@example.com"}) == ""


SIGNED_IN = {IAP_EMAIL_HEADER: "accounts.google.com:bo@example.com"}


def test_the_account_block_names_the_visitor_and_signs_out():
    block = account_html(SIGNED_IN)
    assert "bo@example.com" in block
    assert f'class="pdt-account-signout" href="{SIGN_OUT_PATH}"' in block
    assert "Sign out" in block


def test_a_local_run_has_no_sign_out_link():
    block = account_html({})
    assert "no sign-in" in block
    assert SIGN_OUT_PATH not in block


def test_the_email_is_escaped():
    block = account_html({IAP_EMAIL_HEADER: "accounts.google.com:<b>@example.com"})
    assert "<b>@" not in block
    assert "&lt;b&gt;@example.com" in block


def test_the_block_goes_at_the_mark():
    page = f"<html><body><header><h1>Hi</h1>{ACCOUNT_MARK}</header></body></html>"
    out = with_account(page, SIGNED_IN).decode()
    assert ACCOUNT_MARK not in out
    assert out.index("<h1>Hi</h1>") < out.index("bo@example.com") < out.index("</header>")
    assert 'class="pdt-account pdt-account-bar"' not in out


def test_a_page_with_no_mark_gets_a_bar_after_body():
    out = with_account(b'<html><BODY class="x"><main>Hi</main></BODY></html>', SIGNED_IN)
    assert out.startswith(b'<html><BODY class="x"><style>')
    assert out.index(b'class="pdt-account pdt-account-bar"') < out.index(b"<main>")


def test_a_fragment_with_no_body_gets_the_bar_first():
    out = with_account(b"<p>Hi</p>", SIGNED_IN)
    assert out.endswith(b"<p>Hi</p>") and b"bo@example.com" in out



def test_a_mark_in_a_script_or_style_or_attribute_is_not_a_place():
    for planted in (f'<script>const note = "{ACCOUNT_MARK}";</script>',
                    f"<style>/* {ACCOUNT_MARK} */</style>",
                    f'<div title="{ACCOUNT_MARK}"></div>'):
        page = f"<html><body>{planted}<header>{ACCOUNT_MARK}</header></body></html>"
        out = with_account(page, SIGNED_IN).decode()
        assert planted in out
        assert out.index(planted) < out.index('class="pdt-account"') < out.index("</header>")


def test_a_body_tag_in_a_script_is_not_a_place():
    page = '<html><head><script>const s = "<body>";</script></head><body><main>Hi</main></body></html>'
    out = with_account(page, SIGNED_IN).decode()
    assert '<script>const s = "<body>";</script>' in out
    assert out.index("<body><style>") < out.index("<main>")


def test_a_plain_dict_finds_a_header_in_any_case(monkeypatch):
    assert current_user({"X-Goog-Authenticated-User-EMAIL": "accounts.google.com:bo@example.com"}) \
        == "bo@example.com"
    monkeypatch.setenv(AZURE_APP_ENV, "pdt-site-0a1b2c3")
    assert current_user({"X-Ms-Client-Principal": principal(("preferred_username", "cy@example.com"))}) \
        == "cy@example.com"


def principal(*claims):
    return base64.b64encode(json.dumps({"claims": [
        {"typ": typ, "val": val} for typ, val in claims]}).encode()).decode()


UPN = "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn"
EMAIL = "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress"
NAME_HEADER = "X-MS-CLIENT-PRINCIPAL-NAME"


def test_the_azure_claims_name_the_visitor_only_behind_the_azure_gate(monkeypatch):
    headers = {AZURE_CLAIMS_HEADER: principal(("preferred_username", "bo@example.com")),
               IAP_EMAIL_HEADER: "accounts.google.com:cy@example.com"}
    assert current_user(headers) == "cy@example.com"
    assert current_user({AZURE_CLAIMS_HEADER: headers[AZURE_CLAIMS_HEADER]}) == ""
    monkeypatch.setenv(AZURE_APP_ENV, "pdt-site-0a1b2c3")
    assert current_user(headers) == "bo@example.com"
    assert current_user({IAP_EMAIL_HEADER: "accounts.google.com:cy@example.com"}) == ""


@pytest.mark.parametrize("claims, user", (
    ((("name", "Bo Lee"), (UPN, "upn@example.com"), ("email", "mail@example.com"),
      ("preferred_username", " bo@example.com ")), "bo@example.com"),
    (((UPN, "upn@example.com"), (EMAIL, "mail@example.com")), "upn@example.com"),
    ((("name", "Bo Lee"), ("upn", "upn@example.com")), "upn@example.com"),
))
def test_the_azure_gate_names_the_visitor_by_the_sign_in_name_in_the_claims(monkeypatch, claims,
                                                                            user):
    monkeypatch.setenv(AZURE_APP_ENV, "pdt-site-0a1b2c3")
    headers = Message()
    headers[AZURE_CLAIMS_HEADER] = principal(*claims)
    assert current_user(headers) == user
    assert current_user({AZURE_CLAIMS_HEADER.lower(): principal(*claims)}) == user


def test_a_display_name_or_an_email_claim_names_no_one(monkeypatch):
    monkeypatch.setenv(AZURE_APP_ENV, "pdt-site-0a1b2c3")
    readable = principal(("preferred_username", "bo@example.com"))
    for value in (principal(("name", "admin@example.com"), ("email", "admin@example.com"),
                            (EMAIL, "admin@example.com")),
                  readable[:-6], "not base64!", base64.b64encode(b"[1]").decode(),
                  base64.b64encode(b'{"claims": ["x"]}').decode(),
                  base64.b64encode(b"\xff").decode()):
        assert current_user({AZURE_CLAIMS_HEADER: value, NAME_HEADER: "admin@example.com"}) == ""
    assert current_user({NAME_HEADER: "admin@example.com"}) == ""


def test_a_claim_that_cannot_be_read_leaves_the_others(monkeypatch):
    monkeypatch.setenv(AZURE_APP_ENV, "pdt-site-0a1b2c3")
    value = base64.b64encode(json.dumps({"claims": [
        "x", None, {"typ": "email"}, {"typ": "upn", "val": "bo@example.com"}]}).encode()).decode()
    assert current_user({AZURE_CLAIMS_HEADER: value}) == "bo@example.com"


def test_on_azure_sign_out_ends_the_container_apps_session(monkeypatch):
    monkeypatch.setenv(AZURE_APP_ENV, "pdt-site-0a1b2c3")
    block = account_html({AZURE_CLAIMS_HEADER: principal(("preferred_username", "bo@example.com"))})
    assert "bo@example.com" in block
    assert f'class="pdt-account-signout" href="{AZURE_SIGN_OUT_PATH}"' in block
    assert SIGN_OUT_PATH not in block
    assert "Microsoft" in block and "Google" not in block
