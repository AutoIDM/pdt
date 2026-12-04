import subprocess

from pdt import deploy_aws


def probe_answers(monkeypatch, code):
    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, code)

    monkeypatch.setattr(deploy_aws.subprocess, "run", run)


def test_a_cached_aws_cli_runs_offline_without_a_word(monkeypatch, capsys):
    probe_answers(monkeypatch, 0)
    assert deploy_aws.aws_cli() == ["uvx", "--offline", "--from", deploy_aws.AWS_CLI_V2, "aws"]
    assert capsys.readouterr().out == ""


def test_the_first_aws_cli_call_installs_it_online(monkeypatch, capsys):
    probe_answers(monkeypatch, 1)
    assert deploy_aws.aws_cli() == ["uvx", "--from", deploy_aws.AWS_CLI_V2, "aws"]
    assert "Installing the AWS CLI" in capsys.readouterr().out
