import hashlib
import importlib
import pkgutil

import pytest
import yaml

from conftest import add_app
from pdt import cli, migrations, scaffold
from pdt.config import ConfigError, validate
from pdt.migrations.base import Done, Migration

OLD_WEB_APP = "app_profile: web\nweb:\n  resources:\n    cpu: 2\n    timeout: 60\n"


def stamp(project):
    return yaml.safe_load((project / "pdt.yml").read_text()).get("pdt_migration")


def run_cli(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["pdt", *argv])
    return cli.main()


def test_each_migration_module_is_named_for_its_id():
    modules = sorted(info.name for info in pkgutil.iter_modules(migrations.__path__))
    assert modules == sorted(["base", *(str(migration.id) for migration in migrations.MIGRATIONS)])
    ids = [migration.id for migration in migrations.MIGRATIONS]
    assert ids == sorted(set(ids))
    assert all(0 < migration_id < 2**63 for migration_id in ids)
    assert migrations.NEWEST == ids[-1]


def test_each_migration_says_what_it_did_and_shows_the_old_and_new_shape():
    for migration in migrations.MIGRATIONS:
        module = importlib.import_module(f"pdt.migrations.{migration.id}")
        assert migration.summary and migration.summary.endswith(".")
        assert "Old shape" in module.__doc__ and "New shape" in module.__doc__, migration.id


def test_a_change_of_the_agents_text_comes_with_a_new_migration():
    migration_id, text = 1798144807, "3165b3650dfa"
    assert hashlib.sha256(scaffold.AGENTS_TEXT.encode()).hexdigest()[:12] == text, (
        "AGENTS_TEXT changed, so projects need a new migration that writes it. Add one the way "
        f"{migration_id} does it, then set its id and the new hash here. Never rename or change a "
        "migration that is on main.")
    assert migration_id in [migration.id for migration in migrations.MIGRATIONS]


def test_a_project_without_pdt_migration_moves_to_the_newest_and_records_it_quietly(project,
                                                                                    capsys):
    (project / "pdt.yml").write_text("# My project.\n\nplatform:\n  provider: google-cloud\n")
    assert migrations.project_stamp(project) == 0
    assert migrations.run(project) == list(migrations.MIGRATIONS)
    assert (project / "pdt.yml").read_text() == (
        f"# My project.\n\n{migrations.COMMENT}\npdt_migration: {migrations.NEWEST}\n\n"
        "platform:\n  provider: google-cloud\n")
    assert capsys.readouterr().out == ""
    assert migrations.run(project) == []
    assert migrations.pending(project) == []


def test_a_project_on_the_newest_settings_is_not_touched(project):
    (project / "pdt.yml").write_text(f"pdt_migration: {migrations.NEWEST}\nplatform: {{}}\n")
    before = (project / "pdt.yml").stat().st_mtime_ns
    assert migrations.run(project) == []
    assert (project / "pdt.yml").stat().st_mtime_ns == before
    assert not (project / "pdt.yml.lock").exists()


@pytest.mark.parametrize("value, words", [
    ("9223372036854775807", "a newer pdt moved this project's settings"),
    ('"1797609708"', "pdt_migration must be the id of a pdt migration"),
    ("-1", "pdt_migration must be the id of a pdt migration"),
    ("true", "pdt_migration must be the id of a pdt migration"),
])
def test_a_pdt_migration_this_pdt_cannot_read_stops_every_command(project, value, words):
    (project / "pdt.yml").write_text(f"pdt_migration: {value}\n")
    with pytest.raises(ConfigError, match=words):
        migrations.run(project)
    assert any(words in problem for problem in validate())


def fake(migration_id, notes=(), changed=()):
    calls = []

    def run(project, write):
        calls.append(write)
        return Done(changed=[project / name for name in changed], notes=list(notes))
    return Migration(migration_id, f"moved for {migration_id}", run), calls


def test_pdt_stops_at_a_migration_that_cannot_finish_and_tries_again_later(project, monkeypatch,
                                                                         capsys):
    first, _ = fake(100)
    stuck, _ = fake(200, notes=["pdt.yml: line 3: cannot move this"])
    last, last_calls = fake(300)
    monkeypatch.setattr(migrations, "MIGRATIONS", (first, stuck, last))
    monkeypatch.setattr(migrations, "NEWEST", 300)
    assert migrations.run(project) == [first]
    assert stamp(project) == 100
    assert last_calls == []
    out = " ".join(capsys.readouterr().out.split())
    assert "pdt.yml: line 3: cannot move this" in out
    assert "once you fix the above" in out


def test_a_plan_changes_nothing_and_stops_only_when_a_file_would_move(project, monkeypatch):
    quiet, quiet_calls = fake(100)
    monkeypatch.setattr(migrations, "MIGRATIONS", (quiet,))
    assert migrations.run(project, plan=True) == []
    assert quiet_calls == [False]
    assert stamp(project) is None
    moving, _ = fake(100, changed=["pdt.yml"])
    monkeypatch.setattr(migrations, "MIGRATIONS", (moving,))
    with pytest.raises(ConfigError, match="Run a pdt command without --plan"):
        migrations.run(project, plan=True)


def test_validate_migrates_first_and_a_deploy_plan_does_not(project, monkeypatch, capsys):
    (project / "pdt.yml").write_text("platform:\n  provider: google-cloud\n")
    add_app(project, "dashboard", OLD_WEB_APP)
    monkeypatch.setattr(cli, "cmd_deploy", lambda args: 0)
    assert run_cli(monkeypatch, "deploy", "dashboard", "--plan") == 1
    assert "Run a pdt command without --plan" in " ".join(capsys.readouterr().out.split())
    assert (project / "dashboard" / "pdt.yml").read_text() == OLD_WEB_APP
    run_cli(monkeypatch, "validate", "dashboard")
    assert "Migrated dashboard/pdt.yml: Moved cpu and memory" in capsys.readouterr().out
    assert (project / "dashboard" / "pdt.yml").read_text() == (
        "app_profile: web\nweb:\n  timeout: 60\nresources:\n  cpu: 2\n")
    assert stamp(project) == migrations.NEWEST
    assert run_cli(monkeypatch, "deploy", "dashboard", "--plan") == 0


def test_migrate_runs_every_migration_for_a_file_a_branch_brought_back(project, monkeypatch,
                                                                      capsys):
    (project / "pdt.yml").write_text(f"pdt_migration: {migrations.NEWEST}\n")
    add_app(project, "dashboard", OLD_WEB_APP)
    assert run_cli(monkeypatch, "validate", "dashboard") == 1
    assert (project / "dashboard" / "pdt.yml").read_text() == OLD_WEB_APP
    assert "web: 'resources' belongs in the top level of the app's pdt.yml" in " ".join(capsys.readouterr().out.split())
    assert run_cli(monkeypatch, "migrate") == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "Migrated dashboard/pdt.yml: Moved cpu and memory" in out
    assert "This project has the settings this pdt reads." in out
    assert stamp(project) == migrations.NEWEST


def test_a_new_project_starts_on_the_newest_settings(project):
    (project / "pdt.yml").write_text(scaffold.project_yaml({"provider": "aws"}))
    assert stamp(project) == migrations.NEWEST
    assert migrations.pending(project) == []
    assert validate() == []
