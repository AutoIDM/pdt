import importlib

import pytest
import yaml

from conftest import add_app
from pdt import cli, migrations
from pdt.config import ConfigError, find_apps, merged_app
from pdt.migrations.base import Done

# A module name that starts with a digit takes import_module, not an import statement.
RENAME = importlib.import_module("pdt.migrations.1797610251")
WEB_RESOURCES = 1797609708


def stamp(project):
    return yaml.safe_load((project / "pdt.yml").read_text()).get("pdt_migration")


def before_the_rename(project):
    (project / "pdt.yml").write_text(
        f"pdt_migration: {WEB_RESOURCES}\nplatform:\n  provider: azure\n")


def test_an_app_config_yml_becomes_its_pdt_yml(project, capsys):
    before_the_rename(project)
    folder = add_app(project, "report")
    (folder / "config.yml").write_bytes(b"# nightly\r\nschedule: daily\r\n")
    assert 1797610251 in [m.id for m in migrations.run(project)]
    assert not (folder / "config.yml").exists()
    assert (folder / "pdt.yml").read_bytes() == b"# nightly\r\nschedule: daily\r\n"
    assert merged_app("report")["schedule"] == "daily"
    assert stamp(project) == migrations.NEWEST
    out = " ".join(capsys.readouterr().out.split())
    assert "Migrated report/config.yml: Renamed config.yml to pdt.yml." in out


def test_a_second_run_changes_nothing(project):
    before_the_rename(project)
    folder = add_app(project, "report")
    (folder / "config.yml").write_text("schedule: daily\n")
    assert RENAME.run(project, True).changed == [folder / "config.yml"]
    assert RENAME.run(project, True) == Done()
    assert (folder / "pdt.yml").read_text() == "schedule: daily\n"


def test_a_web_app_found_only_by_its_dockerfile_and_config_yml_is_renamed(project):
    before_the_rename(project)
    folder = project / "site"
    folder.mkdir()
    (folder / "Dockerfile").write_text("FROM scratch\n")
    (folder / "config.yml").write_text("app_profile: web\n")
    assert find_apps() == []
    migrations.run(project)
    assert (folder / "pdt.yml").read_text() == "app_profile: web\n"
    assert find_apps() == ["site"]


def test_a_folder_with_both_files_keeps_both_and_gets_a_note(project, capsys):
    before_the_rename(project)
    folder = add_app(project, "report", "schedule: daily\n")
    (folder / "config.yml").write_text("schedule: weekly\n")
    assert 1797610251 not in [m.id for m in migrations.run(project)]
    assert (folder / "pdt.yml").read_text() == "schedule: daily\n"
    assert (folder / "config.yml").read_text() == "schedule: weekly\n"
    assert stamp(project) < 1797610251
    out = " ".join(capsys.readouterr().out.split())
    assert ("report/config.yml: report holds both pdt.yml and config.yml, and pdt reads only "
            "report/pdt.yml; move what you need from config.yml into pdt.yml, then delete "
            "config.yml") in out


def test_a_folder_that_is_no_app_keeps_its_config_yml(project):
    (project / "notes").mkdir()
    (project / "notes" / "config.yml").write_text("a: 1\n")
    assert RENAME.run(project, True) == Done()
    assert (project / "notes" / "config.yml").exists()


def test_a_plan_refuses_while_a_rename_is_due_and_renames_nothing(project):
    before_the_rename(project)
    folder = add_app(project, "report")
    (folder / "config.yml").write_text("schedule: daily\n")
    with pytest.raises(ConfigError, match="Run a pdt command without --plan"):
        migrations.run(project, plan=True)
    assert (folder / "config.yml").exists()
    assert not (folder / "pdt.yml").exists()
    assert stamp(project) == WEB_RESOURCES


def test_an_older_migration_edits_the_config_yml_before_the_rename(project, capsys):
    (project / "pdt.yml").write_text("platform:\n  provider: google-cloud\n")
    folder = add_app(project, "dashboard")
    (folder / "config.yml").write_text(
        "app_profile: web\nweb:\n  resources:\n    cpu: 2\n    timeout: 60\n")
    ran = [m.id for m in migrations.run(project)]
    assert ran.index(WEB_RESOURCES) < ran.index(1797610251)
    assert (folder / "pdt.yml").read_text() == (
        "app_profile: web\nweb:\n  timeout: 60\nresources:\n  cpu: 2\n")
    assert not (folder / "config.yml").exists()
    out = " ".join(capsys.readouterr().out.split())
    assert "Migrated dashboard/config.yml: Moved cpu and memory of web.resources" in out
    assert "Migrated dashboard/config.yml: Renamed config.yml to pdt.yml." in out


def test_pdt_migrate_renames_a_config_yml_a_branch_brought_back(project, monkeypatch):
    (project / "pdt.yml").write_text(f"pdt_migration: {migrations.NEWEST}\n")
    folder = add_app(project, "report")
    (folder / "config.yml").write_text("schedule: daily\n")
    monkeypatch.setattr("sys.argv", ["pdt", "migrate"])
    assert cli.main() == 0
    assert (folder / "pdt.yml").read_text() == "schedule: daily\n"
