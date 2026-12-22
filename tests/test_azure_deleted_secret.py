import subprocess

import pytest

from pdt import deploy_azure

URI = "https://pdt-abc.vault.azure.net/secrets/pdt-report-env/2"
WRITE = ({"vault": "pdt-abc"}, "pdt-report-env", {"TOKEN": "x"}, '{"TOKEN": "x"}', None, "report")


class Vault:
    """A Key Vault with one soft-deleted secret, which refuses a write to that name."""

    def __init__(self, app: str):
        self.tags = {"managed-by": "pdt", "pdt-app": app}
        self.state = "deleted"
        self.written = False

    def az(self, *args):
        action = args[2]
        if action == "show-deleted" and self.state == "deleted":
            return self.answer(f'{{"tags": {self.tags}}}'.replace("'", '"'))
        if action == "recover":
            self.state = "recovering"
            return self.answer("")
        if action == "show" and self.state != "deleted":
            ready, self.state = self.state == "live", "live"
            return self.answer(f'"{URI}"') if ready else self.answer("SecretNotFound", 3)
        if action == "set" and self.state == "live":
            self.written = True
            return self.answer(URI)
        return self.answer("(Conflict) ObjectIsDeletedButRecoverable", 1)

    @staticmethod
    def answer(text: str, code: int = 0):
        return subprocess.CompletedProcess([], code, *(("", text) if code else (text, "")))


@pytest.fixture
def vault(monkeypatch):
    vault = Vault("report")
    monkeypatch.setattr(deploy_azure, "az", vault.az)
    monkeypatch.setattr(deploy_azure.time, "sleep", lambda seconds: None)
    return vault


def test_a_write_recovers_the_apps_own_soft_deleted_secret(vault):
    uri = deploy_azure.ensure_secret(*WRITE)
    assert uri == URI.rsplit("/", 1)[0]
    assert vault.written


def test_a_soft_deleted_secret_of_something_else_stays_deleted(vault, capsys):
    vault.tags = {"team": "finance"}
    with pytest.raises(SystemExit):
        deploy_azure.ensure_secret(*WRITE)
    assert vault.state == "deleted"
    assert "not owned by PDT app report" in " ".join(capsys.readouterr().out.split())
