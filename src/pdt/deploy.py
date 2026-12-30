"""Provider-neutral deploy entry points.

Validates the app, then dispatches to one script per provider
(pdt/deploy_<provider>.py) with `uv run --script`, so each provider
installs its own SDK packages. Every provider script accepts
`deploy|destroy|login <app> [--yes]` (`deploy` also takes `--plan`), and also
`pause|unpause|start <app>`,
`storage <app> -- <ls|get|query|unlock|destroy> [args...]` and
`runs|logs <app> -- [args...]`. The `--` keeps flags such as `--json` for
`pdt.runs_cli`, which parses them.

PDT_PROJECT reaches the provider script through the environment, so the
child agrees with the parent about which project it is working on.
PDT_CLI_VERSION does the same for pdt's version: from a clone, the script
imports pdt from src/, where no package metadata says which version it is,
and the image a PowerShell app builds pins pdt-cli at that version.
PDT_JSON_OUTPUT tells a script given `--json` to print every line but the
JSON on stderr; see `pdt.console.json_output`.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import contextmanager, nullcontext
from pathlib import Path
from time import monotonic
from typing import Iterator

from pdt import (__version__, alerts_cli, config, console, email_legacy, lifecycle, local_runs,
                 powershell, pwsh, regions, runs_cli)
from pdt.config import ConfigError, can_prompt
from pdt.deploy_common import (
    CLOUD_NAME_ENV, FORCE_ENV, JOB_PAGE_ENV, MAX_COST_ENV, OVER_COST, REBUILD_ENV, REPORT_ENV,
    URL_ENV, CostEstimate, over_cost, report_plan)

PROVIDERS = {
    "google-cloud": "deploy_google_cloud.py",
    "aws": "deploy_aws.py",
    "azure": "deploy_azure.py",
    "windows": "deploy_windows.py",
}


def _load(app_name: str):
    app = config.merged_app(app_name)
    provider = app["platform"].get("provider")
    if provider not in PROVIDERS:
        raise ConfigError(
            f"platform.provider must be one of: {', '.join(PROVIDERS)}. "
            f"Set it under platform: in {config.PROJECT_FILE}, or in "
            f"{app_name}/{config.app_file(app['dir']).name}.")
    return app, provider


# A provider script whose packages take minutes to install on its first run,
# and the name of what they are.
SLOW_INSTALLS = {"deploy_azure.py": "the Azure CLI"}


def announce_install(script: Path) -> None:
    """Say so before uv installs a slow provider script's packages for the first time."""
    tool = SLOW_INSTALLS.get(script.name)
    if tool is None:
        return
    ready = subprocess.run(["uv", "sync", "--script", str(script), "--offline", "--check",
                            "--inexact"], capture_output=True).returncode == 0
    if not ready:
        console.status(f"Installing {tool}. This happens once and can take several minutes...")


def provider_command(provider: str, command: str, app_name: str, assume_yes: bool,
                     extra: list[str] | None = None) -> list[str]:
    script = Path(__file__).with_name(PROVIDERS[provider])
    announce_install(script)
    # When someone runs pdt with `uvx`, uv installs pdt inside its own cache
    # folder, so this script is in the cache too. uv refuses to run a script
    # from its cache, because it treats the script's folder as the project.
    # --project names the current folder instead. The script still installs
    # only the packages listed at its top.
    args = ["uv", "run", "--project", str(Path.cwd()), "--script", str(script),
            command, app_name]
    if assume_yes:
        args.append("--yes")
    return args + (extra or [])


def provider_env(extra: list[str] | None = None, rebuild: bool = False,
                 force: bool = False) -> dict[str, str]:
    from pdt import version
    env = dict(os.environ, PDT_PROJECT=str(config.find_project()),
               **{version.VERSION_ENV: __version__, version.RELEASE_ENV: version.release()})
    if "--json" in (extra or []):
        env["PDT_JSON_OUTPUT"] = "1"
    if rebuild:
        env[REBUILD_ENV] = "1"
    if force:
        env[FORCE_ENV] = "1"
    return env


# How long a provider script has to stop by itself after a Ctrl+C.
STOP_SECONDS = 2


def run_provider(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run for a provider script. After a Ctrl+C the script gets STOP_SECONDS to
    stop by itself. Then pdt sends uv SIGTERM, which uv passes on to the script; on Windows,
    taskkill ends uv and every process under it. After STOP_SECONDS more, pdt kills uv.
    pdt reads the script's output the whole time, so a full pipe cannot stop the script.
    subprocess.run would kill uv alone, and the script would go on without it."""
    with subprocess.Popen(args, **kwargs) as proc:
        try:
            stdout, _ = proc.communicate()
        except KeyboardInterrupt:
            try:
                proc.communicate(timeout=STOP_SECONDS)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                   capture_output=True, check=False)
                else:
                    proc.terminate()
                try:
                    proc.communicate(timeout=STOP_SECONDS)
                except (subprocess.TimeoutExpired, KeyboardInterrupt):
                    proc.kill()
                    proc.wait()
            raise
    return subprocess.CompletedProcess(args, proc.returncode, stdout)


def dispatch(provider: str, command: str, app_name: str, assume_yes: bool,
             extra: list[str] | None = None, rebuild: bool = False,
             platform: dict | None = None, force: bool = False) -> int:
    args = provider_command(provider, command, app_name, assume_yes, extra)
    env = provider_env(extra, rebuild, force)
    if platform is not None:
        env[config.DEPLOYED_PLATFORM_ENV] = json.dumps({"app": app_name, "platform": platform})
    return run_provider(args, env=env).returncode


def dispatch_output(provider: str, command: str, app_name: str,
                    extra: list[str], stderr=None) -> tuple[int, str]:
    """Like dispatch, but return what the provider script prints on stdout. `stderr` is a file
    for the script's other lines, or None for this process's stderr."""
    proc = run_provider(provider_command(provider, command, app_name, False, extra),
                        env=provider_env(extra), stdout=subprocess.PIPE, stderr=stderr, text=True)
    return proc.returncode, proc.stdout


def deploy(app_name: str, assume_yes: bool = False, run: bool | None = None,
           rebuild: bool = False, plan_only: bool = False, force: bool = False,
           max_cost: float | None = None, as_json: bool = False) -> int:
    """Deploy one app; then offer to start a run of it.

    `run` None asks a person at a terminal and starts nothing with `--yes` or
    with no terminal, True starts the run with no question (`--run`), and
    False never offers it (`pdt deploy --all`). The exit code is the deploy's,
    or the run's when pdt followed one.

    `plan_only` prints the plan and the cost estimate, asks no question, and saves no
    config file (`config.plan_only`). `force` deploys every resource again, also when the
    provider finds the app unchanged since its last deploy (`deploy_common.skip_unchanged`).

    `max_cost` stops the deploy with OVER_COST before it changes anything when the estimate is
    above it, or when there is none (`deploy_common.over_cost`). `as_json` prints one JSON
    object on stdout, for a plan or for a deploy with `assume_yes`."""
    with step_env(max_cost, as_json) as report:
        code = _deploy_or_plan(app_name, assume_yes, run, rebuild, plan_only, force)
        if as_json:
            show_json(app_name, code, plan_only, report)
    return code


@contextmanager
def step_env(max_cost: float | None, as_json: bool) -> Iterator[Path]:
    """The environment that carries `max_cost` and `as_json` to the provider script, for one
    deploy. Yields the file the script writes its plan to for `as_json`."""
    names = (MAX_COST_ENV, REPORT_ENV, *(["PDT_JSON_OUTPUT"] if as_json else []))
    before = {name: os.environ.pop(name) for name in names if name in os.environ}
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "plan.json"
        if max_cost is not None:
            os.environ[MAX_COST_ENV] = str(max_cost).removesuffix(".0")
        if as_json:
            os.environ[REPORT_ENV] = str(report)
            os.environ["PDT_JSON_OUTPUT"] = "1"
        try:
            yield report
        finally:
            for name in names:
                os.environ.pop(name, None)
            os.environ.update(before)


def show_json(app_name: str, code: int, plan_only: bool, report: Path) -> None:
    """The one JSON object of `pdt deploy APP --json`. A plan that failed prints none, as every
    command with no JSON to print; a plan over the cost limit is still a plan."""
    plan = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else {}
    if not plan_only:
        console.data(json.dumps({
            "app": app_name, "ok": code == 0,
            "url": config.deployed_url(app_name) if code == 0 else None,
            "unchanged": plan.get("unchanged", False), "cost": plan.get("cost")}))
        return
    if code not in (0, OVER_COST) or not plan:
        return
    platform = config.merged_app(app_name)["platform"]
    place = config.place(resolved({**platform, **plan["found"]}))
    console.data(json.dumps({
        "app": app_name, "provider": place.pop("provider"), "place": place,
        "actions": plan["actions"], "unchanged": plan["unchanged"], "cost": plan["cost"]}))


def _deploy_or_plan(app_name: str, assume_yes: bool, run: bool | None, rebuild: bool,
                    plan_only: bool, force: bool) -> int:
    if not plan_only:
        return _deploy(app_name, assume_yes, run, rebuild, False, force)
    with config.plan_only():
        return _deploy(app_name, True, False, False, True, force)


def _deploy(app_name: str, assume_yes: bool, run: bool | None, rebuild: bool,
            plan_only: bool, force: bool) -> int:
    try:
        app, provider = _load(app_name)
    except ConfigError as e:
        console.error(console.escape(str(e)))
        return 1
    problems = config.validate_app(app_name)
    sources = config.env_file_lines(app["dir"])
    config.load_env(app["dir"])
    missing = config.missing_env(app)
    if missing != "":
        problems.append(missing)
    problems.extend(email_legacy.app_problems(app))
    lines = [f"runs {console.value('run.py')}"]
    if not (app["dir"] / "run.py").is_file() and (app["dir"] / "Dockerfile").is_file():
        lines = [f"builds and runs {console.value('Dockerfile')}"]
    if config.powershell_scripts(app["dir"]):
        try:
            scan = powershell.scan(app, provider)
            problems.extend(powershell.report(scan)[0])
            lines = powershell.summary_lines(scan)
        except (pwsh.PwshError, powershell.PowerShellError) as e:
            problems.append(str(e))
    if problems:
        for problem in problems:
            console.error(f"{console.value(app_name)}: {console.escape(problem)}")
        return 1
    console.name(app_name)
    for line in [*lines, *config.found_env_lines(app), *sources]:
        console.detail(line)
    problem = ""
    if app["app_profile"] == "job":
        problem = choose_schedule(app, assume_yes)
    problem = problem or regions.choose_region(app, provider, assume_yes)
    if problem != "":
        console.error(f"{console.value(app_name)}: {console.escape(problem)}")
        return 1
    code = leave_old_place(app_name, assume_yes)
    if code != 0:
        return code
    if plan_only:
        code = dispatch(provider, "deploy", app_name, True, ["--plan"], force=force)
        if code == 0:
            console.say()
            console.done("Plan only; nothing was deployed. To deploy this plan, run:")
            console.command(f"pdt deploy {app_name} --yes")
        return code
    try:
        email_legacy.sign_in(app)
    except email_legacy.SettingsError as e:
        console.error(f"{console.value(app_name)}: {console.escape(str(e))}")
        return 1
    alerts_cli.offer(app_name, assume_yes)
    with tempfile.TemporaryDirectory() as folder:
        name_file = Path(folder) / "cloud-name"
        page_file = Path(folder) / "job-page"
        url_file = Path(folder) / "url"
        os.environ[CLOUD_NAME_ENV] = str(name_file)
        os.environ[JOB_PAGE_ENV] = str(page_file)
        os.environ[URL_ENV] = str(url_file)
        try:
            code = provider_step("deploy", provider, app_name, assume_yes, rebuild, force=force)
        finally:
            os.environ.pop(CLOUD_NAME_ENV)
            os.environ.pop(JOB_PAGE_ENV)
            os.environ.pop(URL_ENV)
        cloud_name = name_file.read_text(encoding="utf-8") if name_file.is_file() else ""
        job_page = page_file.read_text(encoding="utf-8") if page_file.is_file() else ""
        if code == 0 and url_file.is_file():
            config.record_url(app_name, url_file.read_text(encoding="utf-8"))
    if code != 0:
        return code
    if app["app_profile"] == "web":
        web_next_steps(app)
        return 0
    run_code = offer_run(app_name, provider, assume_yes, run)
    deployed_next_steps(app_name, provider, started=run_code is not None, cloud_name=cloud_name,
                        job_page=job_page)
    return run_code or 0


# The schedule a deploy suggests for an app that sets none.
DEFAULT_SCHEDULE = "daily"


def choose_schedule(app: dict, assume_yes: bool) -> str:
    """When the app has no schedule, ask for one and save it in the app's pdt.yml.

    Creates pdt.yml when the app folder has none. Returns a problem for the
    user, or "". --yes takes DEFAULT_SCHEDULE, the same way it takes every
    other default; a run with no one to ask and no --yes stops with the line
    to add.
    """
    if app["schedule"] is not None:
        return ""
    name = app["name"]
    where = f"{name}/{config.app_file(app['dir']).name}"
    words = config.describe_schedule(DEFAULT_SCHEDULE)
    schedule = DEFAULT_SCHEDULE
    if assume_yes:
        if config.unsaved() is None:
            console.say(f"{console.value(name)} has no schedule, so it runs "
                        f"{console.value(DEFAULT_SCHEDULE)} ({console.escape(words)}).")
    elif not can_prompt(None):
        return (f"no schedule is set. Add `schedule: {DEFAULT_SCHEDULE}` to {where}, or run "
                f"again with --yes to run it {DEFAULT_SCHEDULE} ({words}).")
    else:
        console.say()
        shorthand = ["hourly", "daily", "weekly", "monthly"]
        chosen = len(shorthand)
        if console.can_menu():
            console.say(f"{console.value(name)} has no schedule yet.")
            console.heading(f"How often should {console.escape(name)} run?")
            try:
                chosen = console.choose_one(
                    [f"{word}: {config.describe_schedule(word)}" for word in shorthand]
                    + ["A cron expression, such as 30 6 * * 1-5"],
                    shorthand.index(DEFAULT_SCHEDULE))
            except EOFError:
                return f"no schedule is set. Add `schedule: {DEFAULT_SCHEDULE}` to {where}."
        else:
            console.say(f"{console.value(name)} has no schedule yet. Answer hourly, daily, "
                        f"weekly, monthly, or a cron expression such as "
                        f"{console.value('30 6 * * 1-5')}.")
        if chosen < len(shorthand):
            schedule = shorthand[chosen]
            words = config.describe_schedule(schedule)
        while chosen == len(shorthand):
            try:
                schedule = console.ask(f"How often should {name} run?",
                                       DEFAULT_SCHEDULE) or DEFAULT_SCHEDULE
            except EOFError:
                return f"no schedule is set. Add `schedule: {DEFAULT_SCHEDULE}` to {where}."
            try:
                words = config.describe_schedule(schedule)
                break
            except ConfigError as e:
                console.error(console.escape(str(e)))
    saved = config.save_app_key(app, "schedule", schedule).relative_to(config.find_project())
    app["schedule"] = schedule
    if config.unsaved() is None:
        console.done(f"Saved schedule {console.value(schedule)} ({console.escape(words)}) to "
                     f"{console.value(saved)}.")
    else:
        console.note(f"Using schedule {console.value(schedule)}. A deploy saves it to "
                     f"{console.value(saved)}; this plan changes no file.")
    return ""


def describe_place(place: dict[str, str]) -> str:
    return ", ".join([place["provider"], *(f"{key.replace('_', ' ')} {value}"
                                           for key, value in place.items() if key != "provider")])


# The environment variables a provider script reads for a place key the config leaves empty.
PLACE_ENV = {
    "azure": {"subscription": ("PDT_AZURE_SUBSCRIPTION",),
              "resource_group": ("PDT_AZURE_RESOURCE_GROUP",),
              "environment": ("PDT_AZURE_CONTAINER_APPS_ENVIRONMENT",)},
    "google-cloud": {"project": ("PDT_GOOGLE_CLOUD_PROJECT",)},
}
# The place key a provider script takes when neither the config nor the environment names it.
PLACE_DEFAULTS = {"azure": {"resource_group": "pdt"}}


def resolved(platform: dict) -> dict:
    provider = platform.get("provider")
    names = {**PLACE_ENV.get(provider, {}), "region": regions.REGION_ENV.get(provider, ())}
    found = {key: next((os.environ[name] for name in env if os.environ.get(name)),
                       PLACE_DEFAULTS.get(provider, {}).get(key, ""))
             for key, env in names.items() if not platform.get(key)}
    return {**platform, **{key: value for key, value in found.items() if value}}


def moved(recorded: dict, platform: dict) -> bool:
    """A found key that only one side holds is not a move: a deploy with no terminal saves
    none, and a later command can save it into pdt.yml."""
    old, new = config.place(recorded), config.place(resolved(platform))
    return any(old.get(key) != new.get(key) for key in {*old, *new}
               if key not in config.FOUND_KEYS or (key in old and key in new))


def say_places(app: dict, recorded: dict) -> None:
    console.say(f"{console.value(app['name'])} is deployed to "
                f"{console.value(describe_place(config.place(recorded)))},")
    console.say(f"but {console.value(app['platform_from'])} now deploys it to "
                f"{console.value(describe_place(config.place(resolved(app['platform']))))}.")


def leave_old_place(app_name: str, assume_yes: bool) -> int:
    """Before a deploy to another provider, region, or account, ask whether to destroy the app
    where it runs now. 0 goes on with the deploy; any other code is the deploy's exit code.

    An app with no record (deployed by an older pdt) gets no question, and a plan
    (`config.plan_only`) shows the two places and asks nothing."""
    recorded = config.deployed_platform(app_name)
    app = config.merged_app(app_name)
    platform = app["platform"]
    if recorded is None or not moved(recorded, platform):
        return 0
    current = describe_place(config.place(recorded))
    target = describe_place(config.place(resolved(platform)))
    console.say()
    say_places(app, recorded)
    if config.unsaved() is not None:
        console.note(f"A deploy asks what to do with the app currently deployed to "
                     f"{console.value(current)}.")
        return 0
    if assume_yes or not can_prompt(None):
        console.error(f"{console.value(app_name)} was not deployed.")
        console.next_steps([(f"pdt deploy {app_name}", "")],
                           f"To choose what to do with the app currently deployed to {current}, "
                           f"deploy without --yes:")
        return 1
    if os.environ.get(MAX_COST_ENV):
        console.error(f"{console.value(app_name)} was not deployed: a move removes it from "
                      f"{console.value(current)} before pdt knows the cost of the new place, so "
                      f"{console.value('--max-monthly-cost')} cannot stop the move in time.")
        console.next_steps([(f"pdt deploy {app_name}", "")],
                           "To move it, deploy without --max-monthly-cost:")
        return 1
    console.say(f"What do you want to do with the app currently deployed to "
                f"{console.value(current)}?")
    labels = [f"Remove it from {current}, then deploy it to {target}", "Cancel"]
    if console.can_menu():
        try:
            answer = str(console.choose_one(labels, 1) + 1)
        except EOFError:
            answer = "2"
    else:
        console.choice(1, labels[0])
        console.choice(2, labels[1])
        while True:
            try:
                answer = console.ask("Which one?", "2") or "2"
            except EOFError:
                answer = "2"
            if answer in ("1", "2"):
                break
            console.say("Please answer 1 or 2.")
    if answer == "2":
        console.say("Cancelled.")
        return DECLINED
    return provider_step("destroy", recorded["provider"], app_name, False, platform=recorded)


# The started, completed, and failed events of each provider_step command.
STEP_EVENTS = {
    "deploy": (lifecycle.APP_DEPLOY_STARTED, lifecycle.APP_DEPLOY_COMPLETED,
               lifecycle.APP_DEPLOY_FAILED),
    "destroy": (lifecycle.APP_DESTROY_STARTED, lifecycle.APP_DESTROY_COMPLETED,
                lifecycle.APP_DESTROY_FAILED),
}


def provider_step(command: str, provider: str, app_name: str, assume_yes: bool,
                  rebuild: bool = False, platform: dict | None = None,
                  force: bool = False) -> int:
    """Run `deploy` or `destroy` through the provider script between its STEP_EVENTS, and
    record whether the app is now deployed: a deploy records its place before and after the
    script, deploys to a found key the record keeps, and restores the old record when the
    user declines or the cost limit stopped it; a destroy that succeeds forgets the app."""
    started, completed, failed = STEP_EVENTS[command]
    if command == "deploy":
        was_deployed = config.is_deployed(app_name)
        before = config.deployed_platform(app_name)
        written = record_place(app_name, before)
        if written != resolved(config.merged_app(app_name)["platform"]):
            platform = written
    params = lifecycle.app_params(app_name, provider)
    lifecycle.emit(started, **params)
    try:
        code = dispatch(provider, command, app_name, assume_yes, rebuild=rebuild,
                        platform=platform, force=force)
    except KeyboardInterrupt:
        if command == "deploy":
            record_place(app_name, written)
        lifecycle.emit(failed, **params, reason="interrupted")
        raise
    if command == "deploy" and code not in (DECLINED, OVER_COST):
        record_place(app_name, written)
    elif command == "deploy" and (before is not None or not was_deployed):
        config.mark_deployed(app_name, before)
    if code in (DECLINED, 130, -signal.SIGINT):
        lifecycle.emit(failed, **params, exit_code=code,
                       reason="declined" if code == DECLINED else "interrupted")
        return code
    if code == OVER_COST and command == "deploy":
        lifecycle.emit(failed, **params, exit_code=code, reason="over the monthly cost limit")
        return code
    if code != 0:
        lifecycle.emit(failed, **params, exit_code=code)
        return code
    if command == "destroy":
        config.mark_deployed(app_name, None)
    lifecycle.emit(completed, **params)
    return 0


def record_place(app_name: str, before: dict | None) -> dict:
    """Record the place the config and the environment select, keeping each found key of
    `before` that they leave empty, and return the record."""
    platform = resolved(config.merged_app(app_name)["platform"])
    record = {**platform, **{key: before[key] for key in config.FOUND_KEYS
                             if before and before.get(key) and not platform.get(key)}}
    config.mark_deployed(app_name, record)
    return record


def offer_run(app_name: str, provider: str, assume_yes: bool, run: bool | None) -> int | None:
    """Offer to start a run of the app just deployed and follow its log.

    Returns the run's result, or None when pdt started no run."""
    if run is False or (run is None and (assume_yes or not can_prompt(None))):
        return None
    console.say()
    if not run:
        try:
            if not console.confirm("Start a run now and show its log?"):
                return None
        except EOFError:
            return None
    console.status(f"Starting a run of {console.value(app_name)}...")
    return dispatch(provider, "start", app_name, False, ["--", "--follow"])


def start_run(app_name: str) -> int:
    """Start a run of a deployed app and follow its log; the run's exit code."""
    try:
        _app, provider = _load(app_name)
    except ConfigError as e:
        console.error(console.escape(str(e)))
        return 1
    return offer_run(app_name, provider, False, True) or 0


def read_health(provider: str, app_name: str,
                stderr=None) -> tuple[bool, list[runs_cli.Run]] | None:
    """Whether the app is deployed, and its runs, or None when they could not be read."""
    code, output = dispatch_output(provider, "runs", app_name, ["--", "--json", "--health"], stderr)
    return runs_cli.parse_health(output) if code == 0 else None


def deployed_at_provider(app_name: str, stderr=None) -> bool | None:
    """Whether the provider has the app at its configured place, from the provider's
    `deployed` command, or None when the provider could not tell."""
    try:
        _app, provider = _load(app_name)
    except ConfigError:
        return None
    code, output = dispatch_output(provider, "deployed", app_name, ["--", "--json"], stderr)
    return json.loads(output) if code == 0 and output.strip() in ("true", "false") else None


def find_deployed(names: list[str]) -> list[str]:
    """The apps of `names` that are deployed. `.pdt/state` exists only where `pdt deploy` ran,
    so an app with no record there is looked up at its configured place, HEALTH_PARALLEL apps
    at once, and a found app gets the record. A new clone or a CI job then works on the apps
    that another computer deployed, and an app with a record costs no cloud read."""
    missing = [name for name in names if not config.is_deployed(name)]
    if len(missing) > 1:
        # Apps that run beside others have no terminal; each one whose lookup failed runs
        # again alone, so its provider can ask for a login and print its error.
        with ThreadPoolExecutor(HEALTH_PARALLEL) as pool:
            found = dict(zip(missing, pool.map(
                lambda name: deployed_at_provider(name, subprocess.DEVNULL), missing)))
    else:
        found = {}
    for name in missing:
        if found.get(name) is None:
            found[name] = deployed_at_provider(name)
        if found[name]:
            record = record_place(name, None)
            console.done(f"Found {console.value(name)} deployed to "
                         f"{console.value(describe_place(config.place(record)))}; "
                         f"recorded it in {console.value(config.STATE_DIR + '/state')}.")
    return [name for name in names if config.is_deployed(name)]


def deployed_next_steps(app_name: str, provider: str, started: bool = False,
                        cloud_name: str = "", job_page: str = "") -> None:
    """The same commands after every provider's deploy; no `pdt run` when pdt just started one.
    `cloud_name` is the provider's line naming the job, when its name is not pdt-<app>.
    `job_page` is the job's page in the cloud console; the `windows` provider has none."""
    console.say()
    if cloud_name:
        console.note(cloud_name)
    if job_page:
        console.link("Deployed job", job_page)
    console.next_steps([
        *([] if started else [(f"pdt run {app_name} --deployed --follow", "start a run now and follow its log")]),
        (f"pdt logs {app_name}", "read the log of the newest run"),
        (f"pdt runs {app_name}", "list the recent runs"),
        (f"pdt runs {app_name} --open", runs_cli.open_runs_text(provider == "windows")),
        (f"pdt health {app_name}", "show whether the last run succeeded"),
    ])


def web_next_steps(app: dict) -> None:
    """The commands after a web app's deploy. A web app has no run to offer; the provider
    script printed its URL."""
    console.say()
    console.next_steps([
        (f"pdt logs {app['name']} --follow", "read the server's log as it is written"),
        (f"pdt logs {app['name']} --open", "open the server's log in the cloud console"),
        (f"pdt health {app['name']}", "show whether the app answers"),
    ])


def secrets(app_name: str, action: str, assume_yes: bool = False,
            name: str | None = None) -> int:
    try:
        app, provider = _load(app_name)
    except ConfigError as e:
        console.error(console.escape(str(e)))
        return 1
    sources = config.env_file_lines(app["dir"])
    config.load_env(app["dir"])
    if action in ("diff", "save"):
        missing = config.missing_env(app)
        if missing != "":
            console.error(f"{console.value(app_name)}: {console.escape(missing)}")
            return 1
        console.name(app_name)
        for line in sources:
            console.detail(line)
    return dispatch(provider, "secrets", app_name, assume_yes, [action, *([name] if name else [])])


def login(app_name: str) -> int:
    try:
        app, provider = _load(app_name)
    except ConfigError as e:
        console.error(console.escape(str(e)))
        return 1
    config.load_env(app["dir"])
    return dispatch(provider, "login", app_name, False)


def storage(app_name: str, rest: list[str]) -> int:
    try:
        app, provider = _load(app_name)
    except ConfigError as e:
        console.error(console.escape(str(e)))
        return 1
    config.load_env(app["dir"])
    return dispatch(provider, "storage", app_name, False, ["--", *rest])


def local_storage(app_name: str, rest: list[str]) -> int:
    script = Path(__file__).with_name("local_storage.py")
    return run_provider(["uv", "run", "--project", str(Path.cwd()), "--script", str(script),
                         app_name, *rest], env=provider_env(rest)).returncode


def _no_provider(app_name: str) -> bool:
    return not config.merged_app(app_name)["platform"].get("provider")


def _only_local(app_name: str, rest: list[str]) -> bool:
    return "--include-local" in rest and _no_provider(app_name)


def _not_deployed(app_name: str) -> runs_cli.RunHistory:
    return runs_cli.RunHistory(lambda: [], lambda run, since: [],
                               place=local_runs.history(app_name).place)


def runs(app_name: str, rest: list[str]) -> int:
    try:
        if _only_local(app_name, rest):
            return runs_cli.runs(_not_deployed(app_name), app_name, rest)
        app, provider = _load(app_name)
    except ConfigError as e:
        console.error(console.escape(str(e)))
        return 1
    config.load_env(app["dir"])
    return dispatch(provider, "runs", app_name, False, ["--", *rest])


def logs(app_name: str, rest: list[str]) -> int:
    try:
        if _only_local(app_name, rest):
            return runs_cli.logs(_not_deployed(app_name), app_name, rest)
        app, provider = _load(app_name)
    except ConfigError as e:
        console.error(console.escape(str(e)))
        return 1
    config.load_env(app["dir"])
    return dispatch(provider, "logs", app_name, False, ["--", *rest])


def pause(app_name: str, paused: bool) -> int:
    """Write `pause:` into the app's config, then apply it to the deployed schedule."""
    try:
        app, provider = _load(app_name)
    except ConfigError as e:
        console.error(console.escape(str(e)))
        return 1
    path = config.save_app_key(app, "pause", paused)
    setting = f"pause: {'true' if paused else 'false'}"
    console.done(f"{console.value(app_name)}: {console.value(setting)} saved in "
                 f"{console.value(path)}")
    deployed = bool(find_deployed([app_name]))
    if deployed:
        config.load_env(app["dir"])
        code = dispatch(provider, "pause" if paused else "unpause", app_name, False)
    else:
        state = "paused" if paused else "running"
        console.say(f"{console.value(app_name)} is not deployed; the next pdt deploy will create "
                    f"it {state}.")
        code = 0
    if code == 0:
        lifecycle.emit(lifecycle.JOB_PAUSED if paused else lifecycle.JOB_UNPAUSED,
                       **lifecycle.app_params(app_name, provider), deployed=deployed)
    return code


def start(app_name: str, follow: bool | None = None) -> int:
    """Start one run of the deployed job now. With `follow` None, follow its log when a person
    is at the terminal, as a deploy does after its `Start a run now` question."""
    try:
        app, provider = _load(app_name)
    except ConfigError as e:
        console.error(console.escape(str(e)))
        return 1
    if not find_deployed([app_name]):
        console.error(f"{console.value(app_name)} is not deployed; "
                      f"run {console.value(f'pdt deploy {app_name}')} first")
        return 1
    if app["app_profile"] == "web":
        # A web app has no run to start: the provider opens its deployed URL.
        return dispatch(provider, "start", app_name, False)
    config.load_env(app["dir"])
    if follow or (follow is None and can_prompt(None)):
        return dispatch(provider, "start", app_name, False, ["--", "--follow"])
    code = dispatch(provider, "start", app_name, False)
    if code == 0:
        console.say()
        console.next_steps([
            (f"pdt logs {app_name} --follow", "print the log lines as they arrive"),
            (f"pdt runs {app_name}", "list the recent runs"),
            (f"pdt runs {app_name} --open", runs_cli.open_runs_text(provider == "windows")),
            (f"pdt health {app_name}", "show whether the last run succeeded"),
        ])
    return code


# At most this many provider scripts read run histories at once in `pdt health`. With 16 apps,
# 8 took 7.1 s (median of 3), 16 took 6.1 s, and 4 took 11.9 s; each script holds about
# 110 MB, so 8 keeps the total under 1 GB.
HEALTH_PARALLEL = 8


def child_can_ask() -> bool:
    """Whether a provider script started for --json output could ask a question here: it asks
    on this process's stderr (see console.json_output), not on stdout as can_prompt checks."""
    return (os.environ.get("CI", "").strip() == "" and console.isatty(sys.stdin)
            and console.isatty(sys.stderr))


def health(app_names: list[str], as_json: bool) -> int:
    """Read the runs of every app, HEALTH_PARALLEL provider scripts at once, then print the table.

    A script that runs beside others writes its lines to a file, which prints afterwards in app
    order. It has no terminal, so it cannot ask for a login. When a person could answer, each app
    whose read failed runs again alone, as it did before, so its provider can ask."""
    providers, errors, services = {}, {}, set()
    not_deployed = set()
    for app_name in app_names:
        try:
            if _no_provider(app_name) and not config.is_deployed(app_name):
                not_deployed.add(app_name)
                continue
            app, providers[app_name] = _load(app_name)
            if app["app_profile"] == "web":
                services.add(app_name)
        except ConfigError as e:
            errors[app_name] = str(e)
    found, lines = {}, {}

    def read(app_name: str) -> None:
        # The provider script loads the app's .env itself, so one app's env
        # never leaks into the next app's run.
        with tempfile.TemporaryFile("w+") as stderr:
            found[app_name] = read_health(providers[app_name], app_name, stderr)
            stderr.seek(0)
            lines[app_name] = stderr.read()

    message = f"checking: {len(providers)} apps"
    with (nullcontext(console.Wait(message)) if as_json or not providers
          else console.waiting(message)) as wait:
        with ThreadPoolExecutor(HEALTH_PARALLEL) as pool:
            futures = [pool.submit(read, app_name) for app_name in providers]
            for done, future in enumerate(as_completed(futures), 1):
                future.result()
                wait.now(f"checking: {done} of {len(providers)} apps done")
    can_ask = child_can_ask()
    answers = {}
    for app_name in app_names:
        if app_name in errors:
            console.error(console.escape(errors[app_name]))
            answers[app_name] = None
        elif app_name in not_deployed:
            answers[app_name] = (False, [])
        elif found[app_name] is None and can_ask:
            answers[app_name] = read_health(providers[app_name], app_name)
        else:
            sys.stderr.write(lines[app_name])
            answers[app_name] = found[app_name]
        _deployed, runs = answers[app_name] or (None, [])
        if runs and runs[0].url:
            config.record_url(app_name, runs[0].url)
    return runs_cli.health(answers, as_json, services)


DEPLOY_PARALLEL = 4
DEPLOY_STATUS_SECONDS = 60


def starts(app_names: list[str]) -> dict[str, list[str]]:
    """The apps of `app_names` that each app may start (`permissions.start`): a deploy grants
    that right on the job, so the job deploys first."""
    found = {}
    for app_name in app_names:
        try:
            wanted = config.merged_app(app_name).get("permissions_start", [])
        except ConfigError:
            wanted = []
        found[app_name] = [other for other in wanted if other in app_names and other != app_name]
    return found


def start_order(app_names: list[str]) -> list[str]:
    """`app_names` with each job before the apps that may start it, else in the same order.
    Apps that name each other keep their order."""
    needs = starts(app_names)
    ordered: list[str] = []
    visiting: set[str] = set()

    def place(app_name: str) -> None:
        if app_name in ordered or app_name in visiting:
            return
        visiting.add(app_name)
        for other in needs[app_name]:
            place(other)
        visiting.discard(app_name)
        ordered.append(app_name)

    for app_name in app_names:
        place(app_name)
    return ordered


def first_alone(app_names: list[str]) -> str:
    """The app that `pdt deploy --all` deploys before the others start in parallel: the first
    that uses storage and may start no other app of the list, so that every resource the apps
    share, the storage too, exists before two deploys could create it at the same time."""
    needs = starts(app_names)
    for app_name in app_names:
        try:
            if config.merged_app(app_name)["storage"] and not needs[app_name]:
                return app_name
        except ConfigError:
            continue
    return app_names[0]


def deploy_process(app_name: str, args: list[str], env: dict[str, str]) -> tuple[int, str]:
    """Deploy one app with `pdt deploy APP` in its own process; its exit code and its lines."""
    with tempfile.TemporaryFile("w+") as output:
        code = subprocess.run([sys.executable, "-m", "pdt.cli", "deploy", app_name, *args],
                              env=env, stdin=subprocess.DEVNULL, stdout=output,
                              stderr=subprocess.STDOUT).returncode
        output.seek(0)
        return code, output.read()


def deploy_each(app_names: list[str], assume_yes: bool, rebuild: bool, force: bool,
                env: dict[str, str], max_cost: float | None = None) -> Iterator[tuple[str, int]]:
    """Deploy the apps in parallel, DEPLOY_PARALLEL at once, and yield each app's name and exit
    code when its deploy ends.

    Each deploy writes its lines to a file, which prints in one block when the deploy ends, so
    the lines of two apps never mix. When the caller stops early, no other deploy starts, and
    the deploys already started finish and print their lines."""
    args = ["--yes"] * assume_yes + ["--rebuild"] * rebuild + ["--force"] * force
    if max_cost is not None:
        args += ["--max-monthly-cost", str(max_cost)]
    env = dict(env, PDT_PROJECT=str(config.find_project()))
    if console.color_system():
        env["PDT_COLOR_SYSTEM"] = console.color_system()
    started: dict[str, float] = {}

    def show(app_name: str, future) -> int:
        code, lines = future.result()
        console.heading(f"Deploying {console.value(app_name)} "
                        f"({console.value(round(monotonic() - started[app_name]))}s)")
        for line in lines.splitlines():
            console.replay(line)
        return code

    console.status(f"Deploying {console.value(len(app_names))} apps, at most "
                   f"{console.value(DEPLOY_PARALLEL)} at once; the lines of each app print when "
                   "its deploy ends.")
    waiting = list(app_names)
    running = {}
    # An app that may start a job of the list waits for that job's deploy, which it grants on.
    needs = starts(app_names)

    def ready() -> str | None:
        busy = set(waiting) | set(running.values())
        found = next((app_name for app_name in waiting
                      if not busy.intersection(needs[app_name])), None)
        # Apps that name each other would wait for ever; the first goes.
        return found if found is not None or running else waiting[0]

    with ThreadPoolExecutor(DEPLOY_PARALLEL) as pool:
        try:
            while waiting or running:
                while waiting and len(running) < DEPLOY_PARALLEL:
                    app_name = ready()
                    if app_name is None:
                        break
                    waiting.remove(app_name)
                    started[app_name] = monotonic()
                    running[pool.submit(deploy_process, app_name, args, env)] = app_name
                done, _ = wait(running, DEPLOY_STATUS_SECONDS, FIRST_COMPLETED)
                if not done:
                    console.status("still deploying: " + ", ".join(
                        f"{console.value(app_name)} "
                        f"({console.value(round(monotonic() - started[app_name]))}s)"
                        for app_name in running.values()))
                for future in sorted(done, key=lambda future: app_names.index(running[future])):
                    app_name = running.pop(future)
                    yield app_name, show(app_name, future)
        finally:
            for future, app_name in running.items():
                show(app_name, future)


def destroy(app_name: str, assume_yes: bool = False) -> int:
    try:
        app, provider = _load(app_name)
    except ConfigError as e:
        console.error(console.escape(str(e)))
        return 1
    config.load_env(app["dir"])
    recorded = config.deployed_platform(app_name)
    if recorded is None:
        return provider_step("destroy", provider, app_name, assume_yes)
    if moved(recorded, app["platform"]):
        say_places(app, recorded)
        console.say(f"pdt destroys it where it is deployed: "
                    f"{console.value(describe_place(config.place(recorded)))}.")
    return provider_step("destroy", recorded["provider"], app_name, assume_yes, platform=recorded)


# The exit code of a provider script whose plan the user declined, so provider_step can
# give a declined deploy or destroy reason=declined.
DECLINED = 10


# The exit code of a provider script whose plan the user declined, so `pdt deploy --all`
# and `pdt destroy --all` can tell a cancelled app from a failed one.
DECLINED = 10


def confirm(actions: list[str], assume_yes: bool, cost: CostEstimate | None = None,
            before_price: bool = False) -> bool:
    """Show the plan, then ask. Every plan of a deploy goes through here or, with `--plan`,
    through show_plan, so `--max-monthly-cost` holds on every provider: it exits with OVER_COST
    also for a plan with no `cost`. `before_price` marks the steps that cost nothing and that
    pdt needs to read the prices (enabling a Google Cloud API)."""
    code = show_plan(actions, cost, before_price)
    if code != 0:
        raise SystemExit(code)
    return proceed(assume_yes)


def show_plan(actions: list[str], cost: CostEstimate | None = None,
              before_price: bool = False) -> int:
    """Show the plan. The exit code of a `--plan`: 0, or OVER_COST."""
    console.heading("Plan:")
    for action in actions:
        console.bullet(action if isinstance(action, console.Markup) else console.escape(action))
    if cost is not None:
        cost.show()
    report_plan(actions, cost)
    return 0 if before_price else over_cost(cost)


def proceed(assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not can_prompt(None):
        console.say()
        console.warn("there is no one to answer. Run this in a terminal, "
                     "or add --yes to proceed without asking.")
        return False
    try:
        return console.confirm()
    except EOFError:
        return False
