import base64
import json
from email.message import Message

import pytest

from pdt.utils.auth import (
    AZURE_APP_ENV, AZURE_CLAIMS_HEADER, ENTRA_NAME_HEADER, IAP_EMAIL_HEADER, current_user)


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


def test_the_entra_header_names_the_visitor_only_behind_the_azure_gate(monkeypatch):
    headers = {ENTRA_NAME_HEADER: "bo@example.com",
               IAP_EMAIL_HEADER: "accounts.google.com:cy@example.com"}
    assert current_user(headers) == "cy@example.com"
    assert current_user({ENTRA_NAME_HEADER: "bo@example.com"}) == ""
    monkeypatch.setenv(AZURE_APP_ENV, "pdt-site-0a1b2c3")
    assert current_user(headers) == "bo@example.com"
    assert current_user({IAP_EMAIL_HEADER: "accounts.google.com:cy@example.com"}) == ""


def principal(*claims):
    return base64.b64encode(json.dumps({"claims": [
        {"typ": typ, "val": val} for typ, val in claims]}).encode()).decode()


UPN = "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn"
EMAIL = "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress"


@pytest.mark.parametrize("claims, user", (
    ((("name", "Bo Lee"), (UPN, "upn@example.com"), ("email", "mail@example.com"),
      ("preferred_username", "bo@example.com")), "bo@example.com"),
    (((UPN, "upn@example.com"), (EMAIL, " mail@example.com ")), "mail@example.com"),
    ((("name", "Bo Lee"), ("upn", "upn@example.com")), "upn@example.com"),
))
def test_the_azure_gate_names_the_visitor_by_the_email_in_the_claims(monkeypatch, claims, user):
    monkeypatch.setenv(AZURE_APP_ENV, "pdt-site-0a1b2c3")
    headers = Message()
    headers[AZURE_CLAIMS_HEADER] = principal(*claims)
    headers[ENTRA_NAME_HEADER] = "Bo Lee"
    assert current_user(headers) == user
    assert current_user({AZURE_CLAIMS_HEADER.lower(): principal(*claims),
                         ENTRA_NAME_HEADER.lower(): "Bo Lee"}) == user


def test_claims_with_no_email_or_that_cannot_be_read_leave_the_name_header(monkeypatch):
    monkeypatch.setenv(AZURE_APP_ENV, "pdt-site-0a1b2c3")
    readable = principal(("email", "bo@example.com"))
    assert current_user({AZURE_CLAIMS_HEADER: readable, ENTRA_NAME_HEADER: "Bo Lee"}) \
        == "bo@example.com"
    for value in (principal(("name", "Bo Lee"), ("email", "")), readable[:-6], "not base64!",
                  base64.b64encode(b"[1]").decode(),
                  base64.b64encode(b'{"claims": ["x"]}').decode()):
        assert current_user({AZURE_CLAIMS_HEADER: value, ENTRA_NAME_HEADER: "Bo Lee"}) == "Bo Lee"
