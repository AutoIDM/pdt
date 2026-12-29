"""pdt — set up, run, and deploy scheduled jobs.

Inside an app folder, leave <app> off any command that takes one and pdt uses that app.
Anywhere else, leave it off or mistype it and pdt lists the apps it found.

Every command except init, examples, upgrade, completion, register, unregister, service, aws, az, and gcloud needs a project.
pdt finds it by walking up from the working directory to the nearest pdt.yml that is not in an app folder (an app folder holds its own pdt.yml).
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from typing import Callable, Iterator

import rich_argparse

from pdt import completion, config, watch
from pdt.config import ConfigError

if not completion.COMPLETING:
    from pdt import (alerts_cli, console, deploy, email_legacy, gui_cli, help_cli, jobs_cli,
                     lifecycle, local_runs, migrations, powershell, pwsh, register_cli,
                     run_windows_task, runs_cli, scaffold, service, storage_cli, upgrade)
    from pdt.config import can_prompt
    from pdt.utils import alerts, jobs

# The commands that need no project. `pdt upgrade` runs the migrations itself, after it raises
# the app pins, and `pdt migrate` is the migrations.
NO_PROJECT_COMMANDS = {"init", "examples", "upgrade", "completion", "register", "unregister",
                       "service"}
OWN_MIGRATIONS = {"upgrade", "migrate"}
# Commands that work but stay out of `pdt --help`, tab completion, and docs/commands.md. `pdt
# migrate` is for pdt's own support: every command already migrates the project first.
HIDDEN_COMMANDS = {"migrate"}
CLOUD_CLIS = {
    "aws": "deploy_aws.py",
    "az": "deploy_azure.py",
    "gcloud": "deploy_google_cloud.py",
}


def cmd_init(args) -> int:
    return scaffold.init(args.directory, args.yes)


def cmd_examples(_args) -> int:
    return scaffold.list_examples()


def cmd_new(args) -> int:
    if args.from_scripts:
        return scaffold.from_scripts(args.app)
    return scaffold.new_app(args.app, args.source)


def say_no_apps(as_json: bool = False) -> None:
    """Say why there is no app to act on; with `as_json`, also print the empty list."""
    if config.app_folders():
        console.say("This project has no enabled apps. Every app has enabled: false.")
        console.say("Set enabled: true in an app's pdt.yml, or delete the line, to turn it on.")
        console.next_steps([("pdt list", "see every app and whether it is enabled")])
    else:
        console.say("This project has no apps yet.")
        console.next_steps([("pdt examples", "list the examples"),
                            ("pdt new my-report --from <example>", "copy one into this project")],
                           "Start from an example:")
    if as_json:
        console.data("[]")


APP_QUESTIONS = {
    "run": "Which app do you want to run?",
    "deploy": "Which app do you want to deploy?",
    "login": "Which app's platform do you want to sign in to?",
    "destroy": "Which app do you want to destroy?",
    "secrets": "Which app's secrets?",
    "storage": "Which app's files do you want to manage?",
    "runs": "Which app's runs do you want to see?",
    "logs": "Which app's log do you want to read?",
    "health": "Which app do you want to check?",
    "pause": "Which app do you want to pause?",
    "unpause": "Which app do you want to unpause?",
}

SINCE_HELP = ("show every run that started at or after this: 12h, 3d, 2w, 2026-09-20, "
              "or 2026-09-20T14:00 (default: the 10 newest runs)")
SPAN_HELP = "with --since, show only the runs that started within this long after it: 12h, 3d, 2w"
COUNT_HELP = "show at most this many runs (default: 10 without --since, else every run)"
INCLUDE_LOCAL_HELP = "add the runs of `pdt run` on this computer"
APP_HELP = ("the app's folder name; leave it off inside an app folder to use that app, "
            "or anywhere else to see the choices")


def choose_app(name: str | None, command: str, quiet: bool = False,
               deployed_too: bool = False) -> str | None:
    """Return the app `pdt <command>` should act on, or None after guiding the user.

    Every command that takes an app name goes through here. Inside an app folder
    a missing name means that app. Elsewhere, leaving the name off or mistyping
    it gives the same answer everywhere: the apps this project has, and the
    exact command to run next. `quiet` keeps --json output free of the line
    that names the app pdt picked. `deployed_too` also offers a disabled app that is
    deployed, as `destroy` does, so `pdt run APP --kill` can stop its job.
    """
    apps = (config.destroyable_apps() if command == "destroy" or deployed_too
            else config.find_apps())
    if not apps:
        say_no_apps()
        return None
    if name in apps:
        return name
    here = config.current_app() if name is None else None
    if here is not None:
        if not quiet:
            console.status(f"Using app {console.value(here)} (current folder).")
        return here
    if name is None:
        console.heading(f"{APP_QUESTIONS[command]} This project has:")
    else:
        hint = did_you_mean(name, apps, f"pdt {command} {{}}")
        console.error(f"no app named {console.value(repr(name))}.{console.escape(hint)} "
                      "This project has:")
    shown = apps[:5]
    for app in shown:
        console.name(app)
    if len(apps) > len(shown):
        console.bullet(f"... and {len(apps) - len(shown)} more")
    console.command("pdt list", "see every app")
    console.command(f"pdt {command} <app>")
    return None


def cmd_list(args) -> int:
    if args.names:
        for name in config.find_apps():
            console.say(console.value(name))
        return 0
    apps = config.app_folders()
    if not apps:
        say_no_apps(args.json)
        return 0
    records = []
    for name in apps:
        record = {"name": name, "profile": None, "schedule": None, "platform": None,
                  "enabled": config.is_enabled(name), "paused": None, "error": None,
                  "url": config.deployed_url(name)}
        try:
            app = config.merged_app(name)
            record["profile"] = app["app_profile"]
            record["schedule"] = app["schedule"]
            record["platform"] = app["platform"].get("provider")
            record["paused"] = app["pause"]
        except ConfigError as e:
            record["error"] = str(e)
        records.append(record)
    if args.json:
        console.data(json.dumps(records))
        return 0
    rows = [[record["name"], record["profile"] or "-", record["schedule"] or "-",
             f"config error: {record['error']}" if record["error"] else record["platform"] or "-",
             "true" if record["enabled"] else "false",
             "-" if record["paused"] is None else "true" if record["paused"] else "false"]
            for record in records]
    console.table(["name", "profile", "schedule", "platform", "enabled", "paused"], rows, ["bold"])
    return 0


def cmd_validate(args) -> int:
    if args.all and args.app is not None:
        console.error("pick an app or --all, not both")
        return 1
    if args.app is None and (args.all or config.current_app() is None):
        names = config.find_apps()
    else:
        chosen = choose_app(args.app, "validate", quiet=args.json)
        if chosen is None:
            return 1
        if args.app is None and not args.json:
            console.command("pdt validate --all", "check every app")
        names = [chosen]
    if not args.json:
        console.styled(config.project_line())
    problems = config.validate_by_app(names)
    original_env = os.environ.copy()
    try:
        for name in names:
            os.environ.clear()
            os.environ.update(original_env)
            try:
                app = config.merged_app(name)
            except ConfigError:
                continue
            sources = config.env_file_lines(app["dir"])
            config.load_env(app["dir"])
            if config.powershell_scripts(app["dir"]):
                problems.extend((name, problem)
                                for problem in powershell_problems(name, app, quiet=args.json))
            elif not args.json:
                console.name(name)
                console.detail(f"runs {console.value('run.py')}")
            if not args.json:
                try:
                    found = config.found_env_lines(app)
                except ConfigError:
                    found = []
                for line in [*found, *sources]:
                    console.detail(line)
            missing = config.missing_env(app)
            if missing != "":
                problems.append((name, f"{name}: {missing}"))
            for problem in email_legacy.app_problems(app, signed_in=True):
                problems.append((name, f"{name}: {problem}"))
            if app["app_profile"] == "web":
                from pdt import web_app
                for problem in web_app.oauth_problems(app):
                    problems.append((name, f"{name}: {problem}"))
    finally:
        os.environ.clear()
        os.environ.update(original_env)
    if args.json:
        console.data(json.dumps({"ok": not problems, "problems": [
            {"app": app_name, "message": message} for app_name, message in problems]}))
        return 1 if problems else 0
    if problems:
        for _app_name, problem in problems:
            console.error(console.escape(problem))
        console.failed(f"{len(problems)} problem(s) found.")
        return 1
    console.done("Configuration is valid.")
    return 0


def powershell_problems(name: str, app: dict, quiet: bool = False) -> list[str]:
    """Scan a PowerShell app, print what it runs and needs unless `quiet`, and return the
    certain findings."""
    console.status(f"Scanning the PowerShell scripts in {console.value(name)}...")
    if not quiet:
        console.name(name)
    try:
        scan = powershell.scan(app, app["platform"].get("provider", ""))
    except (pwsh.PwshError, powershell.PowerShellError) as e:
        return [f"{name}: {e}"]
    if not quiet:
        for line in powershell.summary_lines(scan):
            console.detail(line)
    problems, warnings = powershell.report(scan)
    for warning in warnings:
        console.warn(f"{console.value(name)}: {console.escape(warning)}")
    return [f"{name}: {problem}" for problem in problems]


def check_local_client(client_id: str, secret: str, redirect_uri: str) -> None:
    """Warn when Google would refuse the sign-in of `pdt run`: the client does not list its
    redirect URI, or the secret is not the client's."""
    from pdt import google_oauth
    found, unknown = google_oauth.problems(client_id, secret, [redirect_uri])
    for problem in found:
        console.warn(f"OAuth client: {console.escape(problem.text)}")
    if unknown:
        console.note(f"pdt could not check the OAuth client with Google: "
                     f"{console.escape(unknown)}")


def run_web(app: dict, sign_in: bool = True, popen: Callable = subprocess.Popen) -> int:
    """`pdt run` of a web app: serve it on 127.0.0.1 at web.port, behind Google sign-in when
    web.auth signs in with Google and the project has its own OAuth client."""
    from pdt import local_signin
    from pdt import run_container
    from pdt import web_app
    from pdt import web_watch
    name = app["name"]
    port = web_app.port(app)
    local_url = f"http://127.0.0.1:{port}/"
    container = not (app["dir"] / "run.py").is_file()
    client_id, client_secret = local_signin.client(app)
    google = web_app.auth_provider(app) == "google"
    gate = None
    if sign_in and google and client_id:
        app_port = local_signin.free_port()
        gate = local_signin.Gate(app, port, app_port, client_id, client_secret)
        try:
            proxy = local_signin.serve(gate)
        except OSError as e:
            console.error(f"{console.value(name)}: pdt cannot listen on "
                          f"{console.value(f'127.0.0.1:{port}')} for its sign-in: "
                          f"{console.escape(str(e))}")
            return 1
        console.detail(f"serves {console.value(local_url)} behind Google sign-in, as on "
                       f"Google Cloud; Ctrl+C stops it")
        threading.Thread(target=check_local_client,
                         args=(client_id, client_secret, local_signin.redirect_uri(port)),
                         daemon=True).start()
    else:
        app_port = port
        proxy = None
        console.detail(f"serves {console.value(local_url)} with no sign-in; Ctrl+C stops it")
        if google and sign_in:
            console.detail(f"to sign in here as on Google Cloud, set "
                           f"{console.value('platform.oauth_client_id')} and "
                           f"{console.value(web_app.ENV_OAUTH_CLIENT_SECRET)}, and give the "
                           f"client the redirect URI "
                           f"{console.value(local_signin.redirect_uri(port))}")
    app_url = f"http://127.0.0.1:{app_port}/" if gate else ""
    try:
        if container:
            return run_container.run(
                app, local_url, lambda: web_watch.watch(app, local_url, True, app_url),
                published=app_port, popen=popen)
        web_watch.watch(app, local_url, False, app_url)
        extra = {web_app.ENV_PORT: str(app_port), web_app.ENV_URL: local_url,
                 web_app.ENV_STORAGE_READ_DIR: str(run_container.read_root())}
        if gate:
            extra[web_app.ENV_HOST] = "127.0.0.1"
        if app["storage_read"]:
            read_urls = {other: (run_container.read_root() / other).as_uri() + "/"
                         for other in app["storage_read"]}
            extra["PDT_STORAGE_READ_URLS"] = json.dumps(read_urls, sort_keys=True)
        if app.get("permissions_start", []):
            extra[jobs.START_TARGETS_ENV] = json.dumps(jobs_cli.local_targets(app),
                                                       sort_keys=True)
        env = dict(os.environ, **extra)
        # The OAuth client's secret is pdt's, never the app's, here as on the platform.
        env.pop(web_app.ENV_OAUTH_CLIENT_SECRET, None)
        return run_container.serve(name, run_container.start(["uv", "run", "--script", "run.py"],
                                                             popen, cwd=app["dir"], env=env))
    finally:
        if proxy is not None:
            proxy.shutdown()
            proxy.server_close()


def cmd_run(args) -> int:
    if args.deployed and os.environ.get(jobs.START_TARGETS_ENV):
        return jobs_cli.start_from_app(args.app)
    name = choose_app(args.app, "run", deployed_too=args.kill)
    if name is None:
        return 1
    if args.kill:
        return deploy.kill(name)
    if args.deployed:
        return deploy.start(name, args.follow)
    app = config.merged_app(name)
    sources = config.env_file_lines(app["dir"])
    config.load_env(app["dir"])
    missing = config.missing_env(app)
    if missing != "":
        console.error(f"{console.value(name)}: {console.escape(missing)}")
        return 1
    problems = email_legacy.app_problems(app)
    for problem in problems:
        console.error(f"{console.value(name)}: {console.escape(problem)}")
    if problems:
        return 1
    try:
        email_legacy.sign_in(app)
    except email_legacy.SettingsError as e:
        console.error(f"{console.value(name)}: {console.escape(str(e))}")
        return 1
    console.name(name)
    for line in [*run_lines(app), *sources]:
        console.detail(line)
    if config.powershell_scripts(app["dir"]):
        try:
            os.environ.update(powershell.install_for_run(app))
        except (pwsh.PwshError, powershell.PowerShellError) as e:
            console.error(f"{console.value(name)}: {console.escape(str(e))}")
            return 1
    provider = app["platform"].get("provider", "")
    if app["app_profile"] == "web":
        return local_runs.recorded(name, lambda popen: run_web(
            app, sign_in=not getattr(args, "no_sign_in", False), popen=popen))
    run_env = dict(os.environ)
    if app["storage_read"]:
        project_root = config.find_project()
        read_urls = {other: (project_root / ".pdt" / "storage" / other).as_uri() + "/"
                     for other in app["storage_read"]}
        run_env["PDT_STORAGE_READ_URLS"] = json.dumps(read_urls, sort_keys=True)
    if app.get("permissions_start", []):
        run_env[jobs.START_TARGETS_ENV] = json.dumps(jobs_cli.local_targets(app), sort_keys=True)
    if (app["dir"] / "run.py").is_file():
        command = run_windows_task.script_command("uv", app["dir"])
    else:
        wrapper = Path(__file__).with_name("run_powershell.py")
        run_env["PDT_PROJECT"] = str(config.find_project())
        command = ["uv", "run", "--project", str(Path.cwd()), "--script", str(wrapper),
                   str(app["dir"])]
    with config.run_lock(name):
        code = local_runs.recorded(name, lambda popen: lifecycle.run_job(
            name, provider, command, app["dir"], run_env, popen=popen))
    if (code == 0 and name == scaffold.STARTER
            and not config.is_deployed(name)):
        console.say()
        console.say("Try deploying this job:")
        console.command(f"pdt deploy {scaffold.STARTER}")
    return code


def run_lines(app: dict) -> list[str]:
    """What `pdt run` starts: run.py, or the PowerShell entry scripts and why."""
    if (app["dir"] / "run.py").is_file():
        return [f"runs {console.value('run.py')}"]
    if (app["dir"] / "Dockerfile").is_file() and not config.powershell_scripts(app["dir"]):
        return [f"builds and runs {console.value('Dockerfile')} with Docker"]
    files = powershell.extract(app["dir"])["files"]
    entries, helpers = powershell.split_files(files, app["run_scripts"])
    return powershell.script_lines(entries, helpers,
                                   powershell.entry_rule(files, app["run_scripts"]))


def cmd_deploy(args) -> int:
    if args.skip_failures and not args.all:
        console.error("--skip-failures only works with --all")
        return 1
    if args.plan and (args.all or args.yes or args.run or args.rebuild):
        console.error("--plan shows one app's plan and deploys nothing; "
                      "leave out --all, --yes, --run, and --rebuild")
        return 1
    if args.all:
        if args.app is not None:
            console.error("pick an app or --all, not both")
            return 1
        return deploy_all(args.yes, args.skip_failures, args.run, args.rebuild, args.force)
    name = choose_app(args.app, "deploy")
    if name is None:
        return 1
    return deploy.deploy(name, assume_yes=args.yes, run=args.run or None, rebuild=args.rebuild,
                         plan_only=args.plan, force=args.force)


ALL_WORDS = {"deploy": ("Deploying", "deployed"), "destroy": ("Destroying", "destroyed")}


def deploy_all(assume_yes: bool, skip_failures: bool, run: bool = False,
               rebuild: bool = False, force: bool = False) -> int:
    names = config.find_apps()
    if not names:
        say_no_apps()
        return 1
    # A job deploys before an app that may start it, since that deploy grants the right on it.
    names = deploy.start_order(names)
    parallel = None
    if len(names) > 1 and (assume_yes or not can_prompt(None)):
        first = deploy.first_alone(names)
        names = [first, *[name for name in names if name != first]]
        parallel = lambda rest, env: deploy.deploy_each(rest, assume_yes, rebuild, force, env)
    return each_app("deploy", names,
                    lambda name: deploy.deploy(name, assume_yes=assume_yes, run=False,
                                               rebuild=rebuild, force=force),
                    assume_yes, skip_failures, run, parallel)


def destroy_all(assume_yes: bool, skip_failures: bool) -> int:
    names = config.destroyable_apps()
    if not names:
        say_no_apps()
        return 1
    deployed = deploy.find_deployed(names)
    if len(deployed) < len(names):
        console.say("Not deployed, so nothing to destroy: " + ", ".join(
            console.value(name) for name in names if name not in deployed))
    if not deployed:
        console.say("No app is deployed, so there is nothing to destroy.")
        return 0
    if not assume_yes:
        console.heading("pdt destroy --all will destroy these apps, one at a time:")
        for name in deployed:
            console.name(name)
    return each_app("destroy", deployed,
                    lambda name: deploy.destroy(name, assume_yes=assume_yes),
                    assume_yes, skip_failures)


def each_app(command: str, names: list[str], act: Callable[[str], int],
             assume_yes: bool, skip_failures: bool, run: bool = False,
             parallel: Callable[[list[str], dict], Iterator[tuple[str, int]]] | None = None
             ) -> int:
    """Act on each app in turn. With `parallel`, act on the first app alone, then hand the
    other apps and the original environment to `parallel`, which yields each app's name and
    exit code when it ends."""
    gerund, past = ALL_WORDS[command]
    ask = not skip_failures and can_prompt(None)
    failed: list[str] = []
    deployed: list[str] = []
    failed_runs: list[str] = []
    original_env = os.environ.copy()

    def one_by_one(batch: list[str]) -> Iterator[tuple[str, int]]:
        for index, name in enumerate(batch, 1):
            os.environ.clear()
            os.environ.update(original_env)
            console.heading(f"{gerund} {console.value(name)} ({index} of {len(names)})")
            yield name, act(name)

    def first_alone_then_parallel() -> Iterator[tuple[str, int]]:
        yield from one_by_one(names[:1])
        yield from parallel(names[1:], original_env)

    results = one_by_one(names) if parallel is None else first_alone_then_parallel()
    try:
        for index, (name, code) in enumerate(results, 1):
            if code == 0:
                deployed.append(name)
                continue
            failed.append(name)
            if code == deploy.DECLINED:
                continue
            console.error(f"{console.value(name)} did not {command}.")
            if index < len(names) and not skip_failures and not (
                    ask and console.confirm(
                        f"Skip the failing app {name} and {command} the rest?")):
                results.close()
                console.say(f"Fix the problem above and run pdt {command} --all again, "
                            "or add --skip-failures to go on past it.")
                return code
            if command == "deploy" and ask and not assume_yes and console.confirm(
                    f"Disable the failing app {name}?"):
                path = config.set_app_enabled(name, False)
                console.done(f"Disabled {console.value(name)} in "
                             f"{console.value(path.relative_to(config.find_project()))}. "
                             "Set enabled: true there to bring it back.")
        deployed = [name for name in names if name in deployed]
        for index, name in enumerate(deployed if run else [], 1):
            os.environ.clear()
            os.environ.update(original_env)
            console.heading(f"Running {console.value(name)} ({index} of {len(deployed)})")
            if deploy.start_run(name) != 0:
                failed_runs.append(name)
    finally:
        os.environ.clear()
        os.environ.update(original_env)
    if failed:
        console.warn(f"Not {past}: "
                     f"{', '.join(console.value(name) for name in names if name in failed)}")
    if failed_runs:
        console.warn(f"Runs that failed: {', '.join(console.value(name) for name in failed_runs)}")
    return 1 if failed or failed_runs else 0


def cmd_login(args) -> int:
    name = choose_app(args.app, "login")
    if name is None:
        return 1
    return deploy.login(name)


def cmd_destroy(args) -> int:
    if args.skip_failures and not args.all:
        console.error("--skip-failures only works with --all")
        return 1
    if args.all:
        if args.app is not None:
            console.error("pick an app or --all, not both")
            return 1
        return destroy_all(args.yes, args.skip_failures)
    name = choose_app(args.app, "destroy")
    if name is None:
        return 1
    return deploy.destroy(name, assume_yes=args.yes)


def use_app_folder(args) -> None:
    """Inside an app folder, read `pdt logs 3` as `pdt logs <that app> 3`.

    argparse fills the app slot first, so a value meant for the next slot lands
    in it. Move that value along when it names no app but fits the next slot.
    """
    value = args.app
    if value is None or value in config.find_apps() or config.current_app() is None:
        return
    if args.command == "secrets" and value in config.SECRET_ACTIONS and args.name is None:
        args.action, args.name = value, args.action
    elif args.command == "logs" and value.isdigit() and args.number is None:
        args.number = int(value)
    elif args.command == "storage" and value in config.STORAGE_COMMANDS:
        args.rest = [value, *args.rest]
    else:
        return
    args.app = None


def cmd_pause(args) -> int:
    name = choose_app(args.app, "pause")
    if name is None:
        return 1
    return deploy.pause(name, True)


def cmd_unpause(args) -> int:
    name = choose_app(args.app, "unpause")
    if name is None:
        return 1
    return deploy.pause(name, False)


def cmd_secrets(args) -> int:
    if args.app in config.SECRET_ACTIONS and args.action in config.find_apps():
        args.app, args.action = args.action, args.app
    use_app_folder(args)
    action = args.action or "diff"
    if action not in config.SECRET_ACTIONS:
        hint = did_you_mean(action, config.SECRET_ACTIONS,
                            f"pdt secrets {args.app or '<app>'} {{}}")
        choices = ", ".join(console.value(choice) for choice in config.SECRET_ACTIONS)
        console.error(f"no secrets action named {console.value(repr(action))}; "
                      f"choose {choices}.{console.escape(hint)}")
        return 1
    name = choose_app(args.app, "secrets")
    if name is None:
        return 1
    return deploy.secrets(name, action, assume_yes=args.yes, name=args.name)


def cmd_storage(args) -> int:
    as_json = "--json" in args.rest
    if as_json:
        console.to_stderr()
    if os.environ.get("PDT_STORAGE_READ_URLS") or os.environ.get("PDT_STORAGE_URL"):
        return storage_cli.read_app(args.app, args.rest)
    if as_json and not config.find_apps():
        say_no_apps(as_json=True)
        return 0
    use_app_folder(args)
    name = choose_app(args.app, "storage", quiet=as_json)
    if name is None:
        return 1
    if "--local" in args.rest:
        return deploy.local_storage(name, [arg for arg in args.rest if arg != "--local"])
    return deploy.storage(name, args.rest)


def cmd_runs(args) -> int:
    if args.json and not config.find_apps():
        say_no_apps(as_json=True)
        return 0
    name = choose_app(args.app, "runs", quiet=args.json)
    if name is None:
        return 1
    return deploy.runs(name, [*runs_cli.window_options(args), *(["--json"] if args.json else []),
                              *(["--open"] if args.open else []),
                              *(["--include-local"] if args.include_local else [])])


def cmd_logs(args) -> int:
    if args.json and not config.find_apps():
        say_no_apps(as_json=True)
        return 0
    use_app_folder(args)
    name = choose_app(args.app, "logs", quiet=args.json)
    if name is None:
        return 1
    flags = [flag for flag, on in (("--failed", args.failed), ("--errors", args.errors),
                                   ("--head", args.head), ("--full", args.full),
                                   ("--follow", args.follow is True),
                                   ("--no-follow", args.follow is False), ("--list", args.list),
                                   ("--open", args.open), ("--json", args.json),
                                   ("--include-local", args.include_local)) if on]
    lines = [] if args.lines is None else ["--lines", str(args.lines)]
    number = [] if args.number is None and args.open else [str(1 if args.number is None else args.number)]
    run_id = [part for wanted in args.id or [] for part in ("--id", wanted)]
    return deploy.logs(name, [*number, *run_id, *runs_cli.window_options(args), *lines, *flags])


def cmd_health(args) -> int:
    if args.all and args.app is not None:
        console.error("pick an app or --all, not both")
        return 1
    if args.app is None and (args.all or config.current_app() is None):
        names = config.find_apps()
        if not names:
            say_no_apps(args.json)
            return 0
    else:
        name = choose_app(args.app, "health", quiet=args.json)
        if name is None:
            return 1
        if args.app is None and not args.json:
            console.command("pdt health --all", "check every app")
        names = [name]
    return deploy.health(names, args.json)


def cmd_alerts(args) -> int:
    config.find_project()
    return alerts_cli.setup() if args.action == "setup" else alerts_cli.test()


def cmd_register(args) -> int:
    return register_cli.register(args.code, args.api_url, args.yes)


def cmd_unregister(args) -> int:
    return register_cli.unregister(args.customer, args.yes, args.force)


def cmd_service(args) -> int:
    actions = {
        "install": lambda: service.install(args.projects, args.proxy, args.yes),
        "status": lambda: service.status(args.json),
        "start": service.start,
        "remove": lambda: service.remove(args.yes),
    }
    return actions[args.action]()


def cmd_alert(args) -> int:
    fields = {}
    for field in args.field or []:
        key, equals, value = field.partition("=")
        if not equals or not key:
            console.error(f"--field {console.escape(field)}: use NAME=VALUE, for example "
                          "--field total=1250")
            return 1
        fields[key] = value
    options: dict[str, dict] = {}
    for option in args.option or []:
        key, equals, value = option.partition("=")
        kind, _, name = key.partition(".")
        if not (equals and kind and name):
            console.error(f"--option {console.escape(option)}: use TYPE.NAME=VALUE, for example "
                          "--option email.subject=Urgent")
            return 1
        section = options.setdefault(kind, {})
        if name in section:
            earlier = section[name]
            section[name] = [*(earlier if isinstance(earlier, list) else [earlier]), value]
        else:
            section[name] = value
    try:
        alerts.send(args.name, args.text, link=args.link, options=options, **fields)
    except ValueError as e:
        console.error(console.escape(str(e)))
        return 1
    return 0


def cmd_gui(args) -> int:
    return gui_cli.main(args.port, args.background, args.no_browser, args.stop)


def cmd_upgrade(_args) -> int:
    return upgrade.main()


def cmd_help(_args) -> int:
    return help_cli.main()


def cmd_completion(args) -> int:
    return completion.install(args.shell, print_only=args.script)


def did_you_mean(word: str, choices, hint: str) -> str:
    """" Did you mean `<hint>`?" with the choice closest to a mistyped `word` put in
    `hint`'s `{}`, or "" when no choice is close. Every typo hint in pdt comes from here."""
    match = difflib.get_close_matches(word, list(choices), n=1)
    if not match:
        return ""
    return f" Did you mean `{hint.format(match[0])}`?"


class Parser(argparse.ArgumentParser):
    """An ArgumentParser whose errors name the closest command or option:
    `pdt lgos` says "Did you mean `pdt logs`?"."""

    commands: dict[str, argparse.ArgumentParser] = {}

    def parse_args(self, args=None, namespace=None):
        args, extras = self.parse_known_args(args, namespace)
        if extras:
            command = self.commands.get(getattr(args, "command", None), self)
            hint = did_you_mean(extras[0], command._option_string_actions, "{}")
            self.error(f"unrecognized arguments: {' '.join(extras)}.{hint}")
        return args

    @property
    def version(self) -> str:
        # argparse reads this only for --version, so tab completion never looks it up.
        from pdt import __version__
        return __version__

    def error(self, message):
        if completion.COMPLETING:
            # argcomplete hides this output, and the usage line would load rich to format it.
            self.exit(2)
        typo = re.search(r"invalid choice: '([^']*)'", message)
        if typo is not None:
            choices = [choice for action in self._actions for choice in action.choices or []]
            message += "." + did_you_mean(typo.group(1), choices, f"{self.prog} {{}}")
        if not console.isatty(sys.stderr):
            super().error(message)
        self.print_usage(sys.stderr)
        message = re.sub(r"`[^`]*`", lambda quoted: quoted[0].replace(" ", "\0"), message)
        self.exit(2, textwrap.fill(f"{self.prog}: error: {message}", console.width(),
                                   break_long_words=False, break_on_hyphens=False)
                  .replace("\0", " ") + "\n")


# Capitalize only the first letter of a section title, so "Cloud CLIs" keeps its case.
rich_argparse.RawDescriptionRichHelpFormatter.group_name_formatter = (
    lambda title: title[:1].upper() + title[1:])


class HelpFormatter(rich_argparse.RawDescriptionRichHelpFormatter):
    def _rich_fill_text(self, text, width, indent):
        if not self.console.is_terminal:
            return super()._rich_fill_text(text, width, indent)
        lines = [indent + part for line in text.split() for part in line.wrap(self.console, width)]
        return type(text)("\n").join(lines) + "\n\n"


COMMAND_GROUPS = {
    "Get started": ["init", "examples", "new", "upgrade", "completion", "help"],
    "Run and validate": ["list", "validate", "run"],
    "Deploy": ["deploy", "destroy", "login", "pause", "unpause"],
    "Check a deployed app": ["health", "runs", "logs", "alerts", "alert", "gui"],
    "Manage app data": ["secrets", "storage"],
    "Manage your apps from the pdt portal": ["register", "unregister", "service"],
    "Cloud CLIs": ["aws", "az", "gcloud"],
}


def build_parser() -> argparse.ArgumentParser:
    summary, _, note = __doc__.strip().partition("\n\n")
    parser = Parser(
        prog="pdt", description=summary,
        epilog=f"{note}\n\n{watch.SUPPORT} {watch.SUPPORT_URL}",
        usage="pdt [-h] [--version] <command> ...",
        formatter_class=HelpFormatter)
    parser.add_argument("--version", action="version")
    parser.add_argument("--welcome", action="store_true", help=argparse.SUPPRESS)
    # The commands are listed under COMMAND_GROUPS instead of the one argparse section.
    sub = parser.add_subparsers(dest="command", metavar="<command>", help=argparse.SUPPRESS,
                                prog="pdt")

    def add_parser(name: str, **kwargs):
        return sub.add_parser(
            name, formatter_class=HelpFormatter, **kwargs)

    p = add_parser("init", help="create a project here, or in DIR")
    directory = p.add_argument("directory", nargs="?",
                               help="where to create the project (default: here)")
    directory.completer = completion.directories
    p.add_argument("-y", "--yes", action="store_true", help="accept the defaults, ask nothing")
    p.set_defaults(func=cmd_init)
    add_parser("examples", help="list the bundled example apps").set_defaults(
        func=cmd_examples)
    p = add_parser("new", help="add an app to the project")
    p.add_argument("app", help="the app's folder name")
    start = p.add_mutually_exclusive_group()
    source = start.add_argument("--from", dest="source",
                                help="which example to copy (default: hello-world); run `pdt examples` to see them")
    source.completer = completion.examples
    start.add_argument("--from-scripts", action="store_true",
                       help="write requirements.psd1 and run.py for the .ps1 files already in APP/, "
                            "to edit how they run")
    p.set_defaults(func=cmd_new)
    p = add_parser("list", help="show every app")
    output = p.add_mutually_exclusive_group()
    output.add_argument("--names", action="store_true",
                        help="print only the name of each enabled app, one per line")
    output.add_argument("--json", action="store_true", help="print JSON for a script or an agent")
    p.set_defaults(func=cmd_list)
    p = add_parser("validate", help="check config and env")
    app = p.add_argument("app", nargs="?",
                         help="one app's folder name; leave it off inside an app folder to "
                              "check that app, or anywhere else to check every app")
    app.completer = completion.apps
    p.add_argument("--all", action="store_true",
                   help="check every enabled app, even inside an app folder")
    p.add_argument("--json", action="store_true", help="print JSON for a script or an agent")
    p.set_defaults(func=cmd_validate)
    p = add_parser("run", help="run an app locally")
    app = p.add_argument("app", nargs="?", help=APP_HELP)
    app.completer = completion.apps
    p.add_argument("--deployed", action="store_true",
                   help="start the deployed job now, instead of running the app on this machine")
    p.add_argument("--follow", action=argparse.BooleanOptionalAction,
                   help="with --deployed, print the run's log until it ends and exit with the "
                        "run's result; on when a person is at the terminal, and --no-follow "
                        "turns it off; a run on this machine always does")
    p.add_argument("--no-sign-in", action="store_true",
                   help="serve a web app with no Google sign-in in front of it")
    p.add_argument("--kill", action="store_true",
                   help="stop each run of the deployed job that runs now, with its child processes")
    p.set_defaults(func=cmd_run)
    p = add_parser("deploy", help="deploy an app")
    app = p.add_argument("app", nargs="?", help=APP_HELP)
    app.completer = completion.apps
    p.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    p.add_argument("--all", action="store_true",
                   help="deploy every enabled app; with --yes or no terminal, several at once")
    p.add_argument("--skip-failures", action="store_true",
                   help="with --all, go on past an app that fails to deploy instead of asking")
    p.add_argument("--run", action="store_true",
                   help="after the deploy, start a run and follow its log without asking; "
                        "with --all, run each app that deployed")
    p.add_argument("--rebuild", action="store_true",
                   help="build and push the image and deploy every resource again, "
                        "even when the app did not change")
    p.add_argument("--force", action="store_true",
                   help="deploy every resource again, even when the app did not change "
                        "since its last deploy; builds the image only when it changed")
    p.add_argument("--plan", action="store_true",
                   help="show the plan and the monthly cost estimate, then stop; "
                        "deploys nothing and saves no config file")
    p.set_defaults(func=cmd_deploy)
    p = add_parser("login", help="sign in again to an app's platform")
    app = p.add_argument("app", nargs="?", help=APP_HELP)
    app.completer = completion.apps
    p.set_defaults(func=cmd_login)
    p = add_parser("destroy", help="delete an app's deployed resources")
    app = p.add_argument("app", nargs="?", help=APP_HELP)
    app.completer = completion.apps
    p.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    p.add_argument("--all", action="store_true",
                   help="destroy every deployed app, in order; each app asks before it is "
                        "destroyed")
    p.add_argument("--skip-failures", action="store_true",
                   help="with --all, go on past an app that fails to destroy instead of asking")
    p.set_defaults(func=cmd_destroy)
    p = add_parser("pause", help="stop an app's schedule from starting runs, or stop a web "
                                 "app's server")
    app = p.add_argument("app", nargs="?", help=APP_HELP)
    app.completer = completion.apps
    p.set_defaults(func=cmd_pause)
    p = add_parser("unpause", help="let a paused app's schedule start runs again, or start a "
                                   "paused web app's server")
    app = p.add_argument("app", nargs="?", help=APP_HELP)
    app.completer = completion.apps
    p.set_defaults(func=cmd_unpause)
    p = add_parser("secrets", help="compare, send, or fetch a deployed app's .env values")
    app = p.add_argument("app", nargs="?", help=APP_HELP)
    app.completer = completion.apps
    action = p.add_argument("action", nargs="?",
                            metavar="{" + ",".join(config.SECRET_ACTIONS) + "}",
                            help="diff shows what save would change (the default); "
                                 "save sends your .env values to the deployed app; "
                                 "get copies the deployed values into a file; "
                                 "set NAME puts one value, read from stdin, into the deployed app")
    action.completer = completion.secret_actions
    p.add_argument("name", nargs="?", help="the env var that set changes")
    p.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    p.set_defaults(func=cmd_secrets)
    p = add_parser("storage", help="read or manage an app's data store")
    app = p.add_argument("app", nargs="?", help=APP_HELP)
    app.completer = completion.apps
    rest = p.add_argument("rest", nargs=argparse.REMAINDER,
                          help="ls [PATH] [--recursive] [--json], get PATH [DEST] (a file or a "
                               "folder), get --run N [DEST] (the output folder of run N of pdt "
                               "runs), query SQL, unlock [--yes], destroy [--yes], or --open "
                               "(after get: open what get saved); with --local, the files of "
                               "`pdt run` on this computer")
    rest.completer = completion.storage_args
    p.set_defaults(func=cmd_storage)
    p = add_parser("runs", help="list a deployed app's recent runs")
    app = p.add_argument("app", nargs="?", help=APP_HELP)
    app.completer = completion.apps
    p.add_argument("--since", help=SINCE_HELP)
    p.add_argument("--span", help=SPAN_HELP)
    p.add_argument("--count", type=int, help=COUNT_HELP)
    p.add_argument("--open", action="store_true", help="open the runs page")
    p.add_argument("--include-local", action="store_true", help=INCLUDE_LOCAL_HELP)
    p.add_argument("--json", action="store_true", help="print JSON for a script or an agent")
    p.set_defaults(func=cmd_runs)
    p = add_parser("logs", help="read the log of one of a deployed app's runs")
    app = p.add_argument("app", nargs="?", help=APP_HELP)
    app.completer = completion.apps
    p.add_argument("number", nargs="?", type=int,
                   help="which run, as `pdt runs` numbers them (default: 1, the newest)")
    p.add_argument("--id", action="append",
                   help="which run, by the id `pdt runs` shows, instead of a number; "
                        "repeat it to read several runs at once")
    p.add_argument("--since", help=SINCE_HELP)
    p.add_argument("--span", help=SPAN_HELP)
    p.add_argument("--count", type=int, help=COUNT_HELP)
    p.add_argument("--failed", action="store_true", help="read the newest failed run")
    p.add_argument("--errors", action="store_true",
                   help="leave out DEBUG and INFO lines")
    p.add_argument("--lines", type=int, help="print this many lines (default: 20)")
    p.add_argument("--head", action="store_true",
                   help="print the first lines, not the last")
    p.add_argument("--full", action="store_true",
                   help="print every line, not only the last 20")
    p.add_argument("--follow", action=argparse.BooleanOptionalAction,
                   help="keep printing new lines until the run ends and its log is complete; "
                        "on for a running run when a person is at the terminal, and "
                        "--no-follow turns it off")
    p.add_argument("--list", action="store_true",
                   help="list each run log")
    p.add_argument("--open", action="store_true", help="open the logs page, or run N's log")
    p.add_argument("--include-local", action="store_true", help=INCLUDE_LOCAL_HELP)
    p.add_argument("--json", action="store_true", help="print JSON for a script or an agent")
    p.set_defaults(func=cmd_logs)
    p = add_parser("health", help="show whether each app is deployed and its last run succeeded")
    app = p.add_argument("app", nargs="?",
                         help="one app's folder name; leave it off inside an app folder to "
                              "check that app, or anywhere else to check every app")
    app.completer = completion.apps
    p.add_argument("--all", action="store_true",
                   help="check every enabled app, even inside an app folder")
    p.add_argument("--json", action="store_true", help="print JSON for a script or an agent")
    p.set_defaults(func=cmd_health)
    p = add_parser("alerts", help="choose where pdt posts deploys and runs, such as Slack, Microsoft Teams, or email")
    actions = p.add_subparsers(dest="action", metavar="<action>", required=True, prog="pdt alerts")
    actions.add_parser(
        "setup", help="choose the alert types and events, connect each one, and offer a test "
                      "message", formatter_class=HelpFormatter)
    actions.add_parser(
        "test", help="send a test message to every alert that is set up",
        formatter_class=HelpFormatter)
    p.set_defaults(func=cmd_alerts)
    p = add_parser("register",
                   help="connect this computer to AutoIDM managed services")
    p.add_argument("--code",
                   help="the one-time enrollment code from AutoIDM, such as KQ7M-2RTX; leave it "
                        "off to sign in through a browser")
    p.add_argument("--api-url",
                   help=f"the AutoIDM address (default: PDT_API_URL, else {config.AUTOIDM_API_URL})")
    p.add_argument("-y", "--yes", action="store_true",
                   help="install the service without asking, and do not wait for the Connect pages")
    p.set_defaults(func=cmd_register)
    p = add_parser("unregister",
                   help="disconnect this computer from the pdt portal and delete its local key")
    p.add_argument("--customer", metavar="CUS",
                   help="which customer registration to remove (default: the current project's "
                        "customer, or the only registration on this computer)")
    p.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    p.add_argument("--force", action="store_true",
                   help="remove the local registration files even if AutoIDM cannot be reached")
    p.set_defaults(func=cmd_unregister)
    p = add_parser("service", help="manage your apps from the pdt portal on this computer")
    actions = p.add_subparsers(dest="action", metavar="<action>", required=True, prog="pdt service")

    def add_action(group, name: str, **kwargs):
        return group.add_parser(
            name, formatter_class=rich_argparse.RawDescriptionRichHelpFormatter, **kwargs)

    q = add_action(actions, "install", help="start the service now and at each boot")
    projects = q.add_argument("--projects", metavar="DIR",
                              help="one project to serve, or the folder that holds the projects "
                                   "to serve (default: the current project, and the folder "
                                   "service/projects in pdt's data folder)")
    projects.completer = completion.directories
    q.add_argument("--proxy", metavar="URL",
                   help="the proxy for the service and its jobs (default: the proxy of this "
                        "computer's settings)")
    q.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    q = add_action(actions, "status", help="show the service, its last checks, and running commands")
    q.add_argument("--json", action="store_true", help="print JSON for a script or an agent")
    add_action(actions, "start", help="start the installed service through its service manager")
    q = add_action(actions, "remove", help="stop the service and remove it from this computer; "
                                           "the registration stays")
    q.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    p.set_defaults(func=cmd_service)
    p = add_parser("alert", help="send an alert of your app's own to the alerts that select it")
    p.add_argument("name", help="the event name, <group>:<name>, for example reports:over-limit")
    p.add_argument("text", help="the summary line of the message")
    p.add_argument("--link", help="a URL that the message shows as an Open button")
    p.add_argument("--field", action="append", metavar="NAME=VALUE",
                   help="a labelled line in the message; repeat it for more lines")
    p.add_argument("--option", action="append", metavar="TYPE.NAME=VALUE",
                   help="a setting for one alerts type, for example email.subject=Urgent; "
                        "repeat it for more settings, or for more values of one setting")
    p.set_defaults(func=cmd_alert)
    p = add_parser("gui", help="open the project's dashboard in your web browser")
    p.add_argument("--port", type=int, default=config.GUI_PORT,
                   help=f"the local port to serve on (default: {config.GUI_PORT})")
    p.add_argument("--background", action="store_true",
                   help="leave the server running after this command returns; "
                        "stop it with pdt gui --stop")
    p.add_argument("--no-browser", action="store_true",
                   help="start the server without opening a browser")
    p.add_argument("--stop", action="store_true",
                   help="stop a server started with --background")
    p.set_defaults(func=cmd_gui)
    add_parser("upgrade", help="move pdt, and the pdt version each app pins, to the newest "
                               "release").set_defaults(func=cmd_upgrade)
    add_parser("migrate", help=argparse.SUPPRESS,
               description="Run every migration again. You do not need this: every pdt command "
                           "already moves the project's settings to those this pdt reads. It "
                           "is for an old setting that a branch made before a migration brought "
                           "back.").set_defaults(func=cmd_migrate)
    add_parser("help", help="get help from AutoIDM").set_defaults(func=cmd_help)
    p = add_parser("completion", help="turn on tab completion in your shell")
    p.add_argument("shell", nargs="?", choices=completion.SHELLS,
                   help="which shell; pdt works it out when left off")
    p.add_argument("--script", action="store_true",
                   help="print the completion script instead of installing it")
    p.set_defaults(func=cmd_completion)
    for name, label in (("aws", "AWS"), ("az", "Azure"), ("gcloud", "Google Cloud")):
        p = add_parser(name, help=f"run the {label} CLI that pdt installs")
        args = p.add_argument("args", nargs=argparse.REMAINDER)
        args.completer = completion.files
    parser.commands = sub.choices
    entries = {a.dest: a for a in sub._choices_actions}
    for title, names in COMMAND_GROUPS.items():
        group = parser.add_argument_group(title)
        for name in names:
            group._group_actions.append(entries[name])
    return parser


def run() -> int:
    parser = build_parser()
    completion.configure(parser, HIDDEN_COMMANDS)
    try:
        if len(sys.argv) > 1 and sys.argv[1] in CLOUD_CLIS:
            # Before argparse, so the cloud CLI parses its own flags. --project keeps
            # `uvx pdt aws` working; deploy.provider_command explains why.
            script = Path(__file__).with_name(CLOUD_CLIS[sys.argv[1]])
            deploy.announce_install(script)
            return deploy.run_provider(
                ["uv", "run", "--project", str(Path.cwd()), "--script", str(script),
                 *sys.argv[1:]]).returncode
        args = parser.parse_args()
        if args.welcome:
            scaffold.welcome()
            if args.command is not None:
                parser.error("--welcome takes no command")
            return 0
        if args.command is None:
            parser.print_help()
            return 0
        if getattr(args, "json", False):
            console.to_stderr()
        # Every command reads the settings in the shape of this pdt, so the project moves to it
        # first. `pdt deploy --plan` changes no file, so it stops instead when a move is due.
        if args.command not in NO_PROJECT_COMMANDS | OWN_MIGRATIONS:
            migrate_project(plan=getattr(args, "plan", False))
            local_runs.clean_up()
        return args.func(args)
    except ConfigError as e:
        console.error(console.escape(str(e)))
        if isinstance(e, config.LockHeld) and os.environ.get(config.SERVICE_CHILD_ENV):
            return config.LOCKED_EXIT
        return 1
    except KeyboardInterrupt:
        console.say()
        return 130
    finally:
        lifecycle.flush()


def migrate_project(plan: bool = False) -> None:
    """Move the project's settings to those this pdt reads (pdt.migrations)."""
    try:
        project = config.find_project()
    except ConfigError:
        return  # the command says there is no project
    migrations.run(project, plan=plan)


def cmd_migrate(args) -> int:
    """Run every migration, not only those newer than the project: each leaves a file without
    its old shape as it is, so this moves only what a branch made before a migration brought
    back."""
    finished = migrations.run(config.find_project(), everything=True)
    if len(finished) < len(migrations.MIGRATIONS):
        return 1
    console.done("This project has the settings this pdt reads.")
    return 0


def main() -> int:
    return watch.watched(run, {name for names in COMMAND_GROUPS.values() for name in names}
                         | HIDDEN_COMMANDS)


if __name__ == "__main__":
    sys.exit(main())
