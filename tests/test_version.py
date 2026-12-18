import json

import pytest

from pdt import version


@pytest.mark.parametrize("described, expected", [
    ("v0.1.19-0-g627af8e", ("0.1.19", "0.1.19")),
    ("v0.1.19-22-gf2ea047", ("0.1.20.dev22+gf2ea047", "0.1.19")),
    ("v0.1.19-22-gf2ea047-dirty\n", ("0.1.20.dev22+gf2ea047.dirty", "0.1.19")),
    ("v0.1.19-0-g627af8e-dirty", ("0.1.20.dev0+g627af8e.dirty", "0.1.19")),
    ("v2.0.9-1-g1a2b3c4", ("2.0.10.dev1+g1a2b3c4", "2.0.9")),
    ("0.1.19-22-gf2ea047", None),
    ("", None),
])
def test_a_folder_build_says_how_far_past_its_release_it_is(described, expected):
    assert version.from_describe(described) == expected


class Dist:
    def __init__(self, direct_url):
        self.version = "0.1.19"
        self.direct_url = direct_url

    def read_text(self, name):
        assert name == "direct_url.json"
        return self.direct_url


@pytest.fixture
def installed(monkeypatch):
    version._versions.cache_clear()
    yield lambda direct_url: monkeypatch.setattr(version, "distribution",
                                                 lambda name: Dist(direct_url))
    version._versions.cache_clear()


def test_a_pdt_from_a_package_index_is_its_release(installed, monkeypatch):
    installed(None)
    monkeypatch.setattr(version, "_describe", None)
    assert version.source_dir() is None
    assert (version.current(), version.release()) == ("0.1.19", "0.1.19")


def test_a_pdt_from_a_folder_takes_its_version_from_git(installed, tmp_path, monkeypatch):
    installed(json.dumps({"url": tmp_path.as_uri(), "dir_info": {"editable": True}}))
    monkeypatch.setattr(version, "_describe",
                        lambda folder: version.from_describe("v0.1.19-22-gf2ea047"))
    assert version.source_dir() == tmp_path
    assert (version.current(), version.release()) == ("0.1.20.dev22+gf2ea047", "0.1.19")


def test_a_folder_git_cannot_describe_is_the_installed_version(installed, tmp_path, monkeypatch):
    installed(json.dumps({"url": tmp_path.as_uri(), "dir_info": {}}))
    monkeypatch.setattr(version, "_describe", lambda folder: None)
    assert (version.current(), version.release()) == ("0.1.19", "0.1.19")


@pytest.mark.parametrize("direct_url", [
    json.dumps({"url": "https://example.com/pdt.whl", "archive_info": {}}),
    json.dumps({"url": "file:///no/such/folder", "dir_info": {}}),
    "not json",
])
def test_an_install_that_is_not_a_folder_has_no_source(installed, direct_url):
    installed(direct_url)
    assert version.source_dir() is None

