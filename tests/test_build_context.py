import os
import tempfile
from contextlib import chdir
from pathlib import Path

import pytest
import yaml

import pdt
from conftest import add_app
from pdt import config, deploy_common
from pdt.deploy_common import (
    DEPLOY_TAG, LIFECYCLE_MODULES, REBUILD_ENV, SECRET_TAG, context_fingerprint, ensure_image,
    stage_build_context)


@pytest.fixture(autouse=True)
def stage_in_tmp(tmp_path_factory, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path_factory.mktemp("stage")))


def app_in(project):
    folder = add_app(project, "my-report")
    return {"name": "my-report", "dir": folder, "platform": {"provider": "aws"}}


def test_credential_files_stay_out_of_the_build_context(project, capsys):
    app = app_in(project)
    for name in ("credentials.json", "id_rsa", "server.pem"):
        (app["dir"] / name).write_text("secret")
    (app["dir"] / ".ssh").mkdir()
    (app["dir"] / ".ssh" / "config").write_text("secret")
    staged = stage_build_context(app) / "my-report"
    assert sorted(p.name for p in staged.iterdir()) == ["run.py"]
    assert ("left out of the image: .ssh, credentials.json, id_rsa, server.pem"
            in capsys.readouterr().out)


def test_a_link_outside_the_app_folder_stops_the_build(project, tmp_path_factory, capsys):
    app = app_in(project)
    outside = tmp_path_factory.mktemp("home") / "aws-credentials"
    outside.write_text("secret")
    (app["dir"] / "aws").symlink_to(outside)
    with pytest.raises(SystemExit):
        stage_build_context(app)
    assert "aws is a link to" in capsys.readouterr().out


def test_a_link_inside_the_app_folder_stays_a_link(project):
    app = app_in(project)
    (app["dir"] / "entry.py").symlink_to("run.py")
    staged = stage_build_context(app) / "my-report"
    assert (staged / "entry.py").is_symlink()
    assert (staged / "entry.py").read_text() == (app["dir"] / "run.py").read_text()


def test_a_meltano_link_into_the_uv_cache_is_left_out(project, tmp_path_factory):
    app = app_in(project)
    outside = tmp_path_factory.mktemp("cache") / "meltano"
    outside.write_text("binary")
    (app["dir"] / ".meltano" / "run").mkdir(parents=True)
    (app["dir"] / ".meltano" / "run" / "bin").symlink_to(outside)
    staged = stage_build_context(app) / "my-report"
    assert not (staged / ".meltano").exists()


def test_the_context_carries_this_pdts_lifecycle_outside_the_app_folder(project):
    app = app_in(project)
    vendored = stage_build_context(app) / ".pdt-lifecycle" / "pdt"
    for module in LIFECYCLE_MODULES:
        if module != "lifecycle.py":
            assert (vendored / module).read_bytes() == (Path(pdt.__file__).parent / module).read_bytes()


@pytest.mark.parametrize("provider", sorted(deploy_common.STORE_PACKAGES))
def test_the_lifecycle_copy_gets_the_store_packages_of_its_provider(project, provider):
    app = {**app_in(project), "platform": {"provider": provider}}
    copy = (stage_build_context(app) / ".pdt-lifecycle" / "pdt" / "lifecycle.py").read_text()
    header = deploy_common.SCRIPT_HEADER.search(copy).group(0)
    names = deploy_common.STORE_PACKAGES[provider]
    assert all(f'"{name}"' in header for name in ("fsspec", *names))
    others = {name for packages in deploy_common.STORE_PACKAGES.values() for name in packages}
    assert not any(f'"{name}"' in header for name in others - set(names))
    original = (Path(pdt.__file__).parent / "lifecycle.py").read_text()
    assert copy.replace(header, "") == original.replace(
        deploy_common.SCRIPT_HEADER.search(original).group(0), "")


def fingerprint_of(app, image_platform="linux/amd64"):
    return context_fingerprint(stage_build_context(app), image_platform)


def test_the_fingerprint_ignores_mtimes_and_left_out_files(project):
    app = app_in(project)
    first = fingerprint_of(app)
    assert len(first) == 32 and set(first) <= set("0123456789abcdef")
    os.utime(app["dir"] / "run.py", (0, 0))
    (app["dir"] / ".env").write_text("TOKEN=secret\n")
    assert fingerprint_of(app) == first


@pytest.mark.parametrize("change", ["content", "new file", "pdt.yml", "own entry", "platform",
                                    "link"])
def test_the_fingerprint_changes_with_what_the_image_gets(project, change):
    app = app_in(project)
    (app["dir"] / "entry.py").symlink_to("run.py")
    (app["dir"] / "other.py").write_text("X = 1\n")
    first = fingerprint_of(app)
    platform = "linux/amd64"
    if change == "content":
        (app["dir"] / "run.py").write_text("def main():\n    return 1\n")
    elif change == "new file":
        (app["dir"] / "helper.py").write_text("")
    elif change == "pdt.yml":
        (project / "pdt.yml").write_text("platform:\n  provider: azure\n  region: eastus\n")
    elif change == "own entry":
        (project / "pdt.yml").write_text("platform:\n  provider: azure\napps:\n"
                                         "  - name: my-report\n    config:\n      days: 7\n")
    elif change == "platform":
        platform = "linux/arm64"
    else:
        (app["dir"] / "entry.py").unlink()
        (app["dir"] / "entry.py").symlink_to("other.py")
    assert fingerprint_of(app, platform) != first


ROOT = ("platform:\n  provider: azure\nalerts: false\napps:\n"
        "  - name: my-report\n    schedule: daily\n    config:\n      days: 7\n"
        "  - name: other\n    schedule: daily\n")


@pytest.mark.parametrize("change", ["comment", "other app", "schedule", "own schedule", "pause",
                                    "version"])
def test_the_fingerprint_ignores_what_no_code_in_the_image_reads(project, monkeypatch, change):
    (project / "pdt.yml").write_text(ROOT)
    app = app_in(project)
    (app["dir"] / "pdt.yml").write_text("schedule: daily\nstorage: false\n")
    first = fingerprint_of(app)
    if change == "comment":
        (project / "pdt.yml").write_text("# my jobs\n" + ROOT)
    elif change == "other app":
        (project / "pdt.yml").write_text(ROOT + "    pause: true\n  - name: third\n")
    elif change == "schedule":
        (project / "pdt.yml").write_text(ROOT.replace("schedule: daily", "schedule: hourly"))
    elif change == "own schedule":
        (app["dir"] / "pdt.yml").write_text("schedule: '0 6 * * *'\nstorage: false\n")
    elif change == "pause":
        (app["dir"] / "pdt.yml").write_text("schedule: daily\nstorage: false\npause: true\n")
    else:
        monkeypatch.setattr(pdt, "__version__", "0.0.0-other")
    assert fingerprint_of(app) == first


def test_the_image_gets_the_config_its_code_reads(project):
    (project / "pdt.yml").write_text(ROOT)
    app = app_in(project)
    (app["dir"] / "pdt.yml").write_text("schedule: daily\nstorage: false\nconfig:\n  a: 1\n")
    stage = stage_build_context(app)
    root = yaml.safe_load((stage / "pdt.yml").read_text())
    assert root == {"platform": {"provider": "azure"}, "alerts": False,
                    "apps": [{"name": "my-report", "config": {"days": 7}}]}
    assert yaml.safe_load((stage / "my-report" / "pdt.yml").read_text()) == {
        "storage": False, "config": {"a": 1}}
    for key in ("platform", "config", "env", "storage", "storage_read", "alerts", "app_profile",
                "run_scripts", "continue_on_error", "web", "auth"):
        with chdir(stage):
            in_image = config.merged_app("my-report")[key]
        assert in_image == config.merged_app("my-report")[key], key


@pytest.fixture
def ensure(project, monkeypatch):
    monkeypatch.delenv(REBUILD_ENV, raising=False)
    app = app_in(project)
    stages = []
    monkeypatch.setattr(deploy_common, "stage_build_context",
                        lambda app: stages.append(stage_build_context(app)) or stages[-1])

    def run(deployed, current=True, fail=False):
        calls = {"current": 0, "build": 0}

        def is_current():
            calls["current"] += 1
            return current

        def build(stage):
            assert stage == stages[-1] and (stage / "Dockerfile").is_file()
            calls["build"] += 1
            if fail:
                raise SystemExit(1)

        fingerprint = ensure_image(app, "image", "linux/amd64", "", deployed, is_current, build)
        assert not stages[-1].exists()
        return fingerprint, calls
    run.stages = stages
    return run


def test_ensure_image_skips_an_unchanged_image_the_registry_holds(ensure, capsys):
    fingerprint, calls = ensure(None)
    assert calls == {"current": 0, "build": 1}
    capsys.readouterr()
    assert ensure(fingerprint) == (fingerprint, {"current": 1, "build": 0})
    assert "Image image is unchanged; skipped the build and push." in capsys.readouterr().out


def test_ensure_image_builds_again_when_the_registry_lost_the_image(ensure, capsys):
    fingerprint, _calls = ensure(None)
    assert ensure(fingerprint, current=False) == (fingerprint, {"current": 1, "build": 1})
    assert "the registry no longer holds the image the job runs" in capsys.readouterr().out


def test_ensure_image_builds_a_changed_image_without_asking_the_registry(ensure):
    fingerprint, calls = ensure("0" * 32)
    assert fingerprint != "0" * 32
    assert calls == {"current": 0, "build": 1}


def test_ensure_image_builds_when_rebuild_is_asked(ensure, monkeypatch):
    fingerprint, _calls = ensure(None)
    monkeypatch.setenv(REBUILD_ENV, "1")
    assert ensure(fingerprint) == (fingerprint, {"current": 0, "build": 1})


def test_a_failed_build_removes_the_stage_and_returns_nothing(ensure):
    with pytest.raises(SystemExit):
        ensure(None, fail=True)
    assert len(ensure.stages) == 1 and not ensure.stages[0].exists()


def target_of(app, secrets=None, settings=None, image_platform="linux/amd64"):
    return deploy_common.target_labels(app, image_platform, secrets or {"TOKEN": "one"},
                                       settings or {"project": "p", "region": "r"})


@pytest.mark.parametrize("change, tag", [
    ("version", DEPLOY_TAG), ("image", DEPLOY_TAG), ("config", DEPLOY_TAG),
    ("setting", DEPLOY_TAG), ("platform", DEPLOY_TAG), ("secret", SECRET_TAG)])
def test_each_input_changes_one_target_label(project, monkeypatch, change, tag):
    app = {**app_in(project), "schedule": "daily", "config": {"days": 7}}
    first = target_of(app)
    secrets, settings, image_platform = None, None, "linux/amd64"
    if change == "version":
        monkeypatch.setattr(pdt, "__version__", "0.0.0-other")
    elif change == "image":
        (app["dir"] / "helper.py").write_text("")
    elif change == "config":
        app["schedule"] = "hourly"
    elif change == "secret":
        secrets = {"TOKEN": "two"}
    elif change == "setting":
        settings = {"project": "p", "region": "other"}
    else:
        image_platform = "linux/arm64"
    changed = target_of(app, secrets, settings, image_platform)
    assert [key for key in first if changed[key] != first[key]] == [tag]


def test_an_app_with_no_env_values_has_no_secret_label_and_another_deploy_label(project):
    app = app_in(project)
    without = deploy_common.target_labels(app, "linux/amd64", {}, {})
    assert set(without) == {DEPLOY_TAG}
    assert without[DEPLOY_TAG] != deploy_common.target_labels(
        app, "linux/amd64", {"TOKEN": "one"}, {})[DEPLOY_TAG]


def test_the_target_labels_fit_a_label_and_ignore_the_folder_path(project, tmp_path):
    app = app_in(project)
    first = target_of(app)
    assert all(len(value) == 32 and set(value) <= set("0123456789abcdef")
               for value in first.values())
    moved = tmp_path / "elsewhere" / "my-report"
    moved.parent.mkdir()
    app["dir"].rename(moved)
    assert target_of({**app, "dir": moved}) == first


@pytest.fixture
def no_force(monkeypatch):
    monkeypatch.delenv(deploy_common.FORCE_ENV, raising=False)
    monkeypatch.delenv(REBUILD_ENV, raising=False)


TARGET = {DEPLOY_TAG: "a" * 32, SECRET_TAG: "c" * 32}


@pytest.mark.parametrize("plan_only, lines", [
    (False, ["report is unchanged since its last deploy; nothing was changed.",
             "pdt deploy report --force  deploy every resource again"]),
    (True, ["report is unchanged since its last deploy, so a deploy would change nothing.",
            "pdt deploy report --plan --force  show the plan of a full deploy"]),
])
def test_matching_labels_skip_the_deploy(no_force, capsys, plan_only, lines):
    deployed = {"managed-by": "pdt", **TARGET}
    assert deploy_common.skip_unchanged({"name": "report"}, deployed, TARGET, plan_only)
    assert [" ".join(line.split()) for line in capsys.readouterr().out.splitlines()] == [
        " ".join(line.split()) for line in lines]


@pytest.mark.parametrize("deployed, env, secrets_only", [
    ({}, None, False),
    ({**TARGET, DEPLOY_TAG: "b" * 32}, None, False),
    ({**TARGET, SECRET_TAG: "d" * 32}, None, True),
    ({DEPLOY_TAG: "a" * 32}, None, False),
    (TARGET, deploy_common.FORCE_ENV, False),
    (TARGET, REBUILD_ENV, False),
    ({**TARGET, SECRET_TAG: "d" * 32}, deploy_common.FORCE_ENV, False)])
def test_a_missing_or_other_label_force_or_rebuild_deploys(no_force, monkeypatch, capsys,
                                                           deployed, env, secrets_only):
    if env:
        monkeypatch.setenv(env, "1")
    assert not deploy_common.skip_unchanged({"name": "report"}, deployed, TARGET, False)
    assert capsys.readouterr().out == ""
    assert deploy_common.only_secrets_changed(deployed, TARGET) is secrets_only
