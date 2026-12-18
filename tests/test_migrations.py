import pkgutil

import pytest
import yaml

from conftest import add_app
from pdt import cli, migrations, scaffold
from pdt.config import ConfigError, validate
from pdt.migrations.base import Done, Migration

OLD_WEB_APP = "app_profile: web\nweb:\n  resources:\n    cpu: 2\n    timeout: 60\n"


def stamp(project):
    return yaml.safe_load((project / "pdt.yml").read_text()).get("pdt_version")


def run_cli(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["pdt", *argv])
    return cli.main()


def test_each_migration_module_is_listed_once_in_version_order():
    modules = sorted(info.name for info in pkgutil.iter_modules(migrations.__path__)
                     if info.name != "base")
    versions = [migration.version for migration in migrations.MIGRATIONS]
    assert modules == ["v" + version.replace(".", "_") + name[len(version) + 1:]
                       for version, name in zip(versions, modules)]
    assert versions == sorted(versions, key=migrations.version_tuple)
    assert len(set(versions)) == len(versions)
    assert migrations.version_tuple(migrations.BASE_VERSION) < migrations.version_tuple(versions[0])


def test_a_project_without_pdt_version_moves_to_the_newest_and_records_it_quietly(project, capsys):
    (project / "pdt.yml").write_text("# My project.\n\nplatform:\n  provider: google-cloud\n")
    assert migrations.project_version(project) == migrations.BASE_VERSION
    assert migrations.run(project) == list(migrations.MIGRATIONS)
    assert (project / "pdt.yml").read_text() == (
        "# My project.\n\n# The pdt release whose settings this project has. pdt moves it "
        f'forward.\npdt_version: "{migrations.LATEST}"\n\nplatform:\n  provider: google-cloud\n')
    assert capsys.readouterr().out == ""
    assert migrations.run(project) == []
    assert migrations.pending(project) == []


def test_a_project_on_the_newest_settings_is_not_touched(project):
    (project / "pdt.yml").write_text(f'pdt_version: "{migrations.LATEST}"\nplatform: {{}}\n')
    before = (project / "pdt.yml").stat().st_mtime_ns
    assert migrations.run(project) == []
    assert (project / "pdt.yml").stat().st_mtime_ns == before
    assert not (project / "pdt.yml.lock").exists()


@pytest.mark.parametrize("value, words", [
    ('"99.0.0"', "a newer pdt moved this project's settings to those of pdt 99.0.0"),
    ("0.2", "pdt_version must be a pdt release in quotes"),
    ('"next"', "pdt_version must be a pdt release in quotes"),
])
def test_a_pdt_version_this_pdt_cannot_read_stops_every_command(project, value, words):
    (project / "pdt.yml").write_text(f"pdt_version: {value}\n")
    with pytest.raises(ConfigError, match=words):
        migrations.run(project)
    assert any(words in problem for problem in validate())


def fake(version, notes=(), changed=()):
    calls = []

    def run(project, write):
        calls.append(write)
        return Done(changed=[project / name for name in changed], notes=list(notes))
    return Migration(version, f"moved for {version}", run), calls


def test_pdt_stops_at_a_migration_that_cannot_finish_and_tries_again_later(project, monkeypatch,
                                                                         capsys):
    first, _ = fake("0.1.20")
    stuck, _ = fake("0.1.21", notes=["pdt.yml: line 3: cannot move this"])
    last, last_calls = fake("0.1.22")
    monkeypatch.setattr(migrations, "MIGRATIONS", (first, stuck, last))
    monkeypatch.setattr(migrations, "LATEST", "0.1.22")
    assert migrations.run(project) == [first]
    assert stamp(project) == "0.1.20"
    assert last_calls == []
    out = " ".join(capsys.readouterr().out.split())
    assert "pdt.yml: line 3: cannot move this" in out
    assert "once you fix the above" in out


def test_a_plan_changes_nothing_and_stops_only_when_a_file_would_move(project, monkeypatch):
    quiet, quiet_calls = fake("0.1.20")
    monkeypatch.setattr(migrations, "MIGRATIONS", (quiet,))
    assert migrations.run(project, plan=True) == []
    assert quiet_calls == [False]
    assert stamp(project) is None
    moving, _ = fake("0.1.20", changed=["pdt.yml"])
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
    assert "Migrated dashboard/pdt.yml to pdt 0.1.20" in capsys.readouterr().out
    assert (project / "dashboard" / "pdt.yml").read_text() == (
        "app_profile: web\nweb:\n  timeout: 60\nresources:\n  cpu: 2\n")
    assert stamp(project) == migrations.LATEST
    assert run_cli(monkeypatch, "deploy", "dashboard", "--plan") == 0


def test_migrate_from_an_older_release_moves_a_file_a_branch_brought_back(project, monkeypatch,
                                                                          capsys):
    (project / "pdt.yml").write_text(f'pdt_version: "{migrations.LATEST}"\n')
    add_app(project, "dashboard", OLD_WEB_APP)
    assert run_cli(monkeypatch, "migrate") == 0
    assert "the newest this pdt reads" in " ".join(capsys.readouterr().out.split())
    assert (project / "dashboard" / "pdt.yml").read_text() == OLD_WEB_APP
    assert run_cli(monkeypatch, "migrate", "--from", "0.1.19") == 0
    assert "Migrated dashboard/pdt.yml to pdt 0.1.20" in capsys.readouterr().out
    assert stamp(project) == migrations.LATEST
    assert run_cli(monkeypatch, "migrate", "--from", "soon") == 1


def test_a_new_project_starts_on_the_newest_settings(project):
    (project / "pdt.yml").write_text(scaffold.project_yaml({"provider": "aws"}))
    assert stamp(project) == migrations.LATEST
    assert migrations.pending(project) == []
    assert validate() == []
