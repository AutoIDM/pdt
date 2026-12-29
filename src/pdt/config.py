"""Load, merge, and validate pdt configuration.

A project is a directory holding pdt.yml. An app is a directory inside it
that contains run.py, or one that holds PowerShell scripts (.ps1) and no
run.py; `pdt.powershell` describes how those run. An app's own settings
live in a pdt.yml inside its folder. Commands find the project by walking
up from the working directory, skipping app folders (see is_project), so
pdt works the same whether it was installed from PyPI or run from a clone
of this repository.

Merge order for one app, least to most specific:
  1. `platform:` defaults in the project pdt.yml
  2. the app's entry under `apps:` in the project pdt.yml
  3. the app's own pdt.yml
  4. PDT_<APP>_<KEY> environment variables (config keys only)
DEPLOYED_PLATFORM_ENV replaces the whole platform of the one app it names, so a
provider script deploys or destroys an app where `.pdt/state` says it is deployed.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

PROJECT_FILE = "pdt.yml"
# A cloud image holds the project in /workspace, so this file there keeps the project's name.
PROJECT_NAME_FILE = ".pdt-project-name"
APP_FILE = "pdt.yml"
# The name an app's settings file had before it became pdt.yml. pdt reads it
# when the app folder has no pdt.yml (see app_file).
OLD_APP_FILE = "config.yml"
# The config.yml files this run already warned about, so a child process such as
# run_powershell.py does not warn again.
OLD_APP_FILE_WARNED_ENV = "PDT_CONFIG_YML_WARNED"

PROVIDERS = ("google-cloud", "azure", "aws", "windows")
# The words after `pdt secrets <app>` and `pdt storage <app>`. They live here, so tab
# completion offers them without importing the code that runs them.
SECRET_ACTIONS = ("diff", "save", "get", "set")
STORAGE_COMMANDS = ("ls", "get", "query", "unlock", "destroy")
# The local port `pdt gui` serves on unless --port names another.
GUI_PORT = 8765
AUTOIDM_API_URL = "https://pdt.autoidm.com"
# Every cloud provider runs a job as a container image built from the app
# folder: AWS on Fargate, Azure on Container Apps Jobs, Google Cloud on
# Cloud Run Jobs. The windows provider runs the app directly.
CONTAINER_PROVIDERS = ("google-cloud", "aws", "azure")
SCHEDULE_SHORTHAND = {
    "hourly": "0 * * * *",
    "daily": "0 0 * * *",
    "weekly": "0 0 * * 0",
    "monthly": "0 0 1 * *",
    "yearly": "0 0 1 1 *",
}
ROOT_KEYS = {"platform", "apps", "docker-build", "alerts", "error-watch", "managed_services",
             "pdt_migration"}
APP_KEYS = {"name", "app_profile", "schedule", "timezone", "platform", "config", "env", "storage",
            "enabled", "run_scripts", "continue_on_error", "pause", "docker-build", "alerts",
            "web", "job", "resources", "permissions"}
# The keys of a job's `job:` section. `schedule` and `timezone` also work at the top level of
# the app, where older apps have them.
JOB_KEYS = {"schedule", "timezone"}
# `storage:` is `true`, `false`, or a mapping with these keys.
STORAGE_KEYS = {"enabled", "read"}
# `permissions:` is a mapping with these keys: `start` lists the jobs of the project this app
# may start a run of.
PERMISSIONS_KEYS = {"start"}
# Where a cloud provider builds the image: with Docker on this computer when
# `docker info` answers, else with the provider's cloud builder (auto), only
# with Docker (local), or only in the cloud (cloud).
DOCKER_BUILDS = ("auto", "local", "cloud")
PLATFORM_KEYS = {
    "provider", "region", "project", "oauth_client_id",
    "account", "profile",
    "subscription", "resource_group", "environment",
    "timezone",
}
ENV_KEYS = {"required", "one_of", "optional"}
# The platform keys besides provider that say where an app of each provider runs.
PLACE_KEYS = {"aws": ("region", "account"), "google-cloud": ("region", "project"),
              "azure": ("region", "subscription", "resource_group", "environment"),
              "windows": ()}
# The place keys a deploy finds and saves when the config leaves them empty. Every other
# place key that the config leaves empty takes the provider's default place.
FOUND_KEYS = ("account", "project", "subscription")
DEPLOYED_PLATFORM_ENV = "PDT_DEPLOYED_PLATFORM"
# Where each known key belongs, so a key in the wrong section gets told
# where to move instead of "unknown key".
APP_LEVEL = (f"the top level of the app's {APP_FILE}, "
             f"or its apps: entry in the project's {PROJECT_FILE}")
KEY_HOME = {
    "apps": f"the top level of the project's {PROJECT_FILE}",
    "platform": f"the top level of the project's {PROJECT_FILE} or of the app's {APP_FILE}",
    "name": f"the app's apps: entry in the project's {PROJECT_FILE}",
    "app_profile": APP_LEVEL,
    "schedule": APP_LEVEL,
    "web": APP_LEVEL,
    "job": APP_LEVEL,
    "auth": "the web: section, as web.auth",
    "resources": APP_LEVEL,
    "config": APP_LEVEL,
    "env": APP_LEVEL,
    "storage": APP_LEVEL,
    "permissions": APP_LEVEL,
    "enabled": APP_LEVEL,
    "run_scripts": APP_LEVEL,
    "continue_on_error": APP_LEVEL,
    "pause": APP_LEVEL,
    "docker-build": f"the top level of {PROJECT_FILE}, or {APP_LEVEL}",
    "alerts": f"the top level of {PROJECT_FILE}, or {APP_LEVEL}",
    "error-watch": f"the top level of {PROJECT_FILE}",
    "managed_services": f"the top level of the project's {PROJECT_FILE}",
    "pdt_migration": f"the top level of the project's {PROJECT_FILE}",
    **{key: "the platform: section" for key in PLATFORM_KEYS},
    "timezone": f"the platform: section, or {APP_LEVEL}",
    **{key: "the env: section" for key in ENV_KEYS},
    **{key: "the storage: section" for key in STORAGE_KEYS},
    **{key: "the permissions: section" for key in PERMISSIONS_KEYS},
}
# Keys that belong nowhere any more. The message says what to do instead.
RETIRED_KEYS = {
    "runtime": "is no longer a setting: AWS always runs jobs on Fargate and Azure on "
               "Container Apps Jobs; remove the key",
}
# config: is free-form, so only keys that shape the app are rejected there.
CONFIG_REJECTS = (APP_KEYS | {"apps"}) - {"name"}
CRON_FIELDS = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day-of-month", 1, 31),
    ("month", 1, 12),
    ("day-of-week", 0, 7),
)


class ConfigError(Exception):
    pass


def load_yaml(path: Path) -> dict:
    import yaml
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8-sig")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        lines = text.splitlines()
        marked = [lines[mark.line] for mark in (getattr(e, "context_mark", None),
                                                getattr(e, "problem_mark", None))
                  if mark is not None and mark.line < len(lines)]
        hint = ("\nA value that starts with * must be in quotes, for example \"*/15 * * * *\"."
                if any("*" in line for line in marked) else "")
        raise ConfigError(f"{path}: not valid yaml: {e}{hint}")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping at the top level")
    return data


def data_home() -> Path:
    """The user's data folder, where pdt keeps what it writes outside a project."""
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")


def state_home() -> Path:
    if os.name == "nt":
        return data_home()
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")


def machine_data_home() -> Path:
    """The machine-wide data folder on Windows, %ProgramData%\\pdt, where a scheduled
    task that runs as SYSTEM and the user who deployed it both reach an app's files."""
    return Path(os.environ.get("ProgramData") or r"C:\ProgramData") / "pdt"


def is_project(folder: Path) -> bool:
    """A folder holding pdt.yml that is not an app. A Python app holds run.py.
    A PowerShell app holds .ps1 files and sits in a folder holding pdt.yml, so
    a project may still keep its own .ps1 files at the top."""
    if not (folder / PROJECT_FILE).is_file() or (folder / "run.py").is_file():
        return False
    return not ((folder.parent / PROJECT_FILE).is_file() and powershell_scripts(folder) != [])


def find_project(start: Path | None = None) -> Path:
    override = os.environ.get("PDT_PROJECT", "").strip()
    if override != "":
        folder = Path(override).expanduser().resolve()
        if not is_project(folder):
            raise ConfigError(f"PDT_PROJECT is {folder}, which has no project {PROJECT_FILE}")
        return folder
    folder = (start or Path.cwd()).resolve()
    while True:
        if is_project(folder):
            return folder
        if folder.parent == folder:
            if start is None and running_app_dir() != Path.cwd():
                return find_project(running_app_dir())
            raise ConfigError(
                f"this is not a pdt project: no {PROJECT_FILE} here or in any "
                "parent folder. Run `pdt init` to set one up.")
        folder = folder.parent


def project_name() -> str:
    project = find_project()
    saved = project / PROJECT_NAME_FILE
    if saved.is_file():
        return saved.read_text(encoding="utf-8").strip() or project.name
    return project.name


def project_line() -> str:
    """Which project folder pdt works on, and how it found it."""
    from pdt import console
    project = console.value(str(find_project()))
    if os.environ.get("PDT_PROJECT", "").strip() != "":
        return f"Project folder: {project}  [dim](from {console.value('PDT_PROJECT')})[/]"
    return f"Project folder: {project}"


def powershell_scripts(app_dir: Path) -> list[str]:
    """The .ps1 files of a PowerShell app, in name order; [] for a Python app. A folder with a
    run.py is a Python app, unless it also holds the requirements.psd1 that
    `pdt new APP --from-scripts` writes next to it."""
    if not app_dir.is_dir():
        return []
    if (app_dir / "run.py").is_file() and not (app_dir / "requirements.psd1").is_file():
        return []
    return sorted(path.name for path in app_dir.iterdir()
                  if path.is_file() and path.suffix.lower() == ".ps1")


def is_app(folder: Path) -> bool:
    """A folder with a run.py, with .ps1 scripts, or with a Dockerfile next to its pdt.yml
    (a web app that is any container)."""
    return ((folder / "run.py").is_file() or powershell_scripts(folder) != []
            or ((folder / "Dockerfile").is_file()
                and ((folder / APP_FILE).is_file() or (folder / OLD_APP_FILE).is_file())))


def app_file(app_dir: Path) -> Path:
    """The app's settings file that pdt reads and writes: its pdt.yml, else its config.yml,
    else a new pdt.yml."""
    if (app_dir / APP_FILE).is_file():
        return app_dir / APP_FILE
    if (app_dir / OLD_APP_FILE).is_file():
        old = app_dir / OLD_APP_FILE
        warned = os.environ.get(OLD_APP_FILE_WARNED_ENV, "").split(os.pathsep)
        if str(old) not in warned:
            from pdt import console
            console.warn(f"{console.value(f'{app_dir.name}/{OLD_APP_FILE}')}: "
                         f"{console.value(OLD_APP_FILE)} is deprecated. "
                         f"Rename it to {console.value(APP_FILE)}.")
            os.environ[OLD_APP_FILE_WARNED_ENV] = os.pathsep.join([*warned, str(old)])
        return old
    return app_dir / APP_FILE


def app_folders() -> list[str]:
    names = []
    for child in sorted(find_project().iterdir()):
        if child.name.startswith(".") or not child.is_dir():
            continue
        if is_app(child):
            names.append(child.name)
    return names


def is_enabled(name: str) -> bool:
    project = find_project()
    try:
        entry = root_app_entry(load_yaml(project / PROJECT_FILE), name)
        own = load_yaml(app_file(project / name))
    except ConfigError:
        return True
    return own.get("enabled", entry.get("enabled", True)) is not False


def find_apps() -> list[str]:
    """The apps every command acts on. `enabled: false` takes an app out."""
    return [name for name in app_folders() if is_enabled(name)]


def destroyable_apps() -> list[str]:
    return [name for name in app_folders() if is_enabled(name) or is_deployed(name)]


def current_app() -> str | None:
    """The enabled app whose folder holds the running run.py, else the working folder, or
    None."""
    try:
        parts = running_app_dir().resolve().relative_to(find_project()).parts
    except ValueError:
        return None
    return parts[0] if parts and parts[0] in find_apps() else None


def root_app_entry(root_cfg: dict, name: str) -> dict:
    for entry in root_cfg.get("apps") or []:
        if isinstance(entry, dict) and entry.get("name") == name:
            return entry
    return {}


def env_overrides(name: str) -> dict:
    prefix = "PDT_" + name.upper().replace("-", "_") + "_"
    out = {}
    for key, val in os.environ.items():
        if key.startswith(prefix):
            out[key[len(prefix):].lower()] = val
    return out


def mapping(cfg: dict, key: str, where: str) -> dict:
    value = cfg.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: {key}: must be a mapping of key: value lines")
    return value


def auth_section(web: dict, where: str) -> dict:
    if web.get("auth") is not None and not isinstance(web.get("auth"), dict):
        raise ConfigError(f"{where}: web.auth: must be a mapping with provider: and "
                          "allowed_domains:, allowed_groups:, or allowed_users:")
    return mapping(web, "auth", f"{where}: web")


def app_name_problem(name: str) -> str:
    # The name goes into cloud access rules (IAM resource patterns, Azure conditions), where
    # * ? $ { } match or expand to other apps' folders.
    if (name in ("", ".", "..") or any(c in name for c in "/\\\0*?${}")
            or Path(name).name != name):
        return (f"{name!r} is not an app name; use one folder name with no path separators "
                "and none of * ? $ { }")
    return ""


def merged_app(name: str) -> dict:
    problem = app_name_problem(name)
    if problem != "":
        raise ConfigError(problem)
    app_dir = find_project() / name
    if not is_app(app_dir):
        raise ConfigError(f"no app named {name!r} (no {name}/run.py, no .ps1 file in {name}/, "
                          f"and no {name}/Dockerfile next to a {APP_FILE})")
    root_cfg = load_yaml(find_project() / PROJECT_FILE)
    entry = root_app_entry(root_cfg, name)
    own_file = app_file(app_dir)
    own = load_yaml(own_file)
    entry_where = f"{PROJECT_FILE}: apps entry {name!r}"
    own_where = f"{name}/{own_file.name}"
    platform = {
        **mapping(root_cfg, "platform", PROJECT_FILE),
        **mapping(entry, "platform", entry_where),
        **mapping(own, "platform", own_where),
    }
    platform_from = next((where for section, where in ((own, own_where), (entry, entry_where))
                          if section.get("platform")), PROJECT_FILE)
    deployed = json.loads(os.environ.get(DEPLOYED_PLATFORM_ENV) or "{}")
    if deployed.get("app") == name:
        platform = deployed["platform"]
    from pdt import lifecycle
    docker_build, docker_build_from = "auto", ""
    alerts, alerts_from = [], PROJECT_FILE
    for section, where in ((root_cfg, PROJECT_FILE), (entry, entry_where), (own, own_where)):
        if "docker-build" in section:
            docker_build, docker_build_from = section["docker-build"], where
        if "alerts" in section:
            alerts, alerts_from = section["alerts"], where
    # Task Scheduler runs a task on the PC's own clock, so a Windows app always
    # runs on local time and any timezone it sets does not apply.
    own_job, entry_job = mapping(own, "job", own_where), mapping(entry, "job", entry_where)

    def job_key(key: str, default=None):
        """A `job:` key, else the same key at the top level, the app's file before the entry."""
        for section in (own_job, own, entry_job, entry):
            if key in section:
                return section[key]
        return default

    timezone = ("local" if platform.get("provider") == "windows" else
                job_key("timezone", platform.get("timezone", "Etc/UTC")))
    plan = unsaved() or {}
    platform.update(plan.get("platform", {}))
    storage = own.get("storage", entry.get("storage", True))
    storage_read = []
    if isinstance(storage, dict):
        storage_read = storage.get("read") or []
        storage = storage.get("enabled", True)
    permissions = own.get("permissions", entry.get("permissions"))
    starts = permissions.get("start") if isinstance(permissions, dict) else None
    return {
        "name": name,
        "dir": app_dir,
        "app_profile": own.get("app_profile", entry.get("app_profile", "job")),
        "schedule": plan.get("schedule", job_key("schedule")),
        "job": own_job or entry_job,
        "timezone": plan.get("timezone", timezone),
        "timezone_set": any("timezone" in section
                            for section in (own_job, own, entry_job, entry, platform, plan)),
        "platform": platform,
        "platform_from": platform_from,
        "config": {
            **mapping(entry, "config", entry_where),
            **mapping(own, "config", own_where),
            **env_overrides(name),
        },
        "env": mapping(own, "env", own_where) or mapping(entry, "env", entry_where),
        "storage": storage,
        "storage_read": storage_read,
        # The jobs of the project this app may start a run of (`permissions.start`).
        "permissions_start": [name for name in starts if isinstance(name, str)]
                             if isinstance(starts, list) else [],
        "web": mapping(own, "web", own_where) or mapping(entry, "web", entry_where),
        "resources": (mapping(own, "resources", own_where)
                      or mapping(entry, "resources", entry_where)),
        "auth": (auth_section(mapping(own, "web", own_where), own_where)
                 or auth_section(mapping(entry, "web", entry_where), entry_where)),
        "enabled": own.get("enabled", entry.get("enabled", True)),
        "run_scripts": own.get("run_scripts", entry.get("run_scripts")),
        "continue_on_error": own.get("continue_on_error", entry.get("continue_on_error", False)),
        "pause": own.get("pause", entry.get("pause", False)),
        "docker_build": docker_build,
        "docker_build_from": docker_build_from,
        "alerts": lifecycle.parse_alerts(alerts, alerts_from),
    }


# `pdt deploy --plan` changes no config file. A value that a deploy saves there (a schedule, a
# region, an account id) goes in this variable as JSON instead, so the provider script that the
# plan starts reads the same value.
PLAN_ENV = "PDT_PLAN_VALUES"


@contextmanager
def plan_only():
    previous = os.environ.get(PLAN_ENV)
    os.environ[PLAN_ENV] = "{}"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(PLAN_ENV, None)
        else:
            os.environ[PLAN_ENV] = previous


def unsaved() -> dict | None:
    raw = os.environ.get(PLAN_ENV)
    return None if raw is None else json.loads(raw)


def can_prompt(interactive: bool | None) -> bool:
    if interactive is not None:
        return interactive
    if os.environ.get("CLOUD_RUN_JOB", "").strip() != "" or unsaved() is not None:
        return False
    # A build server can give the job a terminal, so isatty alone is not enough.
    if os.environ.get("CI", "").strip() != "":
        return False
    from pdt import console
    return console.isatty(sys.stdin) and console.isatty(sys.stdout)


def keep_unsaved(key: str, value, platform: bool = False) -> bool:
    plan = unsaved()
    if plan is None:
        return False
    if platform:
        plan.setdefault("platform", {})[key] = value
    else:
        plan[key] = value
    os.environ[PLAN_ENV] = json.dumps(plan)
    return True


def save_app_key(app: dict, key: str, value) -> Path:
    """Write one top-level key into the app's pdt.yml, the most specific file.

    Edits the text rather than rewriting the yaml, so the user's comments survive,
    and holds the same lock and atomic replace as `save_platform_key`.
    """
    path = app_file(app["dir"])
    if keep_unsaved(key, value):
        return path
    text = ("true" if value else "false") if isinstance(value, bool) else yaml_quoted(value)
    with locked(path):
        lines = path.read_text(encoding="utf-8-sig").splitlines() if path.is_file() else []
        existing = next((i for i, line in enumerate(lines)
                         if not line.startswith((" ", "\t")) and line.split("#")[0].strip()
                         .startswith(f"{key}:")), None)
        if existing is not None:
            lines[existing] = f"{key}: {text}"
        else:
            lines.append(f"{key}: {text}")
        write_text_atomically(path, "\n".join(lines) + "\n")
    return path


def save_platform_key(app: dict, key: str, value: str, path: Path | None = None) -> Path:
    """Write one platform key into `path`, or else into pdt.yml when the app has the provider
    of pdt.yml, and into the app's pdt.yml when it does not."""
    # Edit the text rather than rewrite the yaml, so the user's comments survive.
    from pdt import console
    if path is None:
        project_file = find_project() / PROJECT_FILE
        root_cfg = load_yaml(project_file)
        if (root_cfg.get("platform") or {}).get("provider") == app["platform"].get("provider"):
            path = project_file
        else:
            path = app_file(app["dir"])
    shown = path.relative_to(find_project())
    if keep_unsaved(key, value, platform=True):
        console.note(f"Using {console.escape(key)} {console.value(value)}. A deploy saves it to "
                     f"{console.value(shown)}; this plan changes no file.")
        return path
    with locked(path):
        lines = path.read_text(encoding="utf-8-sig").splitlines() if path.is_file() else []
        start = next((i for i, line in enumerate(lines) if line.strip() == "platform:"), None)
        if start is None:
            lines += ["platform:", f"  {key}: {yaml_quoted(value)}"]
        else:
            end = start + 1
            while end < len(lines) and (lines[end].startswith((" ", "\t")) or lines[end].strip() == ""):
                end += 1
            block = range(start + 1, end)
            existing = next((i for i in block if lines[i].strip().startswith(f"{key}:")), None)
            if existing is not None:
                lines[existing] = f"{_indent(lines[existing])}{key}: {yaml_quoted(value)}"
            else:
                first = next((i for i in block
                              if lines[i].strip() and not lines[i].strip().startswith("#")), None)
                indent = _indent(lines[first]) if first is not None else "  "
                lines.insert((first if first is not None else start) + 1, f"{indent}{key}: {yaml_quoted(value)}")
        write_text_atomically(path, "\n".join(lines) + "\n")
    console.done(f"Saved {console.escape(key)} {console.value(value)} to {console.value(shown)}.")
    return path


def save_root_alerts(alerts: list[dict]) -> Path:
    """Write `alerts` as the top-level alerts: block of pdt.yml.

    Replaces only that block (with the same lock and atomic replace as
    `save_platform_key`), so comments elsewhere in the file survive.
    """
    path = find_project() / PROJECT_FILE
    block = ["alerts:" if alerts else "alerts: []"]
    for entry in alerts:
        for index, (key, value) in enumerate(entry.items()):
            if isinstance(value, list):
                text = "[" + ", ".join(_yaml_scalar(item) for item in value) + "]"
            else:
                text = _yaml_scalar(value)
            block.append(f"  {'- ' if index == 0 else '  '}{key}: {text}")
    with locked(path):
        lines = path.read_text(encoding="utf-8-sig").splitlines() if path.is_file() else []
        start = next((i for i, line in enumerate(lines)
                      if line.split("#")[0].rstrip().startswith("alerts:")), None)
        if start is None:
            lines += ([""] if lines and lines[-1].strip() else []) + block
        else:
            end = start + 1
            while end < len(lines) and (lines[end].startswith((" ", "\t", "-"))
                                        or lines[end].strip() == ""):
                end += 1
            while end > start + 1 and lines[end - 1].strip() == "":
                end -= 1
            lines[start:end] = block
        write_text_atomically(path, "\n".join(lines) + "\n")
    return path


def _trailing_comment(text: str) -> str:
    quote = None
    escaped = False
    for i, ch in enumerate(text):
        if escaped:
            escaped = False
        elif quote == '"' and ch == "\\":
            escaped = True
        elif quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1] in (" ", "\t")):
            start = i
            while start > 0 and text[start - 1] in (" ", "\t"):
                start -= 1
            return text[start:] if start > 0 else " " + text[i:]
    return ""


def save_managed_services(customer: str, sends: dict[str, bool], *,
                          update_customer: bool = False) -> Path:
    """Add a managed_services block with the customer and `sends`, or update the block that
    pdt.yml has. When `update_customer` is true, also replace or insert `customer:` (expanding
    a single-line `managed_services: {...}` block if needed)."""
    path = find_project() / PROJECT_FILE
    with locked(path):
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        start = next((i for i, line in enumerate(lines)
                      if line.split("#")[0].rstrip() == "managed_services:"), None)
        inline = next((i for i, line in enumerate(lines)
                       if line.startswith("managed_services:")), None) if start is None else None
        if inline is not None:
            if not update_customer:
                return path
            import yaml
            try:
                parsed = yaml.safe_load(lines[inline])
            except yaml.YAMLError:
                return path
            existing = parsed.get("managed_services") if isinstance(parsed, dict) else None
            updated: dict = {"customer": customer}
            if isinstance(existing, dict):
                for key, value in existing.items():
                    if key != "customer":
                        updated[key] = value
            updated.update(sends)
            comment = _trailing_comment(lines[inline][len("managed_services:"):])
            dumped = yaml.safe_dump({"managed_services": updated}, sort_keys=False).splitlines()
            dumped[0] += comment
            lines[inline:inline + 1] = dumped
        elif start is None:
            lines += ([""] if lines and lines[-1].strip() else []) + [
                "managed_services:", f"  customer: {_yaml_scalar(customer)}",
                *(f"  {key}: {'true' if value else 'false'}" for key, value in sends.items())]
        elif update_customer or sends:
            end = start + 1
            while end < len(lines) and (lines[end].startswith((" ", "\t")) or not lines[end].strip()):
                end += 1
            while end > start + 1 and not lines[end - 1].strip():
                end -= 1
            first = next((i for i in range(start + 1, end)
                          if lines[i].strip() and not lines[i].strip().startswith("#")), None)
            indent = _indent(lines[first]) if first is not None else "  "
            if update_customer:
                customer_line = next(
                    (i for i in range(start + 1, end)
                     if _indent(lines[i]) == indent
                     and re.match(r"""(?:customer|"customer"|'customer')\s*:""",
                                  lines[i][len(indent):])),
                    None,
                )
                if customer_line is not None:
                    comment = _trailing_comment(lines[customer_line].split(":", 1)[1])
                    lines[customer_line] = f"{indent}customer: {_yaml_scalar(customer)}{comment}"
                else:
                    lines.insert(start + 1, f"{indent}customer: {_yaml_scalar(customer)}")
                    end += 1
            if sends:
                lines[end:end] = [f"{indent}{key}: {'true' if value else 'false'}"
                                  for key, value in sends.items()]
        else:
            return path
        write_text_atomically(path, "\n".join(lines) + "\n")
    return path


def _yaml_scalar(value) -> str:
    import yaml
    if (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][\w:.-]*", value)
            and yaml.safe_load(value) == value):
        return value
    return yaml_quoted(value)


def set_app_enabled(name: str, enabled: bool) -> Path:
    return save_app_key({"dir": find_project() / name}, "enabled", enabled)


def _indent(line: str) -> str:
    return line[:len(line) - len(line.lstrip())]


def yaml_quoted(value: str) -> str:
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def write_text_atomically(path: Path, text: str, newline: str | None = None) -> None:
    # The temporary file sits in the same folder because a rename is atomic only
    # within one filesystem.
    tmp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, newline=newline,
                                      prefix=path.name + ".", suffix=".tmp", delete=False)
    try:
        with tmp:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    except BaseException:
        os.unlink(tmp.name)
        raise


@contextmanager
def locked(path: Path):
    # Hold an exclusive lock on a sibling .lock file while the caller reads and rewrites path.
    with open(path.with_name(path.name + ".lock"), "w") as handle:
        fd = handle.fileno()
        if os.name == "nt":
            import msvcrt
            # LK_LOCK gives up after 10 tries 1 s apart; a tool download holds the lock for minutes.
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    pass
            try:
                yield
            finally:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)


LOCKED_EXIT = 75
SERVICE_CHILD_ENV = "PDT_SERVICE_CHILD"
LOCK_PROJECT_ENV = "PDT_LOCK_PROJECT"


class LockHeld(ConfigError):
    """Another process holds a lock of this project."""


def try_lock(path: Path, project: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "w")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise LockHeld(f"Another process holds the lock {path} of the project {project.name}.") from None
    return handle


def lock_folder() -> tuple[Path, Path]:
    project = Path(os.environ.get(LOCK_PROJECT_ENV, "").strip() or find_project())
    state = project / STATE_DIR
    state.mkdir(exist_ok=True)
    (state / ".gitignore").write_text("*\n")
    return state / "locks", project


@contextmanager
def run_lock(app: str):
    folder, project = lock_folder()
    whole = try_lock(folder / "project.lock", project)
    try:
        own = try_lock(folder / f"app-{app}.lock", project)
    finally:
        whole.close()
    try:
        yield
    finally:
        own.close()


@contextmanager
def project_lock(apps: list[str] | tuple[str, ...] = ()):
    folder, project = lock_folder()
    held = [try_lock(folder / "project.lock", project)]
    try:
        for app in apps:
            held.append(try_lock(folder / f"app-{app}.lock", project))
        yield
    finally:
        for handle in held:
            handle.close()


STATE_DIR = ".pdt"


def _state_path(name: str = "state") -> Path:
    return find_project() / STATE_DIR / name


def read_state() -> dict:
    from pdt import console
    path = _state_path()
    if not path.is_file():
        return {}
    try:
        state = json.loads(path.read_text() or "{}")
    except ValueError:
        state = None
    if not isinstance(state, dict):
        console.warn(f"{console.value(f'{STATE_DIR}/{path.name}')} is not valid; "
                     "treating every app as not deployed")
        return {}
    for key, kind in (("deployed", list), ("platforms", dict), ("urls", dict)):
        if not isinstance(state.get(key) or kind(), kind):
            console.warn_once(f"{console.value(key)} in {console.value(f'{STATE_DIR}/{path.name}')} "
                              "is not valid; pdt ignores it")
            del state[key]
    return state


def write_state(state: dict, name: str = "state") -> None:
    if unsaved() is not None:
        return
    path = _state_path(name)
    path.parent.mkdir(exist_ok=True)
    # Self-ignoring, so projects created before this dir existed stay clean.
    (path.parent / ".gitignore").write_text("*\n")
    write_text_atomically(path, json.dumps(state, indent=2) + "\n")


@contextmanager
def state_locked():
    path = _state_path()
    path.parent.mkdir(exist_ok=True)
    with locked(path):
        yield


def mark_deployed(name: str, platform: dict | None) -> None:
    with state_locked():
        state = read_state()
        apps = set(state.get("deployed") or [])
        platforms = state.get("platforms") or {}
        if platform is None:
            apps.discard(name)
            platforms.pop(name, None)
            (state.get("urls") or {}).pop(name, None)
        else:
            apps.add(name)
            platforms[name] = platform
        state["deployed"] = sorted(apps)
        state["platforms"] = platforms
        write_state(state)


def record_url(name: str, url: str) -> None:
    """Record the URL of the deployed web app, so `pdt list` shows it with no cloud read."""
    with state_locked():
        state = read_state()
        if (state.get("urls") or {}).get(name) != url:
            state["urls"] = {**(state.get("urls") or {}), name: url}
            write_state(state)


def deployed_url(name: str) -> str | None:
    return (read_state().get("urls") or {}).get(name)


def deployed_platform(name: str) -> dict | None:
    """The platform section the app was last deployed with, or None when pdt has no record:
    the app is not deployed, a pdt older than the record deployed it, or the record is not valid."""
    platform = (read_state().get("platforms") or {}).get(name)
    return platform if isinstance(platform, dict) else None


def place(platform: dict) -> dict[str, str]:
    keys = ("provider", *PLACE_KEYS.get(platform.get("provider"), ()))
    return {key: str(platform[key]) for key in keys if str(platform.get(key) or "") != ""}


def deployed_places() -> dict[str, dict[str, str]]:
    return {name: place(platform)
            for name, platform in sorted((read_state().get("platforms") or {}).items())
            if isinstance(platform, dict)}


def is_deployed(name: str) -> bool:
    return name in (read_state().get("deployed") or [])


def _stamps(paths) -> list:
    return [[str(path), path.stat().st_mtime_ns if path.exists() else None] for path in paths]


def cached_apps() -> list[str]:
    """find_apps for tab completion, which runs pdt on every TAB. .pdt/apps keeps the names
    with the modification time of each path find_apps reads and of this file, whose code
    decides the names, so a TAB reads no yaml until one of them changes."""
    project = find_project()
    try:
        cache = json.loads((project / STATE_DIR / "apps").read_text())
        if cache["stamps"] == _stamps(Path(name) for name, _ in cache["stamps"]):
            return cache["apps"]
    except Exception:
        pass
    # Making .pdt changes the project folder's time, so it comes before the stamps.
    try:
        (project / STATE_DIR).mkdir(exist_ok=True)
    except OSError:
        return find_apps()
    # A new app folder changes the project folder's time; a new run.py, .ps1, pdt.yml, or
    # config.yml changes the time of the folder that holds it.
    folders = [child for child in sorted(project.iterdir())
               if not child.name.startswith(".") and child.is_dir()]
    stamps = _stamps([Path(__file__), project, project / PROJECT_FILE, *folders,
                      *(folder / name for folder in folders for name in (APP_FILE, OLD_APP_FILE))])
    apps = find_apps()
    try:
        write_state({"stamps": stamps, "apps": apps}, "apps")
    except OSError:
        pass
    return apps


def cron_expression(schedule) -> str:
    if not isinstance(schedule, str) or schedule.strip() == "":
        raise ConfigError("schedule is missing")
    text = schedule.strip()
    if text.lstrip("@") in SCHEDULE_SHORTHAND:
        return SCHEDULE_SHORTHAND[text.lstrip("@")]
    fields = text.split()
    if len(fields) != 5:
        raise ConfigError(
            f"schedule {schedule!r} is not a shorthand "
            f"({', '.join(SCHEDULE_SHORTHAND)}) or a 5-field cron expression")
    for field, (label, lo, hi) in zip(fields, CRON_FIELDS):
        _cron_values(field, lo, hi, label)
    return text


def windows_schedule_problem(cron: str) -> str:
    """Why Windows Task Scheduler cannot run this valid cron as written, or ""."""
    minute, hour, dom, month, dow = cron.split()
    hourly = hour == dom == month == dow == "*"
    if hourly and minute.startswith("*/"):
        step = minute[2:]
        if step.isdigit() and int(step) < 60 and 60 % int(step) == 0:
            return ""
        return (f"cron minute interval {minute!r} resets each hour, but a Windows Task "
                "Scheduler repetition interval does not; use an interval that divides 60")
    for label, field in [("minute", minute)] + ([] if hourly else [("hour", hour)]):
        if not field.isdigit():
            return f"Windows Task Scheduler requires one numeric {label}; got {field!r}"
    if hourly or dom == month == dow == "*":
        return ""
    if dom == month == "*":
        listed = [("day-of-week", dow)]
    elif dow == "*" and dom != "*":
        listed = [("day-of-month", dom)] + ([] if month == "*" else [("month", month)])
    else:
        return (f"cron {cron!r} cannot be represented faithfully by Windows Task "
                "Scheduler; use hourly, daily, weekly, monthly, yearly, '*/N * * * *', "
                "or a fixed-time cron restricted by either day-of-week or day-of-month")
    for label, field in listed:
        if "*" in field or "/" in field:
            return (f"Windows Task Scheduler cannot represent {label} field {field!r}; "
                    "use numbers, comma-separated numbers, or ranges")
    return ""


def _cron_values(field: str, lo: int, hi: int, label: str) -> set[int]:
    values = set()
    for part in field.split(","):
        if part == "":
            raise ConfigError(f"cron {label} field {field!r} contains an empty value")
        span, separator, step_text = part.partition("/")
        if separator and (step_text == "" or "/" in step_text):
            raise ConfigError(f"cron {label} field {field!r} has an invalid step")
        try:
            step = int(step_text) if separator else 1
        except ValueError:
            raise ConfigError(f"cron {label} field {field!r} has a non-numeric step")
        if step < 1:
            raise ConfigError(f"cron {label} field {field!r} has a step below 1")
        if span == "*":
            start, end = lo, hi
        elif "-" in span:
            numbers = span.split("-")
            if len(numbers) != 2:
                raise ConfigError(f"cron {label} field {field!r} has an invalid range")
            try:
                start, end = (int(number) for number in numbers)
            except ValueError:
                raise ConfigError(f"cron {label} field {field!r} has a non-numeric range")
        else:
            try:
                start = int(span)
            except ValueError:
                raise ConfigError(f"cron {label} field {field!r} is not numeric")
            end = hi if separator else start
        if start < lo or end > hi or start > end:
            raise ConfigError(
                f"cron {label} field {field!r} must be between {lo} and {hi}")
        values.update(range(start, end + 1, step))
    return values


DAY_WORDS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
MONTH_WORDS = ("January", "February", "March", "April", "May", "June", "July", "August",
               "September", "October", "November", "December")


def _words(items) -> str:
    items = list(items)
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " and " + items[-1]


def _ordinal(day: int) -> str:
    suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def _minutes_past(minutes: list[int]) -> str:
    if minutes == [0]:
        return "on the hour"
    return _words(f"{m} minute{'s' if m != 1 else ''}" if m else "0 minutes"
                  for m in minutes) + " past the hour"


def _day_words(days: list[int]) -> str:
    """Monday to Friday for a run of days, else each day named."""
    if len(days) >= 3 and days == list(range(days[0], days[-1] + 1)):
        return f"{DAY_WORDS[days[0]]} to {DAY_WORDS[days[-1]]}"
    return _words(DAY_WORDS[d] for d in days)


def _clock_times(minute: str, hour: str) -> list[str] | None:
    """The HH:MM times a minute and hour field name, or None when they are not plain lists."""
    if any(mark in field for field in (minute, hour) for mark in ("*", "/")):
        return None
    minutes = sorted(_cron_values(minute, 0, 59, "minute"))
    hours = sorted(_cron_values(hour, 0, 23, "hour"))
    if len(minutes) * len(hours) > 12:
        return None
    return [f"{h:02d}:{m:02d}" for h in hours for m in minutes]


def describe_schedule(schedule) -> str:
    """A schedule in the words an administrator would use, for a tooltip or a listing.

    Covers the shapes a job has: every N minutes, hourly, daily, on weekdays,
    on days of the month. Anything else stays as the cron expression.
    """
    cron = cron_expression(schedule)
    minute, hour, dom, month, dow = cron.split()
    if hour == dom == month == dow == "*":
        if minute == "*":
            return "every minute"
        if minute.startswith("*/"):
            return f"every {minute[2:]} minutes"
        if "/" not in minute:
            minutes = sorted(_cron_values(minute, 0, 59, "minute"))
            return f"{_minutes_past(minutes)}, every hour"
    if hour.startswith("*/") and dom == month == dow == "*" and minute.isdigit():
        return f"every {hour[2:]} hours, {_minutes_past([int(minute)])}"
    times = _clock_times(minute, hour)
    if times is None:
        return f"cron {cron}"
    when = "at " + _words(times)
    if dom == month == dow == "*":
        return f"every day {when}"
    if dom == month == "*":
        days = sorted({d % 7 for d in _cron_values(dow, 0, 7, "day-of-week")})
        return f"every {_day_words(days)} {when}"
    if dow == "*":
        days = _words(_ordinal(d) for d in sorted(_cron_values(dom, 1, 31, "day-of-month")))
        if month == "*":
            return f"on the {days} of every month {when}"
        months = _words(MONTH_WORDS[m - 1] for m in sorted(_cron_values(month, 1, 12, "month")))
        return f"on the {days} of {months} {when}"
    return f"cron {cron}"


def runs_per_month(cron: str) -> float:
    cron = cron_expression(cron)
    minute, hour, dom, month, dow = cron.split()
    per_day = (len(_cron_values(minute, 0, 59, "minute"))
               * len(_cron_values(hour, 0, 23, "hour")))
    months = _cron_values(month, 1, 12, "month")
    doms = _cron_values(dom, 1, 31, "day-of-month")
    dows = {d % 7 for d in _cron_values(dow, 0, 7, "day-of-week")}
    days = 0
    for offset in range(365):  # a representative non-leap year
        day = date(2025, 1, 1) + timedelta(days=offset)
        if day.month not in months:
            continue
        dom_hit = day.day in doms
        dow_hit = (day.weekday() + 1) % 7 in dows
        # cron rule: dom and dow are OR'd only when both are restricted
        if dom == "*" or dow == "*":
            hit = dom_hit and dow_hit
        else:
            hit = dom_hit or dow_hit
        if hit:
            days += 1
    return per_day * days / 12


SERVICE_ENV_FILES_ENV = "PDT_SERVICE_ENV_FILES"


def find_env_files(start: Path) -> list[Path]:
    folder = start.resolve()
    files = []
    while True:
        candidate = folder / ".env"
        if candidate.is_file():
            files.append(candidate)
        at_root = is_project(folder) or (folder / ".git").exists()
        if at_root or folder.parent == folder:
            break
        folder = folder.parent
    return files


def running_app_dir() -> Path:
    """The app folder of this process: where the running run.py is, else the working folder."""
    main = getattr(sys.modules.get("__main__"), "__file__", None)
    if main is not None and Path(main).name == "run.py":
        return Path(main).resolve().parent
    return Path.cwd()


def shown_path(path: Path) -> str:
    """`path` from the project folder when it is inside it, else in full."""
    try:
        return str(path.relative_to(find_project()))
    except (ValueError, ConfigError):
        return str(path)


def env_file_lines(start: Path) -> list[str]:
    """What load_env(start) reads, for the user: the .env files, and each name this
    terminal already sets with another value, which the .env value does not replace.
    Call it before load_env, which adds the .env values to the environment."""
    from dotenv import dotenv_values

    from pdt import console
    env = console.value(".env")
    named = os.environ.get(SERVICE_ENV_FILES_ENV)
    if named is not None:
        if not named:
            return [f"the pdt service started this command, and it read no {env} file"]
        return [f"the pdt service passed the values of these {env} files: "
                f"{', '.join(console.value(path) for path in named.split(os.pathsep))}"]
    files = find_env_files(start)
    if not files:
        return [f"no {env} file in {console.value(start.name)} or a folder above it, "
                "so pdt reads env vars only from this terminal"]
    if len(files) == 1:
        lines = [f"{env} file read: {console.value(shown_path(files[0]))}"]
    else:
        lines = [f"{env} files read, the first one wins: "
                 f"{', '.join(console.value(shown_path(path)) for path in files)}"]
    kept = sorted({name for path in files
                   for name, value in dotenv_values(path, encoding="utf-8-sig").items()
                   if name in os.environ and os.environ[name] != (value or "")})
    if kept:
        lines.append(f"this terminal already sets {', '.join(map(console.value, kept))}, "
                     f"so pdt uses that value and not the one in {env}")
    return lines


def load_env(start: Path) -> list[Path]:
    from dotenv import load_dotenv
    # Closest .env wins; parents only fill keys still empty.
    # Existing process env wins (override=False).
    files = find_env_files(start)
    for path in files:
        load_dotenv(path, override=False, encoding="utf-8-sig")
    load_env_json()
    return files


def load_env_json() -> None:
    # In the cloud, deploy mounts all app secrets as one json blob. Azure
    # serves the copy it cached at deploy time, so read the secret itself.
    raw = os.environ.get("PDT_ENV_JSON", "").strip()
    if os.environ.get("PDT_ENV_SECRET_RESOURCE", "").strip() != "":
        from pdt.utils import env_secret
        raw = env_secret.current() or raw
    if raw == "":
        return
    try:
        blob = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ConfigError(f"PDT_ENV_JSON is not valid json: {e}")
    for key, val in blob.items():
        os.environ.setdefault(key, str(val))


def is_set(values, name: str) -> bool:
    """<NAME>_B64 satisfies <NAME>_PATH, since deploy turns one into the other."""
    if str(values.get(name, "")).strip() != "":
        return True
    return name.endswith("_PATH") and str(values.get(name[:-5] + "_B64", "")).strip() != ""


def env_spec(app: dict) -> dict:
    """The app's env spec, with each env var the app's code reads that pdt.yml does not
    list: required, with `read_by` naming the file and line of its first read, or optional
    for a Python read that has a fallback (`os.environ.get`, `os.getenv`)."""
    spec = app["env"]
    # Each alerts entry's secrets (a Slack webhook, the values of an email method) are
    # required, and its optional values are optional, so deploy sends them to the job.
    from pdt import lifecycle
    required = list(spec.get("required") or [])
    optional = list(spec.get("optional") or [])
    for entry in app.get("alerts") or []:
        for name in lifecycle.TRANSPORTS[entry["type"]].secrets(entry):
            if name not in required:
                required.append(name)
        for name in lifecycle.TRANSPORTS[entry["type"]].optional(entry):
            if name not in optional:
                optional.append(name)
    if required != list(spec.get("required") or []):
        spec = {**spec, "required": required}
    if optional != list(spec.get("optional") or []):
        spec = {**spec, "optional": optional, "alerts_optional": [
            name for name in optional if name not in (app["env"].get("optional") or [])]}
    if not powershell_scripts(app["dir"]):
        from pdt import python_env
        read_by, optional = python_env.unlisted_env_reads(app["dir"], spec)
        if not read_by and not optional:
            return spec
        return {**spec, "required": [*(spec.get("required") or []), *read_by],
                "optional": [*(spec.get("optional") or []), *optional], "read_by": read_by}
    from pdt import powershell, pwsh
    try:
        read_by = powershell.unlisted_env_reads(powershell.extract(app["dir"]), spec)
    except (pwsh.PwshError, powershell.PowerShellError) as e:
        raise ConfigError(str(e))
    return {**spec, "required": [*(spec.get("required") or []), *read_by], "read_by": read_by}


def found_env_lines(app: dict) -> list[str]:
    """The env vars the app's code reads that its own pdt.yml does not list, as lines for
    the user, or none. Raises ConfigError, like env_spec."""
    from pdt import console
    spec = env_spec(app)
    found = [(name, f"required, {_code_line(where)}")
             for name, where in (spec.get("read_by") or {}).items()]
    listed = {*(app["env"].get("optional") or []), *(spec.get("alerts_optional") or [])}
    optional = [name for name in spec.get("optional") or [] if name not in listed]
    if optional:
        from pdt import python_env
        first: dict[str, str] = {}
        for where, name, _kind in python_env.reads(app["dir"]):
            first.setdefault(name, _code_line(where))
        found += [(name, f"optional, {first.get(name, 'the code')}") for name in optional]
    if not found:
        return []
    own_file = f"{app['name']}/{app_file(app['dir']).name}"
    return console.rows(f"env vars the code reads that {console.value(own_file)} does not list:",
                        found)


def _code_line(where: str) -> str:
    """`report.ps1:4` as `report.ps1 line 4`, the file name bold."""
    from pdt import console
    file, _, line = where.rpartition(":")
    return f"{console.value(file)} line {line}"


def check_env(env_spec: dict, values=None) -> list[str]:
    if values is None:
        values = os.environ
    problems = []
    read_by = env_spec.get("read_by") or {}
    for name in env_spec.get("required") or []:
        if is_set(values, name):
            continue
        if name in read_by:
            read = f'os.environ["{name}"]' if read_by[name].split(":")[0].endswith(".py") else f"$env:{name}"
            problems.append(f"missing required env var {name} ({read_by[name]} reads {read})")
        else:
            problems.append(f"missing required env var {name}")
    groups = env_spec.get("one_of") or []
    if groups:
        satisfied = False
        for group in groups:
            complete = True
            for name in group:
                if not is_set(values, name):
                    complete = False
            if complete:
                satisfied = True
        if not satisfied:
            choices = " or ".join(" + ".join(group) for group in groups)
            problems.append(f"set one of: {choices}")
    return problems


def missing_env(app: dict) -> str:
    """check_env's problems for `app` as one message, or "" when nothing is missing.

    The message names each missing var, where pdt looked, and the fix. A
    deployed job (PDT_ENV_SECRET_RESOURCE set) reads the app's cloud secret,
    so its fix is `pdt secrets <app> save`; anywhere else the fix is a .env line.
    A var that only a script's read requires can also move to env: optional:.
    """
    try:
        spec = env_spec(app)
    except ConfigError as e:
        return str(e)
    problems = check_env(spec)
    if not problems:
        return ""
    secret = os.environ.get("PDT_ENV_SECRET_RESOURCE", "").strip()
    files = find_env_files(app["dir"])
    if SERVICE_ENV_FILES_ENV in os.environ:
        looked = "the environment that the pdt service passed"
        fix = ("add each one as NAME=value to a .env file in the project that the service serves, "
               "then run the command again")
    elif secret != "":
        looked = f"the app's cloud secret {secret}"
        fix = (f"add each one as NAME=value to the .env file in your pdt project, "
               f"then run `pdt secrets {app['name']} save`")
    else:
        if files:
            looked = f"{', '.join(str(path) for path in files)} and the environment"
            target = files[0]
        else:
            try:
                target = find_project(app["dir"]) / ".env"
            except ConfigError:
                target = app["dir"] / ".env"
            looked = (f"the environment; there is no .env file in {app['dir']} "
                      "or a folder above it")
        fix = f"add each one as NAME=value to {target}, then run the command again"
    message = f"{'; '.join(problems)}. pdt looked in {looked}. To fix it, {fix}."
    if any(not is_set(os.environ, name) for name in spec.get("read_by") or {}):
        message += (f" If a script works without one that it reads, list that one under "
                    f"env: optional: in {app['name']}/{app_file(app['dir']).name} instead.")
    return message


def key_problems(where: str, section: dict, allowed: set[str] | None) -> list[str]:
    # allowed=None means free-form (the config: section).
    problems = []
    for key in section:
        if allowed is None and key not in CONFIG_REJECTS:
            continue
        if allowed is not None and key in allowed:
            continue
        if key in RETIRED_KEYS:
            problems.append(f"{where}: {key!r} {RETIRED_KEYS[key]}")
        elif key in KEY_HOME:
            problems.append(f"{where}: {key!r} belongs in {KEY_HOME[key]}, not here")
        else:
            problems.append(f"{where}: unknown key {key!r}")
    return problems


def app_section_problems(where: str, section: dict) -> list[str]:
    problems = key_problems(where, section, APP_KEYS)
    for key, allowed in (("platform", PLATFORM_KEYS), ("config", None), ("env", ENV_KEYS)):
        try:
            block = mapping(section, key, where)
        except ConfigError as e:
            problems.append(str(e))
            continue
        problems.extend(key_problems(f"{where}: {key}", block, allowed))
        if key == "env":
            problems.extend(env_shape_problems(f"{where}: env", block))
    return problems


def env_shape_problems(where: str, env: dict) -> list[str]:
    problems = []
    for key in ("required", "optional"):
        names = env.get(key)
        if names is not None and not (
                isinstance(names, list) and all(isinstance(n, str) for n in names)):
            problems.append(f"{where}: {key} must be a list of env var names")
    groups = env.get("one_of")
    if groups is not None and not (
            isinstance(groups, list)
            and all(isinstance(g, list) and all(isinstance(n, str) for n in g) for g in groups)):
        problems.append(f"{where}: one_of must be a list of lists of env var names")
    return problems


def validate() -> list[str]:
    return [problem for _app, problem in validate_by_app()]


def validate_by_app(names: list[str] | None = None) -> list[tuple[str | None, str]]:
    """Each problem with the app it belongs to, or None when it belongs to the
    project or to more than one app. `names` limits the app checks to those apps."""
    problems = []
    try:
        root_cfg = load_yaml(find_project() / PROJECT_FILE)
    except ConfigError as e:
        return [(None, str(e))]
    problems.extend(key_problems(PROJECT_FILE, root_cfg, ROOT_KEYS))
    if "pdt_migration" in root_cfg:
        from pdt import migrations
        problem = migrations.stamp_problem(root_cfg["pdt_migration"])
        if problem:
            problems.append(f"{PROJECT_FILE}: {problem}")
    if not isinstance(root_cfg.get("error-watch", True), bool):
        problems.append(f"{PROJECT_FILE}: error-watch must be true or false")
    if "alerts" in root_cfg:
        from pdt import lifecycle
        try:
            lifecycle.parse_alerts(root_cfg["alerts"], PROJECT_FILE)
        except ConfigError as e:
            problems.append(str(e))
    if "managed_services" in root_cfg:
        from pdt import managed_services
        problems.extend(managed_services.problems(root_cfg["managed_services"], app_folders()))
    entries = root_cfg.get("apps")
    if entries is not None and not isinstance(entries, list):
        problems.append(f"{PROJECT_FILE}: apps must be a list, one `- name: <app>` per app")
        entries = []
    for entry in entries or []:
        if not isinstance(entry, dict) or "name" not in entry:
            problems.append(f"{PROJECT_FILE}: every apps entry needs a name")
            continue
        if entry["name"] not in app_folders():
            problems.append(f"{PROJECT_FILE}: app {entry['name']!r} has no directory with a run.py or a .ps1 file")
    found = [(None, problem) for problem in problems]
    found += [(name, problem) for name in (find_apps() if names is None else names)
              for problem in validate_app(name)]
    # Every app re-checks the shared platform: block; report it once.
    owners = {}
    for name, problem in found:
        owners[problem] = name if owners.get(problem, name) == name else None
    return [(name, problem) for problem, name in owners.items()]


def builds_image(platform: dict) -> bool:
    """True when deploying with this platform builds a container image."""
    return platform.get("provider") in CONTAINER_PROVIDERS


def dockerfile_problem(platform: dict) -> str:
    """Why an app's own Dockerfile would be ignored, or "" when it is used."""
    if builds_image(platform):
        return ""
    return f"not used by the {platform.get('provider')} provider"


def validate_app(name: str) -> list[str]:
    own_file = app_file(find_project() / name)
    where = f"{name}/{own_file.name}"
    try:
        root_cfg = load_yaml(find_project() / PROJECT_FILE)
        own = load_yaml(own_file)
    except ConfigError as e:
        return [str(e)]
    problems = []
    if (find_project() / name / OLD_APP_FILE).is_file() and own_file.name == APP_FILE:
        problems.append(f"{name} holds both {name}/{APP_FILE} and {name}/{OLD_APP_FILE}. "
                        f"pdt reads {name}/{APP_FILE} and ignores {name}/{OLD_APP_FILE}; "
                        f"move what you need into {APP_FILE} and delete {OLD_APP_FILE}")
    try:
        platform = mapping(root_cfg, "platform", PROJECT_FILE)
    except ConfigError as e:
        problems.append(str(e))
        platform = {}
    problems.extend(key_problems(f"{PROJECT_FILE}: platform", platform, PLATFORM_KEYS))
    entry = root_app_entry(root_cfg, name)
    problems.extend(app_section_problems(f"{PROJECT_FILE}: apps entry {name!r}", entry))
    problems.extend(app_section_problems(where, own))
    own_name = own.get("name")
    if own_name is not None and own_name != name:
        problems.append(f"{where}: name {own_name!r} does not match directory {name!r}")
    try:
        app = merged_app(name)
    except ConfigError as e:
        if str(e) not in problems:
            problems.append(str(e))
        return problems
    from pdt import providers

    provider = app["platform"].get("provider")
    if provider not in PROVIDERS:
        problems.append(
            f"{name}: platform.provider must be one of: {', '.join(PROVIDERS)}. "
            f"Set it under platform: in the project's {PROJECT_FILE}, or in {where}.")
    if provider in providers.CLOUDS:
        problems.extend(f"{name}: {problem}" for problem in
                        providers.CLOUDS[provider].platform_problems(app["platform"]))
    from pdt import sizes
    problems.extend(sizes.problems(app, provider, where if "resources" in own
                                   else f"{PROJECT_FILE}: apps entry {name!r}"))
    if provider == "google-cloud":
        oauth_id = app["platform"].get("oauth_client_id")
        if oauth_id is not None and (not isinstance(oauth_id, str) or not oauth_id.strip()):
            problems.append(f"{name}: platform.oauth_client_id must be a non-empty OAuth client ID")
    if app["app_profile"] == "web":
        from pdt import web_app
        problems.extend(web_app.problems(app, provider))
    elif app["app_profile"] == "job":
        problems.extend(job_problems(app, provider))
    else:
        problems.append(f"{name}: app_profile must be one of: job, web")
    problems.extend(f"{where}: {problem}" for problem in
                    storage_problems(app, own.get("storage", entry.get("storage", True))))
    problems.extend(f"{where}: {problem}" for problem in
                    permissions_problems(app, own.get("permissions", entry.get("permissions"))))
    if not isinstance(app["enabled"], bool):
        problems.append(f"{where}: enabled must be true or false")
    if not isinstance(app["continue_on_error"], bool):
        problems.append(f"{where}: continue_on_error must be true or false")
    problems.extend(f"{where}: {problem}" for problem in run_scripts_problems(app))
    if not isinstance(app["pause"], bool):
        problems.append(f"{where}: pause must be true or false")
    if app["docker_build_from"] and not builds_image(app["platform"]):
        problems.append(f"{app['docker_build_from']}: docker-build: "
                        f"{dockerfile_problem(app['platform'])}; remove the key")
    elif app["docker_build"] not in DOCKER_BUILDS:
        problems.append(f"{app['docker_build_from']}: docker-build must be "
                        f"{', '.join(DOCKER_BUILDS[:-1])}, or {DOCKER_BUILDS[-1]}")
    return problems


STORE_NAMES = {"aws": "AWS", "azure": "Azure", "google-cloud": "Google Cloud", "windows": "Windows"}


def storage_read(app: dict) -> list[str]:
    return app["storage_read"]


def storage_problems(app: dict, storage) -> list[str]:
    """The problems of the app's raw `storage:` value: `true`, `false`, or a mapping."""
    if isinstance(storage, bool):
        return []
    if not isinstance(storage, dict):
        return ["storage must be true, false, or a map with a read: list of app names"]
    problems = key_problems("storage", storage, STORAGE_KEYS)
    if not isinstance(storage.get("enabled", True), bool):
        problems.append("storage.enabled must be true or false")
    names = storage.get("read")
    if names is None and "enabled" in storage:
        return problems
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        return problems + ["storage.read must be a list of app names"]
    provider = app["platform"].get("provider")
    if (app["app_profile"] == "job" and provider in PROVIDERS
            and provider not in ("aws", "azure", "google-cloud")):
        problems.append("storage.read works with the aws, azure, and google-cloud providers "
                        f"only, and this app uses {provider}; remove the key")
        provider = None
    apps = app_folders()
    for name in dict.fromkeys(names):
        if names.count(name) > 1:
            problems.append(f"storage.read names {name!r} more than once; keep one")
        if app_name_problem(name) != "":
            problems.append(f"storage.read: {app_name_problem(name)}")
        elif name == app["name"]:
            problems.append(f"storage.read names {name!r}, which is this app; "
                            "an app already reads its own folder, so remove the name")
        elif name not in apps:
            problems.append(f"storage.read names {name!r}, which is not an app of this project")
        else:
            try:
                other = merged_app(name)
            except ConfigError:
                continue
            if other["storage"] is False:
                problems.append(f"storage.read names {name!r}, which has storage: false, "
                                "so it has no folder to read")
            other_provider = other["platform"].get("provider")
            if provider in PROVIDERS and other_provider in PROVIDERS and other_provider != provider:
                problems.append(f"storage.read names {name!r}, which uses the {other_provider} "
                                f"provider, so its folder is not in the {STORE_NAMES[provider]} store")
    return problems


# The providers on which an app may start another app's job: each cloud provider.
START_PROVIDERS = ("aws", "azure", "google-cloud")


def permissions_problems(app: dict, permissions) -> list[str]:
    """The problems of the app's raw `permissions:` value: missing, or a mapping whose `start`
    lists other jobs of the project on the same cloud provider."""
    if permissions is None:
        return []
    if not isinstance(permissions, dict):
        return ["permissions must be a map, such as permissions: start: [other-app]"]
    problems = key_problems("permissions", permissions, PERMISSIONS_KEYS)
    names = permissions.get("start")
    if names is None:
        return problems
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        return problems + ["permissions.start must be a list of app names"]
    provider = app["platform"].get("provider")
    if names and provider in PROVIDERS and provider not in START_PROVIDERS:
        return problems + [f"permissions.start works with the {', '.join(START_PROVIDERS[:-1])}, "
                           f"and {START_PROVIDERS[-1]} providers only, and this app uses "
                           f"{provider}; remove the key"]
    apps = app_folders()
    for name in dict.fromkeys(names):
        if names.count(name) > 1:
            problems.append(f"permissions.start names {name!r} more than once; keep one")
        if app_name_problem(name) != "":
            problems.append(f"permissions.start: {app_name_problem(name)}")
        elif name == app["name"]:
            problems.append(f"permissions.start names {name!r}, which is this app; an app "
                            "cannot start itself, so remove the name")
        elif name not in apps:
            problems.append(f"permissions.start names {name!r}, which is not an app of this "
                            "project")
        else:
            try:
                other = merged_app(name)
            except ConfigError:
                continue
            if other["app_profile"] != "job":
                problems.append(f"permissions.start names {name!r}, which is a "
                                f"{other['app_profile']} app; only a job has runs to start")
            other_provider = other["platform"].get("provider")
            if provider in PROVIDERS and other_provider in PROVIDERS and other_provider != provider:
                problems.append(f"permissions.start names {name!r}, which uses the "
                                f"{other_provider} provider; an app can start only jobs on its "
                                f"own provider, {provider}")
    return problems


def job_problems(app: dict, provider: str) -> list[str]:
    """The checks of a job's `job:` section and schedule."""
    name = app["name"]
    problems = key_problems(f"{name}/{APP_FILE}: job", app["job"], JOB_KEYS)
    if app["schedule"] is not None:
        try:
            cron = cron_expression(app["schedule"])
        except ConfigError as e:
            problems.append(f"{name}: {e}")
        else:
            problem = windows_schedule_problem(cron) if provider == "windows" else ""
            if problem != "":
                problems.append(f"{name}: schedule: {problem}")
    if app["web"]:
        problems.append(f"{name}: web: only an app with app_profile: web uses this "
                        "section; remove it, or set app_profile: web")
    return problems


def run_scripts_problems(app: dict) -> list[str]:
    scripts = app["run_scripts"]
    if scripts is None:
        return []
    available = powershell_scripts(app["dir"])
    if not available:
        return ["run_scripts only applies to an app made of .ps1 files; remove the key"]
    if any(script.lower() == "run.ps1" for script in available):
        return ["run.ps1 and run_scripts cannot both be present; keep one"]
    not_a_list = "run_scripts must be a list of .ps1 file names in the order to run them"
    if not isinstance(scripts, list) or scripts == []:
        return [not_a_list]
    if not all(isinstance(script, str) for script in scripts):
        return [not_a_list]
    return [f"run_scripts names {script!r}, which is not a .ps1 file in {app['name']}/"
            for script in scripts if script not in available]
