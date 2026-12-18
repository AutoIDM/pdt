"""pdt's version, and the release on PyPI that a pin names.

A pdt installed from PyPI is a release, and its version is that release's number, such as
0.1.19. A pdt installed from a folder (`uv tool install --editable ~/git/pdt`, or `uv sync` in
a clone) runs code that may be past any release, so its version says where it is, from
`git describe` in that folder when pdt runs: 0.1.20.dev22+gf2ea047 is 22 commits past v0.1.19,
at commit f2ea047, and `.dirty` follows when the folder has changes not yet committed. A folder
exactly on a release tag with no changes is that release.

A dev version is on no package index, so whatever pins pdt (a new app's run.py, the image of a
PowerShell app) pins `release()`, the release the folder's code came from.

A copy of pdt's modules that runs with no package metadata of its own reads its version from
VERSION_ENV, which deploy.provider_env sets for a provider script; else from the VERSION_FILE
next to it, which deploy_common.stage_build_context writes next to lifecycle.py in an image;
else from the metadata of the installed package next to its folder, as lifecycle.py does when
a Windows task runs it from the installed package.
"""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
from importlib.metadata import PackageNotFoundError, distribution, distributions
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

# `git describe --tags --long --dirty --match v[0-9]*` in a pdt folder.
DESCRIBE = re.compile(r"v(\d+)\.(\d+)\.(\d+)-(\d+)-g([0-9a-f]+)(-dirty)?")
# A provider script run from a clone imports pdt from src/, which holds no package metadata;
# deploy.provider_env passes the parent's versions down in these.
VERSION_ENV = "PDT_CLI_VERSION"
RELEASE_ENV = "PDT_CLI_RELEASE"
VERSION_FILE = "VERSION"
UNKNOWN = "0.0.0.dev0"


def current() -> str:
    """pdt's version: a release number, or a dev version for a build from a folder."""
    return _versions()[0]


def release() -> str:
    """The release on PyPI that this pdt is, or that the folder it runs from came from."""
    return _versions()[1]


def source_dir() -> Path | None:
    """The folder pdt was installed from, or None for a pdt installed from a package index."""
    try:
        text = distribution("pdt-cli").read_text("direct_url.json")
    except PackageNotFoundError:
        return None
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    url = data.get("url", "") if isinstance(data, dict) else ""
    if "dir_info" not in data or not url.startswith("file:"):
        return None
    folder = Path(url2pathname(urlparse(url).path))
    return folder if folder.is_dir() else None


def from_describe(text: str) -> tuple[str, str] | None:
    """(version, release) from the output of `git describe --tags --long --dirty`, or None."""
    match = DESCRIBE.fullmatch(text.strip())
    if match is None:
        return None
    major, minor, patch, distance, commit, dirty = match.groups()
    released = f"{major}.{minor}.{patch}"
    if distance == "0" and not dirty:
        return released, released
    local = f"g{commit}" + (".dirty" if dirty else "")
    return f"{major}.{minor}.{int(patch) + 1}.dev{distance}+{local}", released


def _describe(folder: Path) -> tuple[str, str] | None:
    try:
        done = subprocess.run(["git", "-C", str(folder), "describe", "--tags", "--long",
                               "--dirty", "--match", "v[0-9]*"],
                              capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return from_describe(done.stdout) if done.returncode == 0 else None


@functools.cache
def _versions() -> tuple[str, str]:
    try:
        installed = distribution("pdt-cli").version
    except PackageNotFoundError:
        version = os.environ.get(VERSION_ENV) or _beside_package() or UNKNOWN
        return version, os.environ.get(RELEASE_ENV, version)
    folder = source_dir()
    found = _describe(folder) if folder is not None else None
    return found or (installed, installed)


def _beside_package() -> str:
    """The version in VERSION_FILE next to this module, else in the pdt-cli metadata next to
    the folder of this package, or ""."""
    here = Path(__file__).resolve()
    try:
        return here.with_name(VERSION_FILE).read_text().strip()
    except OSError:
        pass
    found = distributions(name="pdt-cli", path=[str(here.parent.parent)])
    return next((dist.version for dist in found), "")
