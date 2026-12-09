import base64
import json
from email.message import Message

from pdt.utils.auth import (
    AZURE_APP_ENV, ENTRA_NAME_HEADER, IAP_EMAIL_HEADER, IAP_JWT_HEADER, current_user)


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


def iap_token(claims: dict) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJFUzI1NiJ9.{payload}.c2ln"


def test_behind_microsoft_sign_in_on_google_cloud_the_iap_token_names_the_visitor():
    google = "accounts.google.com:cy@example.com"
    workforce = iap_token({"identity_source": "WORKFORCE_IDENTITY", "email": "bo@contoso.com"})
    assert current_user({IAP_JWT_HEADER: workforce, IAP_EMAIL_HEADER: google}) == "bo@contoso.com"
    assert current_user({IAP_JWT_HEADER: workforce}) == "bo@contoso.com"
    assert current_user({IAP_JWT_HEADER: iap_token({"email": "dee@example.com"}),
                         IAP_EMAIL_HEADER: google}) == "cy@example.com"
    assert current_user({IAP_JWT_HEADER: "not a token", IAP_EMAIL_HEADER: google}) \
        == "cy@example.com"
