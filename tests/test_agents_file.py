import hashlib

import pytest

from pdt import agents_file, cli, scaffold

# Lines that pdt 0.1.19 wrote, before AGENTS.md had markers.
UNMARKED = """\
# AGENTS.md

This folder is a pdt project: a set of apps—scheduled jobs (`app_profile: job`, the default) and web apps (`app_profile: web`). Every folder holding a `pdt.yml` and a `run.py` is a Python app; a folder holding a `pdt.yml` and `.ps1` files with no `run.py` is a PowerShell job; a web app folder may hold a `Dockerfile` and `pdt.yml` with no `run.py`. The `pdt.yml` at the top of the project holds settings shared by every app.

## Working here

- Start a new app with `pdt new <name> --from <example>`; `pdt examples` lists the starting points. Do not copy an app folder by hand.
"""


def run_cli(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["pdt", *argv])
    return cli.main()


def test_a_command_updates_an_unmarked_file_once(project, monkeypatch, capsys):
    path = project / "AGENTS.md"
    path.write_text(UNMARKED, encoding="utf-8")
    run_cli(monkeypatch, "list")
    assert path.read_text(encoding="utf-8") == agents_file.block()
    assert "Updated AGENTS.md" in capsys.readouterr().out
    run_cli(monkeypatch, "list")
    assert "AGENTS.md" not in capsys.readouterr().out


def test_lines_the_user_added_or_changed_in_an_unmarked_file_move_below_the_block():
    changed = UNMARKED.replace("Do not copy an app folder by hand.", "Copy `template/`.")
    text = agents_file.updated(changed + "\n## Our team\n\n- Ask Ada first.\n")
    assert text == (agents_file.block() + "\n- Start a new app with `pdt new <name> --from "
                    "<example>`; `pdt examples` lists the starting points. Copy `template/`.\n"
                    "\n## Our team\n\n- Ask Ada first.\n")
    assert agents_file.updated(text) == text


def test_an_older_block_is_replaced_and_the_text_around_it_stays():
    text = "# Ours\n\n<!-- pdt:begin 100 old -->\nold rules\n<!-- pdt:end -->\n\n- Ask Ada first.\n"
    assert agents_file.updated(text) == (
        f"# Ours\n\n{agents_file.block()}\n- Ask Ada first.\n")


@pytest.mark.parametrize("text", [
    "# AGENTS.md\n\nOur own rules.\n",
    f"<!-- pdt:begin {scaffold.AGENTS_ID + 1} new -->\nnewer rules\n<!-- pdt:end -->\n",
    "<!-- pdt:begin 100 old -->\nold rules, and no end line\n",
], ids=["not from pdt", "from a newer pdt", "no end marker"])
def test_a_file_pdt_must_not_change_stays_as_it_is(text):
    assert agents_file.updated(text) == text


def test_a_windows_file_keeps_its_line_endings_and_becomes_utf_8(project):
    path = project / "AGENTS.md"
    path.write_bytes(UNMARKED.replace("\n", "\r\n").encode("cp1252"))
    agents_file.refresh(project)
    assert path.read_bytes() == agents_file.block().replace("\n", "\r\n").encode()


def test_a_deploy_plan_leaves_the_file_and_a_missing_file_stays_missing(project, monkeypatch):
    monkeypatch.setattr(cli, "cmd_deploy", lambda args: 0)
    path = project / "AGENTS.md"
    run_cli(monkeypatch, "list")
    assert not path.exists()
    path.write_text(UNMARKED, encoding="utf-8")
    assert run_cli(monkeypatch, "deploy", "--all", "--plan") == 0
    assert path.read_text(encoding="utf-8") == UNMARKED


def test_agents_id_moves_with_the_text():
    text = hashlib.sha256(scaffold.AGENTS_TEXT.encode()).hexdigest()[:12]
    assert (scaffold.AGENTS_ID, text) == (1797952640, "1d207ac063ac"), (
        "AGENTS_TEXT changed: set AGENTS_ID to the output of `date -u +%s`, and both values here. "
        "A pdt that has the same id and another text overwrites this one in a shared project.")
