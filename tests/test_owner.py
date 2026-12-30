import json

import pytest

from conftest import add_app, plain
from pdt import cli, config, deploy_common, deploy_windows
from pdt.deploy_common import OWNER_TAG, decode_owner, encode_owner, owner_tags

ADDRESSES = ["jane@example.com", "jane.doe+it@example.com", "a_b-c@my-company.co.uk",
             "Jane.Doe@Example.com", "o'brien@example.com", "a_p_tb@x_y.example.com",
             "%2e/{x}~!#$&*=?^`|@example.com"]


def app_of(provider, owner):
    return {"name": "report", "owner": owner, "platform": {"provider": provider}}


@pytest.mark.parametrize("owner", ADDRESSES)
def test_a_google_cloud_label_gives_the_same_address_back(owner):
    label = encode_owner(owner)
    assert set(label) <= set("abcdefghijklmnopqrstuvwxyz0123456789_-")
    assert decode_owner(label) == owner


def test_the_encoding_never_changes():
    assert encode_owner("Jane_d.oe+it@example.com") == "_4aane_ud_poe_sit_texample_pcom"


@pytest.mark.parametrize("label", ["jane_", "jane_x", "Jane", "a.b", "_80", "_f"])
def test_a_label_pdt_did_not_write_has_no_owner(label):
    with pytest.raises(ValueError):
        decode_owner(label)


@pytest.mark.parametrize("provider", ["aws", "azure"])
def test_a_tag_holds_the_address_as_it_is(provider):
    owner = "jane.doe+it@example.com"
    assert owner_tags(app_of(provider, owner)) == {OWNER_TAG: owner}


@pytest.mark.parametrize("provider, owner, reason", [
    ("google-cloud", "j" * 50 + "@example.com", "too long for a Google Cloud label"),
    ("aws", "o'brien@example.com", "an AWS tag takes only")])
def test_an_address_the_cloud_cannot_hold_is_left_out_with_a_warning(capsys, provider, owner,
                                                                     reason):
    app = app_of(provider, owner)
    assert owner_tags(app) == {}
    assert deploy_common.owner_action(app, "it", {}) == []
    assert reason in " ".join("".join(capsys.readouterr()).split())


@pytest.mark.parametrize("length", [63, 64])
def test_a_label_holds_at_most_63_characters(capsys, length):
    owner = "j" * (length - len("_texample_pcom")) + "@example.com"
    assert len(encode_owner(owner)) == length
    assert bool(owner_tags(app_of("google-cloud", owner))) is (length == 63)


@pytest.mark.parametrize("owner", [None, ""])
def test_an_app_with_no_owner_has_no_tag_and_no_plan_line(capsys, owner):
    assert owner_tags(app_of("azure", owner)) == {}
    assert "".join(capsys.readouterr()) == ""


@pytest.mark.parametrize("value, valid", [
    ("jane@example.com", True), ("o'brien+x@sub.example.com", True), ("jane", False),
    ("", False), ("[jane@example.com]", False), ("7", False), ("jane@example", False),
    ("jane@example.com, joe@example.com", False), ("j" * 250 + "@example.com", False)])
def test_validate_checks_the_owner(project, value, valid):
    add_app(project, "report", f"schedule: daily\nowner: {value}\n")
    problems = [problem for problem in config.validate_app("report") if "owner" in problem]
    assert (problems == []) is valid
    if not valid:
        assert "report/pdt.yml: owner must be one email address" in problems[0]


def test_list_json_and_validate_show_the_owner(project, monkeypatch, capsys):
    add_app(project, "report", "schedule: daily\nowner: jane@example.com\n")
    monkeypatch.setattr("sys.argv", ["pdt", "list", "--json"])
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out)[0]["owner"] == "jane@example.com"
    monkeypatch.setattr("sys.argv", ["pdt", "validate"])
    assert cli.main() == 0
    assert "owner jane@example.com" in "".join(capsys.readouterr())


def test_a_new_owner_changes_the_deploy_label_and_not_the_image(project, monkeypatch):
    seen = []
    real = deploy_common.context_fingerprint
    monkeypatch.setattr(deploy_common, "context_fingerprint",
                        lambda *args: seen.append(real(*args)) or seen[-1])
    labels = []
    for owner in ("jane@example.com", "joe@example.com"):
        add_app(project, "report", f"schedule: daily\nowner: {owner}\n")
        labels.append(deploy_common.target_labels(config.merged_app("report"), "linux/amd64",
                                                  {}, {}))
    assert seen[0] == seen[1] and labels[0] != labels[1]


def test_a_windows_task_names_the_owner_in_its_description(project, monkeypatch):
    monkeypatch.setenv("ProgramData", str(project / "ProgramData"))
    add_app(project, "report", "schedule: daily\nplatform:\n  provider: windows\n")
    app = config.merged_app("report")
    assert "; owner" not in deploy_windows.task_xml(app, "uv.exe", True)[1]
    _description, xml = deploy_windows.task_xml(app | {"owner": "jane@example.com"}, "uv.exe", True)
    assert "; owner jane@example.com</Description>" in xml


def test_the_plan_line_names_the_owner_and_the_tag():
    app = app_of("google-cloud", "jane@example.com")
    assert plain(deploy_common.owner_action(app, "Cloud Run job pdt-report", owner_tags(app))) == [
        "name jane@example.com as the owner on Cloud Run job pdt-report (label pdt-owner)"]
