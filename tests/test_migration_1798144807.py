from pdt import cli, migrations, scaffold

BEFORE = 1798050103


def test_a_project_that_went_through_the_earlier_agents_migration_gets_the_new_text(
        project, monkeypatch, capsys):
    (project / "pdt.yml").write_text(f"pdt_migration: {BEFORE}\n")
    path = project / "AGENTS.md"
    old = scaffold.AGENTS_TEXT.replace("Slack, Teams, or email alerts", "Slack or Teams alerts")
    assert old != scaffold.AGENTS_TEXT
    path.write_text(old + "\n- Ask Ada first.\n", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["pdt", "list"])
    cli.main()
    assert path.read_text(encoding="utf-8") == scaffold.AGENTS_TEXT + "\n- Ask Ada first.\n"
    assert "Migrated AGENTS.md: Added email alerts to the rules" in capsys.readouterr().out
    assert migrations.pending(project) == []
