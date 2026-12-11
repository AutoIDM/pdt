from email.message import Message

from pdt.utils.auth import AZURE_APP_ENV, ENTRA_NAME_HEADER, IAP_EMAIL_HEADER, current_user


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


def test_the_google_email_claim_names_the_visitor_behind_the_azure_gate(monkeypatch):
    import base64
    import json

    claims = {"auth_typ": "google", "claims": [
        {"typ": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
         "val": "bo@example.com"}]}
    headers = {"X-MS-CLIENT-PRINCIPAL-IDP": "google", ENTRA_NAME_HEADER: "Bo",
               "X-MS-CLIENT-PRINCIPAL": base64.b64encode(json.dumps(claims).encode()).decode()}
    monkeypatch.setenv(AZURE_APP_ENV, "pdt-site-0a1b2c3")
    assert current_user(headers) == "bo@example.com"
    assert current_user({**headers, "X-MS-CLIENT-PRINCIPAL": "not base64"}) == "Bo"
    assert current_user({**headers, "X-MS-CLIENT-PRINCIPAL-IDP": "aad"}) == "Bo"
