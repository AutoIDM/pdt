import base64
import datetime
import io
import json
import urllib.error

import pytest

from pdt import entra_signin as entra

TENANT = "11111111-2222-3333-4444-555555555555"


def test_the_tenant_of_a_domain_comes_from_the_public_sign_in_metadata(monkeypatch):
    def urlopen(url, timeout):
        if url == f"{entra.LOGIN}/contoso.com/v2.0/.well-known/openid-configuration":
            return io.BytesIO(json.dumps(
                {"issuer": f"https://login.microsoftonline.com/{TENANT}/v2.0"}).encode())
        raise urllib.error.HTTPError(url, 400, "Bad Request", {}, None)

    monkeypatch.setattr(entra.urllib.request, "urlopen", urlopen)
    assert entra.tenant_of("contoso.com") == TENANT
    assert entra.tenant_of("no-tenant.example") == ""


def test_the_tenant_of_a_graph_token_is_its_tid_claim():
    claims = base64.urlsafe_b64encode(json.dumps({"tid": TENANT.upper()}).encode()).decode()
    assert entra.token_tenant(f"e30.{claims.rstrip('=')}.c2ln") == TENANT
    assert entra.token_tenant("not a token") == ""


def test_only_one_security_group_may_answer_to_a_name(monkeypatch, capsys):
    answers = {"Sales": [{"id": "g-1", "securityEnabled": True}],
               "Team": [{"id": "g-2", "securityEnabled": False}],
               "All": [{"id": "g-3", "securityEnabled": True}, {"id": "g-4", "securityEnabled": True}]}

    def graph(token, method, path, body=None):
        name = next(name for name in answers if f"%27{name}%27" in path)
        return {"value": answers[name]}

    monkeypatch.setattr(entra, "graph", graph)
    assert entra.group_id("t", "Sales") == "g-1"
    with pytest.raises(SystemExit):
        entra.group_id("t", "Team")
    assert "Team is not a security group" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        entra.group_id("t", "All")
    assert "All names 2 groups" in " ".join(capsys.readouterr().out.split())


def test_a_client_secret_is_usable_until_30_days_before_it_ends():
    now = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    application = {"passwordCredentials": [
        {"keyId": "late", "endDateTime": "2026-03-01T00:00:00Z"},
        {"keyId": "soon", "endDateTime": "2026-01-20T00:00:00Z"}]}
    assert entra.secret_usable(application, "late", now)
    assert not entra.secret_usable(application, "soon", now)
    assert not entra.secret_usable(application, "gone", now)


def test_a_plan_installs_no_azure_cli_and_signs_in_to_nothing(monkeypatch):
    monkeypatch.setattr(entra, "script_ready", lambda script: False)
    monkeypatch.setattr(entra, "az", lambda *args, capture=True: pytest.fail("ran az"))
    assert entra.graph_token(TENANT, plan_only=True) == ""
