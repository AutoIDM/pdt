import pytest
import yaml

from conftest import add_app
from pdt import cli, migrations
from pdt.config import validate_app
from pdt.migrations import move_web_resources

APP = """\
app_profile: web
web:
  port: 8050
  # how big
  resources:   # sized for the dashboards
    cpu: 2     # two cores
    memory: 4GiB
    # requests
    timeout: 900
    max_instances: 5
  auth:
    provider: google
    allowed_domains: [example.com]
storage:
  read: [warehouse]
"""


def moved(text):
    new, notes = move_web_resources(text)
    assert notes == []
    assert move_web_resources(new) == (new, []), "a second run must change nothing"
    return new


def test_cpu_and_memory_go_to_resources_and_the_rest_into_web_with_their_comments():
    assert moved(APP) == """\
app_profile: web
web:
  port: 8050
  # how big
  # requests
  timeout: 900
  max_instances: 5
  auth:
    provider: google
    allowed_domains: [example.com]
resources:  # sized for the dashboards
  cpu: 2     # two cores
  memory: 4GiB
storage:
  read: [warehouse]
"""


def test_the_values_mean_the_same_after_the_move():
    before, after = yaml.safe_load(APP), yaml.safe_load(moved(APP))
    resources = before["web"].pop("resources")
    assert after["resources"] == {key: resources.pop(key) for key in ("cpu", "memory")}
    assert after["web"] == {**before["web"], **resources}


def test_web_resources_on_one_line_moves_too():
    assert moved("web:\n  port: 8050\n  resources: {cpu: 2, memory: \"4GiB\", timeout: 600}\n") == (
        "web:\n  port: 8050\n  timeout: 600\nresources:\n  cpu: 2\n  memory: \"4GiB\"\n")


def test_resources_last_in_web_and_only_scale_keys():
    assert moved("web:\n  port: 80\n  resources:\n    memory: 2GiB\n") == (
        "web:\n  port: 80\nresources:\n  memory: 2GiB\n")
    assert moved("web:\n  resources:\n    concurrency: 10\n  port: 80\n") == (
        "web:\n  concurrency: 10\n  port: 80\n")


def test_each_apps_entry_of_the_project_file_moves_in_its_own_entry():
    text = """\
platform:
  provider: google-cloud
apps:
  - name: dash
    web:
      resources:
        cpu: 1
        min_instances: 1
      port: 80
  - name: other
    schedule: daily
  - name: site
    web:
        resources:
            memory: 1GiB
"""
    assert moved(text) == """\
platform:
  provider: google-cloud
apps:
  - name: dash
    web:
      min_instances: 1
      port: 80
    resources:
      cpu: 1
  - name: other
    schedule: daily
  - name: site
    web:
    resources:
        memory: 1GiB
"""


@pytest.mark.parametrize("text, words", [
    ("resources:\n  cpu: 1\nweb:\n  resources:\n    cpu: 2\n", "has both resources: and web.resources"),
    ("web: {port: 80, resources: {cpu: 2}}\n", "web: is written on one line"),
    ("web:\n  resources: big\n", "web.resources is no mapping"),
])
def test_what_pdt_cannot_move_is_left_and_named(text, words):
    new, notes = move_web_resources(text)
    assert new == text
    assert [words in note for note in notes] == [True]


@pytest.mark.parametrize("text", ["web:\n  port: 80\n", "schedule: daily\n", "[1, 2]\n",
                                  "web: [\n", "", "config:\n  web:\n    port: 1\n"])
def test_a_file_without_web_resources_is_left_as_it_is(text):
    assert move_web_resources(text) == (text, [])


def test_migrate_rewrites_the_files_and_names_each(project, capsys):
    (project / "pdt.yml").write_bytes(b"platform:\r\n  provider: google-cloud\r\n")
    add_app(project, "warehouse", "schedule: hourly\n")
    add_app(project, "dashboard")
    (project / "dashboard" / "pdt.yml").write_bytes(APP.replace("\n", "\r\n").encode())
    assert migrations.migrate() == [project / "dashboard" / "pdt.yml"]
    assert (project / "dashboard" / "pdt.yml").read_bytes() == moved(APP).replace("\n", "\r\n").encode()
    out = " ".join(capsys.readouterr().out.split())
    assert ("Migrated dashboard/pdt.yml to pdt 0.1.20: moved cpu and memory of web.resources to "
            "resources:, and its other keys into web:") in out
    assert validate_app("dashboard") == []
    assert migrations.migrate() == []
    (project / "warehouse" / "pdt.yml").write_bytes(b"web:\n  resources:\n    cpu: 1\n")
    assert migrations.migrate() == [project / "warehouse" / "pdt.yml"]
    assert (project / "warehouse" / "pdt.yml").read_bytes() == b"web:\nresources:\n  cpu: 1\n"
    assert not (project / "pdt.yml.lock").exists()


def test_validate_migrates_first_and_a_deploy_plan_does_not(project, monkeypatch, capsys):
    (project / "pdt.yml").write_text("platform:\n  provider: google-cloud\n")
    add_app(project, "warehouse", "schedule: hourly\n")
    add_app(project, "dashboard", APP)
    monkeypatch.setattr(cli, "cmd_deploy", lambda args: 0)
    monkeypatch.setattr("sys.argv", ["pdt", "deploy", "dashboard", "--plan"])
    assert cli.main() == 0
    assert (project / "dashboard" / "pdt.yml").read_text() == APP
    monkeypatch.setattr("sys.argv", ["pdt", "validate", "dashboard"])
    assert cli.main() == 0
    assert (project / "dashboard" / "pdt.yml").read_text() == moved(APP)
    assert "Migrated dashboard/pdt.yml" in capsys.readouterr().out
