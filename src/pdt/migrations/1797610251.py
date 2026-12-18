"""Renamed config.yml to pdt.yml.

Old shape (pdt 0.1.19 and older): an app folder's own settings file may be named `config.yml`,
which pdt read when the folder had no `pdt.yml`:

    my-report/
      config.yml
      run.py

New shape: an app's own settings file is always `pdt.yml`:

    my-report/
      pdt.yml
      run.py

A folder that holds both files keeps both, and the migration names it: pdt reads only
`pdt.yml`, so the person moves what they need from `config.yml` into it and deletes
`config.yml`. pdt reads `config.yml` nowhere else, and keeps no message about it; only
`base.OLD_APP_FILE` knows the name, so an older migration edits an app's `config.yml` before
this one renames it.
"""

from __future__ import annotations

from pathlib import Path

from pdt import config
from pdt.migrations.base import OLD_APP_FILE, Done, app_folders


def run(project: Path, write: bool) -> Done:
    done = Done()
    for folder in app_folders(project):
        old, new = folder / OLD_APP_FILE, folder / config.APP_FILE
        if not old.is_file():
            continue
        if new.exists():
            done.notes.append(
                f"{folder.name}/{OLD_APP_FILE}: {folder.name} holds both {config.APP_FILE} and "
                f"{OLD_APP_FILE}, and pdt reads only {folder.name}/{config.APP_FILE}; move what "
                f"you need from {OLD_APP_FILE} into {config.APP_FILE}, then delete "
                f"{OLD_APP_FILE}")
            continue
        done.changed.append(old)
        if write:
            # Under the lock that save_platform_key takes on pdt.yml, so a pdt.yml another pdt
            # wrote meanwhile is not replaced.
            with config.locked(new):
                if not new.exists():
                    old.rename(new)
    return done

