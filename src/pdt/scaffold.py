"""Create a project (`pdt init`) and add apps to it (`pdt new`)."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from pdt import config, console, deploy, powershell, pwsh, regions, watch
from pdt.version import release
from pdt.config import (APP_FILE, PROJECT_FILE, ConfigError, app_name_problem, find_project,
                        merged_app, powershell_scripts)
from pdt.utils.env_secret import private_file

EXAMPLES = Path(__file__).resolve().parent / "examples"
STARTER = "hello-world"

ART = """
                   +  ·.    .     .    .·  °
            ·.·  +  .*  .°.   +··   °°·  ·*  +  ·++
             · * .* ° ·  .  ++·..·°  ·  . · *. . .
          °.+··°   ██████╗ ██████╗ ████████╗   *··°··
       ·   ·.·*    ██╔══██╗██╔══██╗╚══██╔══╝    ··*°   °
                ·  ██████╔╝██║  ██║   ██║     ·
            ···    ██╔═══╝ ██║  ██║   ██║       °°·
       .    ++ *°  ██║     ██████╔╝   ██║     *. ..    ·
         ° +  °·   ╚═╝     ╚═════╝    ╚═╝      .*  + °
         · .   ·  °·                       °.  *   . +

                      PROCESS DEPLOY TOOL

                           welcome!
"""

PROVIDER_CHOICES = [
    ("azure", "Microsoft Azure"),
    ("aws", "Amazon Web Services"),
    ("google-cloud", "Google Cloud"),
    ("windows", "This Windows PC, using Task Scheduler"),
    ("", "Decide later"),
]
NAMES = {**regions.PROVIDER_NAMES, "windows": "Windows Task Scheduler"}
PLATFORM_TEMPLATE = "#platform:"


def _needed(answer: str) -> str:
    return "" if answer.strip() != "" else "This one is needed. Please type a value."


TIMEZONE_QUESTION = ("timezone", "Which time zone should the schedules use?",
                     regions.local_timezone, _needed)

# Ask only what pdt cannot supply. Every provider learns its own account,
# subscription, or project from the credentials at deploy time and writes the
# answer back.
PROVIDER_QUESTIONS = {
    "azure": [
        ("region", regions.question("azure"), lambda: regions.suggest_region("azure"), _needed),
    ],
    "aws": [
        ("region", regions.question("aws"), lambda: regions.suggest_region("aws"), _needed),
        TIMEZONE_QUESTION,
    ],
    "google-cloud": [
        ("region", regions.question("google-cloud"),
         lambda: regions.suggest_region("google-cloud"), _needed),
        TIMEZONE_QUESTION,
    ],
    "windows": [],
    "": [],
}

SYSTEM_FOLDERS = (
    "/usr", "/etc", "/bin", "/sbin", "/opt", "/var", "/Library", "/System",
    "/Applications", "/private", "/tmp", "C:\\Windows", "C:\\Program Files",
)

GITIGNORE_TEXT = """\
.env
.env.*
.secrets/
.pdt/
*.lock
__pycache__/
.venv/
.DS_Store
"""

ENV_TEXT = """\
# Secrets and settings for this project. Never commit this file.
# Each app folder has an env.template listing the names it needs.
"""

# When AGENTS_TEXT last changed, from `date -u +%s`. A pdt with an older text leaves a newer
# one in a project as it is (pdt.agents_file).
AGENTS_ID = 1797952640

AGENTS_TEXT = """\
# AGENTS.md

This folder is a pdt project: a set of apps—scheduled jobs (`app_profile: job`, the default) and web apps (`app_profile: web`). Every folder holding a `pdt.yml` and a `run.py` is a Python app; a folder holding a `pdt.yml` and `.ps1` files with no `run.py` is a PowerShell job; a web app folder may hold a `Dockerfile` and `pdt.yml` with no `run.py`. The `pdt.yml` at the top of the project holds settings shared by every app.

## Choose how to build an app

The user describes a problem, not a design. Choose the design yourself with the rules below, and tell the user in one plain sentence what the app will do. Do not ask the user to choose a tool, and do not expect them to know Meltano, taps, targets, or dbt. Ask only what they know: which systems and records, which system is right when two disagree, how often it runs, and what it must never change.

- **An integration is a Meltano app**, built as [Integrations](#integrations) says. An integration moves records from one system to another, or keeps the records of two systems the same: an HR system to a calendar, a CRM to an ERP, a directory to a ticket system, an API to a database. This holds when the user says "sync", "connect", "import", "tap", "target", or "sink", and when the job looks small enough for one script: it still has to compare both systems, read what changed, and show its changes before it makes them.
- **Any other job is a plain `run.py` or PowerShell app**: a report, an alert, an export to a file, a check, or a cleanup inside one system.
- **A page or a tool that people open is a web app.**
- When the user asks for another design, or wants to extend an integration that the project already has, follow that design instead.

## Integrations

Start from a working integration, not from an empty folder. The model is `salesforce-netsuite-customer-sync`: use that folder when this project has it, or else read it at https://github.com/AutoIDM/pdt-examples/tree/main/salesforce-netsuite-customer-sync. Read its `run.py`, `meltano.yml`, `Dockerfile`, and `transform/` before you write anything. Copy its structure into a new app folder, and replace the two systems, the dbt models, and the names. Leave out what belongs only to Salesforce or NetSuite, such as the refresh token scripts. Where the model and the rules below differ, follow the rules.

- **Files.** The app folder is a complete Meltano project: `run.py`, `pdt.yml`, `env.template`, `meltano.yml`, `Dockerfile` and `.dockerignore` (not on the `windows` provider), `extract/` and `load/` for connectors kept in the folder, and `transform/` for dbt.
- **`run.py` only starts Meltano.** It checks the env vars, pulls `state/`, runs `meltano run <jobs>`, and pushes `state/` back, also after a failed run. With `--install-only` it runs `meltano install` and stops; the `Dockerfile` runs that when the image builds. Keep each API call in a tap or a target, and each business rule in dbt.
- **Four Meltano jobs.** `extract` copies the records of both systems into DuckDB. `transform` runs dbt, which compares them and builds one table for each kind of change, such as create and update. `artifacts` writes those tables as CSV files to review. `load` sends them to the target system. Only `load` changes another system.
- **Safe by default.** `PDT_STEPS` names the jobs of a run. Without it, a run does everything but `load` and does not save `state/`, so `pdt run <name>` shows the planned changes and makes none. List `PDT_STEPS` under `env: optional:`, keep it out of `.env`, and set it on the deployed job with `pdt secrets <name> set PDT_STEPS`. Show the user the planned changes in plain words before the first run with `load`.
- **Connectors.** For each system, use the first that exists: a connector already in this project, one on https://hub.meltano.com, or a new one that you write with the Meltano Singer SDK in `extract/tap-<system>` or `load/target-<system>`. Check that it reads or writes the records you need. Pin it to a release or a full commit. A connector in the app folder needs `namespace`, `executable`, and `capabilities` in `meltano.yml`.
- **Versions.** These work together, so use them as they are. Python 3.13 (`python: '3.13'` in `meltano.yml`, and a Python 3.13 image in the `Dockerfile`, with `git` installed), `meltano==4.4.1` in the header of `run.py`, and these `pip_url` values:
  - `target-duckdb`: `git+https://github.com/MeltanoLabs/target-duckdb.git@004c2f2c41be738ce9e726c3609571776478686d duckdb==1.5.5`
  - `tap-duckdb`: `git+https://github.com/MeltanoLabs/tap-duckdb.git@ba2a6cca5a1c5d3961a8a9975056920f2135078e duckdb==1.5.5 setuptools==80.9.0 sqlalchemy==2.0.54`
  - `target-csv`: `git+https://github.com/MeltanoLabs/target-csv.git@b720f4facaabcb70d0920856c69000d5d2191468 tzdata`
  - `dbt`: `dbt-core==1.10.1 dbt-duckdb==1.11.0 duckdb==1.5.5`
- **Bookmarks.** Keep them in `state/`: set `MELTANO_DATABASE_URI` to `"sqlite:///" + (state_dir / "meltano.db").as_posix()`. Do not use `MELTANO_STATE_BACKEND_URI` with a `file://` folder, which fails on Windows.
- **Check it** with `uv run --script run.py --install-only` in the app folder, then `pdt validate <name>`, then `pdt run <name>`.
- The reasons, and more detail: https://github.com/AutoIDM/pdt/blob/main/docs/platforms.md#meltano-apps

## Working here

- Start a new app that is not an integration with `pdt new <name> --from <example>`; `pdt examples` lists the starting points. Do not copy an app folder by hand, except to start an integration.
- An app declares its Python dependencies in the script header at the top of its `run.py`. Its `pdt-cli` pin is the pdt version the app runs with. Keep it at the newest pdt release with `pdt upgrade`, which also upgrades pdt itself, and run `pdt deploy <name>` after it raises the pin so the deployed app uses it too.
- `pdt_migration:` in the top `pdt.yml` is the id of the newest pdt migration the project went through; never edit it. When a newer pdt moves or renames a setting, pdt rewrites the project's `pdt.yml` files itself before the next command and prints a `Migrated` line for each; commit those changes. Write settings only in the shape the docs show now.
- List the env vars an app reads under `env:` in its own `pdt.yml`. Their values go in `.env`, which is never committed; `pdt deploy` and `pdt secrets <name> save` upload the ones that are set as cloud secrets. Never print `.env` secret values; use `pdt secrets <name> diff` to inspect drift and pipe single values to `pdt secrets <name> set NAME`. Each `$env:NAME` a PowerShell job's scripts read is required even when `pdt.yml` does not list it; list it under `env: optional:` when the scripts work without it. The same holds for each `os.environ["NAME"]` a Python app's `.py` files read; `os.environ.get("NAME")` and `os.getenv("NAME")` make it optional. Names starting with `PDT_` are skipped by the scanner, so always list any `PDT_` env vars your app needs under `env:`.
- Safe workflow: check apps with `pdt list --json` and `pdt validate [<name>] --json`, test locally with `pdt run <name>`, preview any deploy with `pdt deploy <name> --plan` and show the plan and monthly cost estimate before running `pdt deploy <name> --yes`. Never edit `.pdt/state`.
- Respect app profiles: a scheduled job (`app_profile: job`, default) sets `job.schedule` and runs on AWS, Azure, Google Cloud, or Windows; a web app (`app_profile: web`) must not set `schedule`, requires `web.auth` (`provider: google` on Google Cloud, `provider: microsoft` on Azure, with `allowed_domains` and/or `allowed_groups`), listens on `0.0.0.0` at `PDT_PORT`, reads the signed-in visitor via `pdt.utils.auth.current_user(headers)`, links Sign out to `pdt.utils.auth.sign_out_url()` (see the `web-hello` example), and deploys to Google Cloud or Azure.
- Check a deployed app with `pdt health`, list a job's runs with `pdt runs <name> [--count 5] [--since 3d] [--span 1d]`, and read logs with `pdt logs <name> [N] [--count 5] [--since 3d] [--span 1d] --failed --errors` (`--id ID` picks a run by the id `pdt runs` shows; the last 20 lines; `--lines 50` for more, `--head` for the first lines, `--full` for all, `--follow` to wait for a running run's lines); add `--json` to any of them for machine-readable output. Pause a deployed app with `pdt pause <name>` (stops a job's schedule or a web app's server and writes `pause: true`), resume it with `pdt unpause <name>`, and trigger a deployed job or open a deployed web app with `pdt run <name> --deployed`. Configure Slack or Teams alerts with `pdt alerts setup` and `pdt alerts test`, or view everything locally with `pdt gui`.
- An app sends an alert of its own with `from pdt.utils import alerts` and `alerts.send("reports:over-limit", "summary text", link=url, name=value)`, or with `pdt alert reports:over-limit "summary text" --link URL --field name=value` from PowerShell or any other program. The name is `<group>:<name>`, never in the groups `app` or `job`. An `alerts:` entry gets it only when its `events` lists the name, a pattern such as `"reports:*"`, or `all`. To send at most once a day, keep the date of the last alert in `state/`.
- Read the files an app keeps in its data store with `pdt storage <name> ls [PATH] [--recursive] [--json]`, `pdt storage <name> get PATH`, and `pdt storage <name> query SQL`. When a run stopped but still holds the state lock, `pdt storage <name> unlock` releases it. A job on `aws`, `azure`, or `google-cloud` reads another app's files with `storage.store(app="OTHER")` or `storage.read_only("OTHER").fetch(...)` once listed under `storage: read:`; a web app on `google-cloud` reads them mounted at `/pdt/storage/<other>/`. Inside any running app (`pdt run` or deployed), `pdt storage OTHER ls [PATH]` and `pdt storage OTHER get PATH [DEST]` read an app in `storage.read` using the app's own identity; a web app on `azure` has no mounted folder and reads them this way.
- Built-in Python helpers (`pdt.utils`): `pdt.utils.log` (`log`, `die`), `pdt.utils.alerts` (`send`), `pdt.utils.storage` (`store`, `sync`, `read_only`), `pdt.utils.send_email` (`send_email`), `pdt.utils.auth` (`current_user`, `sign_out_url`), `pdt.utils.entra` (`graph_token`, `graph_pages`), and `pdt.utils.web` (`http_json`).
- A PowerShell job reads its `config:` section from `$env:PDT_CONFIG_JSON | ConvertFrom-Json`, writes files to keep into `$env:PDT_OUTPUT_DIR`, and keeps cross-run state in `$env:PDT_STATE_DIR`. A `run.ps1` file is the only entry script; otherwise use `run_scripts` (never with `run.ps1`) or let pdt run each unreferenced `.ps1` in name order. `pdt new <name> --from-scripts` writes pinned `requirements.psd1` and `run.py` files to customize modules or execution.
- An app folder holding a `Dockerfile` is built from that file instead of the generated one when it deploys to a cloud provider. The build context is the app folder under its own name next to `pdt.yml`; a `.dockerignore` in the app folder, with patterns relative to it, keeps files out of the image.
- A deploy to AWS, Azure, or Google Cloud builds the image with Docker on this computer when `docker info` answers, else in the cloud (ACR Tasks, Cloud Build, CodeBuild). `docker-build: local` or `docker-build: cloud` at the top level of the project's `pdt.yml` or of an app's own `pdt.yml` forces one place. A build with Docker forwards this computer's SSH agent, so a `RUN --mount=type=ssh` step in an app's `Dockerfile` can install a private git dependency. A build in the cloud has no agent, so it stops on such a step and names it.
"""

RUN_PY_TEXT = '''\
#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pdt-cli[apps]==PDT_VERSION"]
# ///
"""`pdt new --from-scripts` wrote this file. It runs the .ps1 scripts in this
folder the way pdt runs an app with no run.py: each entry script in order
through pwsh with the app's `config:` section as JSON in PDT_CONFIG_JSON,
stopping at the first that fails, then it stores the files the scripts leave
in PDT_OUTPUT_DIR. When a script reads PDT_STATE_DIR, that folder holds the
app's state/ files and goes back to state/ when every script succeeds. Edit
it to change how they run.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from pdt import config, powershell
from pdt.pwsh import ensure_pwsh
from pdt.run_powershell import pwsh_command, reads_state
from pdt.utils import storage
from pdt.utils.log import die, log


def main() -> int:
    app_dir = Path(__file__).resolve().parent
    app = config.merged_app(app_dir.name)
    config.load_env(app_dir)
    missing = config.missing_env(app)
    if missing != "":
        die(1, f"env vars missing: {missing}")
    pwsh = ensure_pwsh()
    files = powershell.extract(app_dir)["files"]
    entries = powershell.split_files(files, app["run_scripts"])[0]
    store = storage.store() if app["storage"] else None
    code = 0
    with tempfile.TemporaryDirectory(prefix="pdt-run-") as local:
        output, state = Path(local) / "output", Path(local) / "state"
        output.mkdir()
        state.mkdir()
        lease = store.pull("state/", state) if store is not None and reads_state(files) else None
        env = {**os.environ, "PDT_OUTPUT_DIR": str(output), "PDT_STATE_DIR": str(state),
               "PDT_CONFIG_JSON": json.dumps(app["config"], default=str)}
        try:
            for script in entries:
                log("info", f"starting {script}")
                result = subprocess.run(
                    [pwsh, "-NoProfile", "-NonInteractive", "-Command", pwsh_command(app_dir / script)],
                    cwd=app_dir, env=env, stdin=subprocess.DEVNULL).returncode
                log("info", f"{script} ended", exit_code=result)
                if result != 0:
                    log("error", f"{script} failed", exit_code=result)
                    if code == 0:
                        code = result
                if result != 0 and not app["continue_on_error"]:
                    break
            kept = [file for file in output.rglob("*") if file.is_file()]
            if store is not None and kept:
                folder = store.run_folder() + "output/"
                store.push(output, folder)
                log("info", f"uploaded {len(kept)} output file(s) to {store.url}{folder}")
            if lease is not None and code == 0:
                store.push(state, "state/", lease)
                lease = None
        finally:
            if lease is not None:
                store.abort(lease)
    return code


if __name__ == "__main__":
    sys.exit(main())
'''

CLAUDE_TEXT = """\
@AGENTS.md
"""


def _ask(question: str, default: str = "") -> str:
    try:
        answer = console.ask(question, default)
    except EOFError:
        raise ConfigError(
            "there is no one to answer the questions. "
            "Run `pdt init` in a terminal, or add --yes to take the defaults.")
    return answer or default


def _ask_choice(question: str, labels: list[str], default: int = 1) -> int:
    console.say()
    console.heading(question)
    if console.can_menu():
        try:
            return console.choose_one(labels, default - 1) + 1
        except EOFError:
            raise ConfigError(
                "there is no one to answer the questions. "
                "Run `pdt init` in a terminal, or add --yes to take the defaults.")
    console.say()
    for number, label in enumerate(labels, start=1):
        console.choice(number, label)
    console.say()
    while True:
        answer = _ask("Choose", str(default))
        if answer.isdigit() and 1 <= int(answer) <= len(labels):
            return int(answer)
        console.warn(f"Please type a number from 1 to {len(labels)}.")


def bad_place(folder: Path) -> str:
    if folder == Path.home().resolve():
        return "This is your home folder. Putting a project here mixes it with everything else."
    if folder.parent == folder:
        return "This is the top of the disk."
    text = str(folder)
    for system in (*SYSTEM_FOLDERS, tempfile.gettempdir()):
        if text == system or text.startswith(system + os.sep):
            return "This folder belongs to the operating system."
    return ""


def choose_target(requested: str | None, assume_yes: bool) -> Path:
    if requested is not None:
        folder = Path(requested).expanduser().resolve()
        if folder.exists() and not folder.is_dir():
            raise ConfigError(f"{folder} is a file, not a folder.")
        return folder

    here = Path.cwd().resolve()
    if assume_yes:
        return here

    warning = bad_place(here)
    console.say()
    console.field("This folder", str(here))
    if warning != "":
        console.warn(f"Careful: {console.escape(warning)}")

    labels = ["Make a new folder inside this one", f"Use this folder ({here.name})", "Cancel"]
    default = 1 if warning != "" else 2
    choice = _ask_choice("Where should the project live?", labels, default)
    if choice == 3:
        raise ConfigError("cancelled")
    if choice == 2:
        return here
    while True:
        name = _ask("Name for the new folder", "pdt-jobs")
        folder = (here / name).resolve()
        if not folder.exists():
            return folder
        console.warn(f"{console.value(folder)} already exists. Pick another name.")


def ask_provider(current: str = "") -> str:
    labels = [label for _key, label in PROVIDER_CHOICES]
    keys = [key for key, _label in PROVIDER_CHOICES]
    choice = _ask_choice("Where should your jobs run?", labels,
                         keys.index(current) + 1 if current != "" else 1)
    return keys[choice - 1]


def kept_settings(current: dict, provider: str) -> dict:
    if current.get("provider") == provider:
        return dict(current)
    timezone = current.get("timezone")
    if timezone not in (None, "local") and TIMEZONE_QUESTION in PROVIDER_QUESTIONS[provider]:
        return {"timezone": timezone}
    return {}


def ask_settings(provider: str, kept: dict) -> dict | None:
    console.say()
    settings = {"provider": provider, **kept}
    for key, question, default, check in PROVIDER_QUESTIONS[provider]:
        while True:
            answer = _ask(f"{question} (type cancel to change nothing)",
                          str(kept.get(key) or default()))
            if answer.strip().lower() == "cancel":
                return None
            problem = check(answer)
            if problem == "":
                break
            console.warn(console.escape(problem))
        settings[key] = answer
    return settings


def ask_platform(assume_yes: bool) -> dict:
    if assume_yes:
        return {}
    provider = ask_provider()
    if provider == "":
        return {}
    settings = ask_settings(provider, {})
    if settings is None:
        raise ConfigError("cancelled")
    return settings


def platform_lines(platform: dict) -> list[str]:
    return ["platform:", *(f"  {key}: {config.yaml_quoted(value)}" for key, value in platform.items()
                           if value is not None)]


def replace_platform(text: str, platform: dict) -> str:
    import yaml
    end_of_line = "\r" if "\r\n" in text else ""
    lines = text.split("\n")
    new = [line + end_of_line for line in platform_lines(platform)]
    root = yaml.compose(text)
    events = list(yaml.parse(text))
    if isinstance(root, yaml.MappingNode) and root.flow_style:
        raise ConfigError(f"the top level of {PROJECT_FILE} is in braces, so pdt cannot change "
                          f"it safely. Change platform: in {PROJECT_FILE} by hand.")
    if any(isinstance(event, yaml.DocumentEndEvent) and event.explicit for event in events):
        raise ConfigError(f"{PROJECT_FILE} has a ... document end line, so pdt cannot change it "
                          f"safely. Change platform: in {PROJECT_FILE} by hand.")
    keys = [key for key, _value in (root.value if root is not None else [])]
    found = [(key, value) for key, value in (root.value if root is not None else [])
             if key.value == "platform"]
    if found:
        key, value = found[0]
        following = [other.start_mark.line for other in keys if other.start_mark.line > key.start_mark.line]
        bound = min(following, default=len(lines))
        if isinstance(value, yaml.MappingNode) and not value.flow_style and value.value:
            last = value.value[-1][1].end_mark
        else:
            last = value.end_mark
        start, stop = key.start_mark.line, last.line + (last.column > 0)
        if any(getattr(event, "anchor", None) and start <= event.start_mark.line < bound
               for event in events):
            raise ConfigError(f"platform: in {PROJECT_FILE} holds a YAML anchor (&) or alias (*), "
                              f"so pdt cannot change it safely. Change platform: in {PROJECT_FILE} "
                              "by hand.")
        lines[start:stop] = new
    elif PLATFORM_TEMPLATE + end_of_line in lines:
        start = lines.index(PLATFORM_TEMPLATE + end_of_line)
        stop = start + 1
        while stop < len(lines) and lines[stop].startswith("#  "):
            stop += 1
        lines[start:stop] = new
    else:
        if lines[-1] != "":
            lines[-1] += end_of_line
            lines.append("")
        lines[-1:] = [end_of_line, *new, ""]
    return "\n".join(lines)


def merged_platform(root_cfg: dict, root_platform: dict, app_dir: Path) -> dict:
    return {**root_platform,
            **(config.root_app_entry(root_cfg, app_dir.name).get("platform") or {}),
            **(config.load_yaml(config.app_file(app_dir)).get("platform") or {})}


def pin_problem(path: Path, shown: str) -> str:
    import yaml
    text = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
    root = yaml.compose(text)
    if isinstance(root, yaml.MappingNode) and root.flow_style:
        return (f"the top level of {shown} is in braces, so pdt cannot add platform: to it. "
                f"Write each key of {shown} on its own line, or delete the {{}} when {shown} holds "
                "nothing else.")
    if (isinstance(root, yaml.MappingNode) and any(key.value == "platform" for key, _value in root.value)
            and not any(line.strip() == "platform:" for line in text.splitlines())):
        return (f"platform: in {shown} is not on a line of its own, so pdt cannot change it. "
                f"Write platform: on its own line in {shown}, and each key under it on its own "
                "indented line.")
    return ""


def ask_apps(numbered: list[str]) -> list[str]:
    if console.can_menu():
        console.heading("Which apps should move?")
        try:
            marks = console.choose_many(numbered, [False] * len(numbered))
        except EOFError:
            return []
        return [name for name, mark in zip(numbered, marks) if mark]
    while True:
        answer = _ask("Type the numbers of the apps to move, separated by spaces "
                      "(Enter cancels)")
        numbers = answer.replace(",", " ").split()
        if all(number.isdigit() and 1 <= int(number) <= len(numbered) for number in numbers):
            return [name for index, name in enumerate(numbered, start=1)
                    if str(index) in numbers]
        console.warn(f"Please type numbers from 1 to {console.value(len(numbered))}.")


def change_provider(target: Path) -> int:
    marker = target / PROJECT_FILE
    text = marker.read_bytes().decode("utf-8")
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    root_cfg = config.load_yaml(marker)
    current = root_cfg.get("platform") or {}
    old = str(current.get("provider") or "")
    console.say(f"{console.value(target)} is already a pdt project.")
    if old != "":
        console.field("Runs on", NAMES.get(old, old))
    deployed = [name for name in config.read_state().get("deployed") or []
                if name in config.app_folders()]
    apps = {name: config.merged_app(name) for name in deployed}
    numbered = [name for name in deployed
                if "provider" not in merged_platform(root_cfg, {}, target / name)]
    before = {name: deploy.resolved(apps[name]["platform"]) for name in deployed}
    recorded = {name: config.deployed_platform(name) or before[name] for name in deployed}
    where = {name: deploy.describe_place(config.place(recorded[name])) for name in deployed}
    if deployed:
        console.say()
        console.table(["", "app", "where"],
                      [[str(numbered.index(name) + 1), name, where[name]] if name in numbered
                       else ["", name, f"{where[name]}; edit {apps[name]['platform_from']} "
                                       "to move it"]
                       for name in deployed])
    provider = ask_provider(old if old in config.PROVIDERS else "")
    if provider == "":
        console.say("Nothing changed.")
        return 0
    platform = ask_settings(provider, kept_settings(current, provider))
    if platform is None:
        console.say("Cancelled. Nothing changed.")
        return 0
    changed = bom + replace_platform(text.removeprefix(bom), platform)
    there = deploy.describe_place(config.place(deploy.resolved(platform)))
    after = {name: merged_platform(root_cfg, platform, target / name) for name in deployed}
    pins = {}
    for name in deployed:
        extra = {"profile": (config.deployed_platform(name) or {}).get("profile")
                            or before[name].get("profile"),
                 "timezone": before[name].get("timezone")}
        settings = {**config.place(recorded[name]),
                    **{key: str(value) for key, value in extra.items() if value}}
        pins[name] = {key: value for key, value in settings.items()
                      if str(deploy.resolved(after[name]).get(key) or "") != value}
        own_file = config.app_file(target / name)
        problem = pin_problem(own_file, f"{name}/{own_file.name}")
        if pins[name].keys() - {"timezone"} and problem != "":
            raise ConfigError(problem)
    movable = [name for name in numbered if deploy.moved(recorded[name], after[name])]
    moving = []
    if movable:
        here = deploy.describe_place(config.place(deploy.resolved(current)))
        choice = _ask_choice(f"What should happen to the apps currently deployed to {console.escape(here)}?",
                             ["Move all", "Move some",
                              f"Keep them on {here} (only new apps go to {there})", "Cancel"], 4)
        if choice == 1:
            moving = movable
        elif choice == 2:
            moving = [name for name in ask_apps(numbered) if name in movable]
        if choice == 4 or choice == 2 and not moving:
            console.say("Cancelled. Nothing changed.")
            return 0
    if moving:
        console.say()
        console.say(f"pdt init runs {console.value('pdt destroy')} for "
                    f"{', '.join(console.value(name) for name in moving)}, "
                    f"then updates {console.value(PROJECT_FILE)} to deploy to {console.value(there)}.")
        console.say("Stored data will not be deleted.")
        try:
            answer = console.confirm("Remove them?", choices="[y = remove and continue, N = cancel]")
        except EOFError:
            answer = False
        if not answer:
            console.say("Cancelled. Nothing changed.")
            return 0
    removed, pinned = [], []
    for name in moving:
        console.say()
        if deploy.destroy(name, assume_yes=True) != 0:
            console.error(f"{console.value(name)} was not removed. "
                          f"It is still deployed to {console.value(where[name])}.")
            break
        removed.append(name)
    console.say()
    for name in deployed:
        if name in removed or not pins[name].keys() - {"timezone"}:
            continue
        own_file = config.app_file(target / name)
        for key, value in pins[name].items():
            config.save_platform_key(apps[name], key, value, path=own_file)
        pinned.append(name)
        console.say(f"{console.value(name)} stays on "
                    f"{console.value(where[name])}. "
                    f"Its {console.value('platform:')} settings are in "
                    f"{console.value(f'{name}/{own_file.name}')}.")
    with config.locked(marker):
        if marker.read_bytes().decode("utf-8") != text:
            raise ConfigError(f"{PROJECT_FILE} changed while pdt init was asking; "
                              "run pdt init again")
        config.write_text_atomically(marker, changed, newline="")
    console.done(f"Saved the {console.value('platform:')} settings to {console.value(PROJECT_FILE)}.")
    console.say()
    for name in removed:
        if config.place(recorded[name]).get("provider") == provider:
            continue
        own_file = config.app_file(target / name)
        for shown, section in ((f"{name}/{own_file.name}", config.load_yaml(own_file)),
                               (f"{PROJECT_FILE} apps entry {name}",
                                config.root_app_entry(root_cfg, name))):
            region = (section.get("platform") or {}).get("region")
            if region:
                console.say(f"{console.value(shown)} sets {console.value('region')} "
                            f"{console.value(region)}. Change or remove it before "
                            f"{console.value(f'pdt deploy {name}')}.")
    if removed:
        console.next_steps([(f"pdt deploy {name}", f"deploy it to {console.escape(there)}")
                            for name in removed])
    elif not moving and not pinned:
        console.next_steps([("pdt validate", "check every app on the new settings"),
                            ("pdt deploy --all", f"deploy every app to {NAMES[provider]}")])
    return 0 if removed == moving else 1


def project_yaml(platform: dict) -> str:
    from pdt import migrations
    lines = [
        "# This file marks the top of your pdt project.",
        "# Every app folder next to this file is a job pdt can run and deploy.",
        "",
        migrations.COMMENT,
        f"{migrations.KEY}: {migrations.NEWEST}",
        "",
    ]
    if platform:
        lines += [
            "# Defaults for every app. An app's own pdt.yml can override them.",
            "platform:",
        ]
        lines += [f"  {key}: {value}" for key, value in platform.items()]
    else:
        lines += [
            "# Defaults for every app. Fill this in before you deploy.",
            PLATFORM_TEMPLATE,
            "#  provider: azure        # azure, aws, google-cloud, or windows",
            "#  region: eastus2",
        ]
    lines += [
        "",
        "# Settings for one app. The app's own pdt.yml can hold these instead.",
        "apps: []",
        "",
    ]
    return "\n".join(lines)


def has_nothing_in_it(folder: Path) -> bool:
    if not folder.exists():
        return True
    return not any(child for child in folder.iterdir() if not child.name.startswith("."))


def init(directory: str | None, assume_yes: bool) -> int:
    console.art(ART)
    here = Path.cwd().resolve()
    if directory is None and config.is_project(here):
        target = here
    else:
        target = choose_target(directory, assume_yes)
    marker = target / PROJECT_FILE
    if marker.is_file() and not config.is_project(target):
        raise ConfigError(f"{target} is an app folder: its {APP_FILE} holds that app's settings. "
                          "Run pdt init in the project folder above it.")
    if marker.is_file():
        if assume_yes:
            console.say(f"{console.value(target)} is already a pdt project.")
            return 0
        previous = os.environ.get("PDT_PROJECT")
        os.environ["PDT_PROJECT"] = str(target)
        try:
            return change_provider(target)
        finally:
            if previous is None:
                del os.environ["PDT_PROJECT"]
            else:
                os.environ["PDT_PROJECT"] = previous
    starting_fresh = has_nothing_in_it(target)

    platform = ask_platform(assume_yes)
    target.mkdir(parents=True, exist_ok=True)
    marker.write_text(project_yaml(platform))
    from pdt import agents_file
    for name, body in ((".gitignore", GITIGNORE_TEXT), (".env", ENV_TEXT),
                       (agents_file.NAME, agents_file.block()), ("CLAUDE.md", CLAUDE_TEXT)):
        path = target / name
        if not path.exists():
            path.write_text(body, encoding="utf-8")
    private_file(target / ".env")
    if starting_fresh:
        copy_example(target, STARTER, EXAMPLES / STARTER)

    console.done(f"Your project is ready: {console.value(target)}")
    files = [(PROJECT_FILE, "settings shared by every app"), (".env", "secrets, never committed"),
             (".gitignore", ""),
             ("AGENTS.md", "how an AI agent should work in this project "
                           f"({console.value('CLAUDE.md')} points here)")]
    if starting_fresh:
        files.append((f"{STARTER}/", "a working app to run and edit"))
    console.columns(files)
    console.say()
    steps = []
    if target != here:
        steps.append((f"cd {target.name}", "go to the new project"))
    if starting_fresh:
        steps.append((f"pdt run {STARTER}", "run the starter app on this computer"))
        if platform:
            steps.append((f"pdt deploy {STARTER}", "run it on a schedule on "
                          f"{NAMES[platform['provider']]}"))
    steps.append(("pdt examples", "see what else you can start from"))
    console.next_steps(steps)
    console.say()
    console.say(f"{watch.SUPPORT} {console.value(watch.SUPPORT_URL)}")
    return 0


def welcome() -> int:
    console.art(ART)
    console.next_steps([("pdt init my-project", "create a project in a new folder"),
                        ("cd my-project", "go to the new project"),
                        (f"pdt run {STARTER}", "run the starter app on this computer"),
                        ("pdt --help", "see every command")], "Get started:")
    console.say()
    console.say(f"{watch.SUPPORT} {console.value(watch.SUPPORT_URL)}")
    return 0


def examples() -> list[Path]:
    return sorted(child for child in EXAMPLES.iterdir() if child.is_dir())


def copy_example(root: Path, name: str, example: Path) -> None:
    destination = root / name
    shutil.copytree(example, destination,
                    ignore=shutil.ignore_patterns("__pycache__", ".env"))
    run_py = destination / "run.py"
    if run_py.is_file():
        run_py.write_text(run_py.read_text().replace("PDT_VERSION", release()))


def summary_of(example: Path) -> str:
    """The comment block at the top of the example's config, as one line."""
    summary = []
    for line in (example / APP_FILE).read_text().splitlines():
        if not line.startswith("#"):
            break
        summary.append(line[1:].strip())
    return " ".join(summary).strip()


def print_examples() -> None:
    for example in examples():
        console.name(example.name)
        console.detail(console.escape(summary_of(example)))
        console.say()


def list_examples() -> int:
    console.heading("Example apps you can start from:")
    console.say()
    print_examples()
    console.say(f"Copy one with:  {console.value('pdt new <name> --from <example>')}")
    return 0


def new_app(name: str, source: str | None) -> int:
    problem = app_name_problem(name)
    if problem != "":
        raise ConfigError(problem)
    root = find_project()
    destination = root / name
    if destination.exists():
        raise ConfigError(f"{destination} already exists.")
    example = EXAMPLES / (source or STARTER)
    if example not in examples():
        raise ConfigError(
            f"there is no example named {source!r}. Run `pdt examples` to see them.")
    copy_example(root, name, example)
    console.done(f"Created {console.value(f'{name}/')} from the {console.value(example.name)} "
                 "example.")
    files = [(f"{name}/{job}", "the job itself") for job in powershell_scripts(destination) or ["run.py"]]
    files.append((f"{name}/{APP_FILE}", "how often it runs and what it needs"))
    needs_secrets = (destination / "env.template").is_file()
    if needs_secrets:
        files.append((f"{name}/env.template", f"the secrets to copy into {console.value('.env')}"))
    console.columns(files)
    console.say()
    if needs_secrets:
        console.styled(f"Open {console.value(f'{name}/env.template')} and copy the names you need "
                       f"into {console.value('.env')}.")
    console.next_steps([("pdt validate", f"check the config and the {console.value('.env')} values"),
                        (f"pdt run {name}", "run the app on this computer")])
    return 0


def from_scripts(name: str) -> int:
    problem = app_name_problem(name)
    if problem != "":
        raise ConfigError(problem)
    folder = find_project() / name
    if not folder.is_dir():
        raise ConfigError(f"there is no folder {name}/ in the project {folder.parent}.")
    for file in ("run.py", "requirements.psd1"):
        if (folder / file).exists():
            raise ConfigError(f"{name}/{file} already exists. Delete it first to write a new one.")
    if not powershell_scripts(folder):
        raise ConfigError(f"{name}/ holds no .ps1 file, so there is nothing to write files for.")
    app = merged_app(name)
    try:
        modules = powershell.scan(app, app["platform"].get("provider", "")).modules
        latest = powershell.latest_versions([m.name for m in modules if m.version is None])
    except (pwsh.PwshError, powershell.PowerShellError) as e:
        raise ConfigError(str(e))
    lines = [f"# pdt installs these modules before the scripts run. "
             f"`pdt new {name} --from-scripts` wrote this file.", "@{"]
    for m in modules:
        version = m.version or latest[m.name]
        lines.append(f"    {powershell.quoted(m.name)} = {powershell.quoted(version)}")
    (folder / "requirements.psd1").write_text("\n".join(lines + ["}", ""]))
    (folder / "run.py").write_text(RUN_PY_TEXT.replace("PDT_VERSION", release()))
    console.done(f"Wrote {console.value('requirements.psd1')} and {console.value('run.py')} for the "
                 f"scripts in {console.value(f'{name}/')}.")
    console.columns([(f"{name}/requirements.psd1", "the modules pdt installs before the scripts run"),
                     (f"{name}/run.py", "how the scripts run")])
    console.say()
    console.next_steps([("pdt validate", f"check the config and the {console.value('.env')} values"),
                        (f"pdt run {name}", "run the scripts on this computer")])
    return 0
