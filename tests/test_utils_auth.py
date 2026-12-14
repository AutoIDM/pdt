import io
import json
import time
from email.message import Message

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from pdt.utils import auth
from pdt.utils.auth import IAP_AUDIENCE_ENV, IAP_EMAIL_HEADER, IAP_ISSUER, IAP_JWT_HEADER, current_user

AUDIENCE = "/projects/123456789/locations/europe-west1/services/pdt-dashboard"
IAP_KEY = ec.generate_private_key(ec.SECP256R1())


def token(key=IAP_KEY, kid="iap-1", **claims):
    now = int(time.time())
    payload = {"iss": IAP_ISSUER, "aud": AUDIENCE, "iat": now, "exp": now + 600,
               "sub": "accounts.google.com:1", "email": "bo@example.com", **claims}
    return jwt.encode(payload, key, algorithm="ES256", headers={"kid": kid})


@pytest.fixture
def fetches(monkeypatch):
    jwk = {**jwt.algorithms.ECAlgorithm.to_jwk(IAP_KEY.public_key(), as_dict=True),
           "kid": "iap-1", "alg": "ES256", "use": "sig"}
    urls = []

    def urlopen(url, timeout):
        urls.append(url)
        return io.BytesIO(json.dumps({"keys": [jwk]}).encode())

    monkeypatch.setattr(auth, "_keys", {})
    monkeypatch.setattr(auth.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv(IAP_AUDIENCE_ENV, AUDIENCE)
    return urls


def test_a_valid_iap_token_names_the_visitor(fetches):
    headers = Message()
    headers[IAP_JWT_HEADER] = token()
    assert current_user(headers) == "bo@example.com"
    assert current_user({IAP_JWT_HEADER.lower(): token(email="cy@example.com")}) == "cy@example.com"
    assert fetches == [auth.IAP_KEYS_URL]


@pytest.mark.parametrize("bad", [
    token(key=ec.generate_private_key(ec.SECP256R1())),
    token(aud="/projects/123456789/locations/europe-west1/services/pdt-other"),
    token(iss="https://example.com"),
    token(iat=int(time.time()) - 1200, exp=int(time.time()) - 600),
    "not.a.token",
], ids=["signature", "audience", "issuer", "expired", "malformed"])
def test_a_bad_token_names_no_one(fetches, bad):
    assert current_user({IAP_JWT_HEADER: bad}) == ""


def test_the_email_header_alone_names_no_one(fetches):
    assert current_user({IAP_EMAIL_HEADER: "accounts.google.com:admin@example.com"}) == ""
    assert current_user({}) == ""
    assert fetches == []


def test_a_local_run_has_no_audience_so_no_user(fetches, monkeypatch):
    monkeypatch.delenv(IAP_AUDIENCE_ENV)
    assert current_user({IAP_JWT_HEADER: token()}) == ""
    assert fetches == []


def test_an_unknown_key_id_reads_the_keys_again(fetches):
    assert current_user({IAP_JWT_HEADER: token()}) == "bo@example.com"
    assert current_user({IAP_JWT_HEADER: token()}) == "bo@example.com"
    assert current_user({IAP_JWT_HEADER: token(kid="iap-2")}) == ""
    assert fetches == [auth.IAP_KEYS_URL, auth.IAP_KEYS_URL]
