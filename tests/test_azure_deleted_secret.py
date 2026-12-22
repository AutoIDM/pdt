import json
import subprocess

import pytest

from pdt import console, deploy_azure

URI = "https://pdt-abc.vault.azure.net/secrets/pdt-report-env/1"


class Vault:
    """A Key Vault with one soft-deleted secret, which refuses a write to that name until the
    secret is purged. It still lists the secret once after the purge starts."""

    def __init__(self):
        self.tags = {"managed-by": "pdt", "pdt-app": "report"}
        self.state = "deleted"

    def az(self, *args):
        action = args[2]
        if action == "show-deleted" and self.state in ("deleted", "purging"):
            self.state = "purged" if self.state == "purging" else self.state
            return self.answer(json.dumps({"tags": self.tags}))
        if action == "purge":
            self.state = "purging"
            return self.answer("")
        if action == "set" and self.state == "purged":
            self.state = "written"
            return self.answer(URI)
        return self.answer("(Conflict) ObjectIsDeletedButRecoverable", 1)

    @staticmethod
    def answer(text: str, code: int = 0):
        return subprocess.CompletedProcess([], code, *(("", text) if code else (text, "")))


@pytest.fixture
def vault(monkeypatch):
    vault = Vault()
    monkeypatch.setattr(deploy_azure, "az", vault.az)
    monkeypatch.setattr(deploy_azure.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(deploy_azure, "can_prompt", lambda interactive: True)
    monkeypatch.setattr(console, "confirm", lambda question: pytest.fail("pdt asked"))
    return vault


def write(assume_yes=False):
    return deploy_azure.ensure_secret({"vault": "pdt-abc"}, "pdt-report-env", {"TOKEN": "x"},
                                      '{"TOKEN": "x"}', None, "report", assume_yes)


def test_yes_purges_the_deleted_secret_and_the_write_goes_on(vault, monkeypatch):
    monkeypatch.setattr(console, "confirm", lambda question: True)
    assert write() == URI.rsplit("/", 1)[0]
    assert vault.state == "written"


@pytest.mark.parametrize("terminal, assume_yes", [(True, False), (True, True), (False, False)],
                         ids=["the answer is no", "--yes", "no terminal"])
def test_without_a_yes_the_secret_stays_and_the_deploy_fails(vault, monkeypatch, capsys, terminal,
                                                             assume_yes):
    monkeypatch.setattr(deploy_azure, "can_prompt", lambda interactive: terminal)
    if terminal and not assume_yes:
        monkeypatch.setattr(console, "confirm", lambda question: False)
    with pytest.raises(SystemExit) as stopped:
        write(assume_yes)
    assert stopped.value.code == 1
    assert vault.state == "deleted"
    assert ("pdt az keyvault secret purge --vault-name pdt-abc --name pdt-report-env"
            in " ".join(capsys.readouterr().out.split()))


def test_a_deleted_secret_of_something_else_is_never_purged(vault, capsys):
    vault.tags = {"team": "finance"}
    with pytest.raises(SystemExit):
        write()
    assert vault.state == "deleted"
    assert "not owned by PDT app report" in " ".join(capsys.readouterr().out.split())
