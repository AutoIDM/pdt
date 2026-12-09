import base64
import json
from email.message import Message

import pytest

from pdt.utils.auth import (
    AZURE_APP_ENV, AZURE_CLAIMS_HEADER, IAP_EMAIL_HEADER, IAP_JWT_HEADER, current_user)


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


def iap_token(claims: dict) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJFUzI1NiJ9.{payload}.c2ln"


def test_behind_microsoft_sign_in_on_google_cloud_the_iap_token_names_the_visitor(monkeypatch):
    google = "accounts.google.com:cy@example.com"
    workforce = iap_token({"identity_source": "WORKFORCE_IDENTITY", "email": "bo@contoso.com"})
    assert current_user({IAP_JWT_HEADER: workforce, IAP_EMAIL_HEADER: google}) == "bo@contoso.com"
    assert current_user({IAP_JWT_HEADER: workforce}) == "bo@contoso.com"
    assert current_user({IAP_JWT_HEADER: iap_token({"email": "dee@example.com"}),
                         IAP_EMAIL_HEADER: google}) == "cy@example.com"
    assert current_user({IAP_JWT_HEADER: "not a token", IAP_EMAIL_HEADER: google}) \
        == "cy@example.com"
    azure = principal(("preferred_username", "admin@example.com"))
    assert current_user({IAP_JWT_HEADER: workforce, AZURE_CLAIMS_HEADER: azure}) == "bo@contoso.com"
    monkeypatch.setenv(AZURE_APP_ENV, "pdt-site-0a1b2c3")
    assert current_user({IAP_JWT_HEADER: workforce}) == ""
