import hashlib
import importlib

import pytest

from pdt import cli, migrations, scaffold
from pdt.config import ConfigError

ID = 1798050103
MIGRATION = importlib.import_module(f"pdt.migrations.{ID}")

FROM_PDT_0_1_19 = """\
# AGENTS.md

This folder is a pdt project: a set of apps—scheduled jobs (`app_profile: job`, the default) and web apps (`app_profile: web`). Every folder holding a `pdt.yml` and a `run.py` is a Python app; a folder holding a `pdt.yml` and `.ps1` files with no `run.py` is a PowerShell job; a web app folder may hold a `Dockerfile` and `pdt.yml` with no `run.py`. The `pdt.yml` at the top of the project holds settings shared by every app.

## Working here

- Start a new app with `pdt new <name> --from <example>`; `pdt examples` lists the starting points. Do not copy an app folder by hand.
"""


def test_a_command_moves_an_unmarked_file_to_the_new_text(project, monkeypatch, capsys):
    path = project / "AGENTS.md"
    path.write_text(FROM_PDT_0_1_19, encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["pdt", "list"])
    cli.main()
    assert path.read_text(encoding="utf-8") == scaffold.AGENTS_TEXT
    assert "Migrated AGENTS.md: Updated the rules for AI agents" in capsys.readouterr().out
    assert migrations.pending(project) == []


def test_lines_the_user_added_or_changed_in_an_unmarked_file_move_below_the_markers():
    changed = FROM_PDT_0_1_19.replace("Do not copy an app folder by hand.", "Copy `template/`.")
    text = MIGRATION.updated(changed + "\n## Our team\n\n- Ask Ada first.\n")
    assert text == (scaffold.AGENTS_TEXT + "\n- Start a new app with `pdt new <name> --from "
                    "<example>`; `pdt examples` lists the starting points. Copy `template/`.\n"
                    "\n## Our team\n\n- Ask Ada first.\n")
    assert MIGRATION.updated(text) == text


def test_text_between_the_markers_is_replaced_and_the_text_around_it_stays():
    text = "# Ours\n\n<!-- pdt:begin old -->\nold rules\n<!-- pdt:end -->\n\n- Ask Ada first.\n"
    assert MIGRATION.updated(text) == f"# Ours\n\n{scaffold.AGENTS_TEXT}\n- Ask Ada first.\n"


@pytest.mark.parametrize("deleted", ["<!-- pdt:begin", "<!-- pdt:"], ids=["begin", "both"])
def test_a_deleted_marker_comes_back_without_a_second_copy_of_the_text(deleted):
    text = "\n".join(line for line in scaffold.AGENTS_TEXT.split("\n") if not line.startswith(deleted))
    assert MIGRATION.updated(text + "\n- Ask Ada first.\n") == f"{scaffold.AGENTS_TEXT}\n- Ask Ada first.\n"


@pytest.mark.parametrize("text", [
    "# AGENTS.md\n\nOur own rules.\n",
    "<!-- pdt:begin old -->\nold rules, and no end line\n",
], ids=["not from pdt", "no end marker"])
def test_a_file_pdt_must_not_change_stays_as_it_is(text):
    assert MIGRATION.updated(text) == text


def test_a_windows_file_keeps_its_line_endings_and_becomes_utf_8(project):
    path = project / "AGENTS.md"
    path.write_bytes(FROM_PDT_0_1_19.replace("\n", "\r\n").encode("cp1252"))
    MIGRATION.run(project, True)
    assert path.read_bytes() == scaffold.AGENTS_TEXT.replace("\n", "\r\n").encode()


def test_a_plan_leaves_the_old_file_and_stops_but_a_missing_file_is_fine(project):
    path = project / "AGENTS.md"
    assert migrations.run(project, plan=True) == []
    path.write_text(FROM_PDT_0_1_19, encoding="utf-8")
    with pytest.raises(ConfigError, match="Run a pdt command without --plan"):
        migrations.run(project, plan=True)
    assert path.read_text(encoding="utf-8") == FROM_PDT_0_1_19


def test_the_migration_gets_a_newer_id_when_the_text_changes():
    text = hashlib.sha256(scaffold.AGENTS_TEXT.encode()).hexdigest()[:12]
    assert text == "119a46aca00d", (
        f"AGENTS_TEXT changed, so projects must go through migration {ID} again: rename it and "
        "this file to the output of `date -u +%s`, and set ID, this hash, and its row in "
        "docs/migrations.md.")
