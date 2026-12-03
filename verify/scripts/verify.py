"""Deploy every app of one provider, check the account, then destroy them.

    verify.py <provider> [--report FILE]

The scenario is fixed. The account may hold other pdt apps, so the run
checks only what its own apps make. It first destroys every app, so a
leftover of an earlier run is logged and removed instead of failing the run,
then asserts that no resource of its apps exists, records everything else
the account holds, deploys every app with one `pdt deploy --all`, deploys each app of a cloud provider
again and checks that pdt says the app is unchanged, deploys the first app with `--force` and checks that
pdt does not say so, reads each app's run history with `pdt health` and
`pdt runs` (no app has run yet, so this proves the read path), records which resource each app owns and which
resources the apps share, then destroys the apps one at a time and checks
after each one that the destroyed app is gone and that nothing else moved.
At the end the account must hold exactly what it held before the run.
If the initial check fails, the run exits without deploying anything.
After that check passes, a failure attempts to destroy every app and exits 1.
"""

from __future__ import annotations

import argparse
import functools
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

import yaml

from inventory import INVENTORIES, SETTINGS, SHARED, UNTAGGED, classify, names

PROJECT = Path(__file__).resolve().parent.parent
DEADLINE_SECONDS = 180
UNCHANGED = "is unchanged since its last deploy"
POLL_SECONDS = 10


@dataclass
class Step:
    name: str
    ok: bool
    detail: str = ""


def wait_for(inventory, check, sleep=time.sleep, clock=time.monotonic):
    """Re-read the account until its listing catches up with the deletions.

    Returns the last listing, so every check on the same state reads it once.
    """
    deadline = clock() + DEADLINE_SECONDS
    while True:
        resources = inventory()
        if not check(resources) or clock() >= deadline:
            return resources
        sleep(POLL_SECONDS)


def kept_by_design(resource):
    """A data store outlives its apps, so no check expects it to go."""
    return resource.tags.get("pdt-lifecycle") == "retain"


def listing(inventory):
    return [resource for resource in inventory() if not kept_by_design(resource)]


def describe(resource):
    text = f"{resource.kind} {resource.name or resource.id}"
    return f"{text} ({resource.note})" if resource.note else text


def belongs(resource, apps):
    """Named or tagged for one of these apps, tagged managed-by=pdt or not."""
    return (resource.tags.get("pdt-app") in apps
            or any(names(resource, app) for app in apps))


def leftover_check(apps):
    def check(resources):
        return [f"{describe(resource)} still exists" for resource in resources
                if belongs(resource, apps)]
    return check


def clear_leftovers(steps, apps, run_pdt, inventory, report):
    """Destroy every app, so the run starts from what destroy leaves behind.

    A cancelled run leaks what it made. Destroy removes a shared resource only
    when no app uses it, so this also takes away a shared leftover of these
    apps and leaves one that another app still uses.
    """
    found = [f"{describe(resource)} is left over from an earlier run"
             for resource in inventory() if belongs(resource, apps)]
    failures = []
    for app in apps:
        code = run_pdt("destroy", app, "--yes")
        if code != 0:
            failures.append(f"pdt destroy {app} exited {code}")
    step = Step("destroy what an earlier run left", not failures,
                "\n".join(failures + found))
    steps.append(step)
    report(step)
    return step.ok


def untagged_check(apps, baseline):
    def check(resources):
        return [f"{describe(resource)} carries no managed-by=pdt tag"
                for resource in resources
                if resource.id not in baseline and classify(resource, apps) == UNTAGGED]
    return check


def gone_check(ids):
    def check(resources):
        present = {resource.id for resource in resources}
        return [f"{item} still exists" for item in sorted(ids & present)]
    return check


def untouched_check(owned, shared, remaining, baseline):
    expected = set(baseline) | (set(shared) if remaining else set())
    for app in remaining:
        expected |= owned[app]

    def check(resources):
        present = {resource.id for resource in resources}
        return [f"{item} is gone but should still exist"
                for item in sorted(expected - present)]
    return check


def baseline_check(baseline):
    def check(resources):
        present = {resource.id for resource in resources}
        return ([f"{describe(resource)} still exists" for resource in resources
                 if resource.id not in baseline]
                + [f"{item} existed before the run and is gone"
                   for item in sorted(baseline - present)])
    return check


def ownership(resources, apps):
    owned = {app: set() for app in apps}
    shared = set()
    for resource in resources:
        owner = classify(resource, apps)
        if owner == SHARED:
            shared.add(resource.id)
        else:
            owned[owner].add(resource.id)
    return owned, shared


def owner_problems(owned, apps):
    return [f"{app} owns no resource" for app in apps if not owned[app]]


def print_step(step):
    print(f"{'PASS' if step.ok else 'FAIL'}  {step.name}", flush=True)
    for line in step.detail.splitlines():
        print(f"      {line}", flush=True)


def record(steps, report, name, problems):
    step = Step(name, not problems, "\n".join(problems))
    steps.append(step)
    report(step)
    return step.ok


def scenario(steps, apps, run_pdt, inventory, report, wait, baseline, pdt_output):
    def checks(*named):
        """Record each check in order until one fails; a check re-reads only when the last listing fails it."""
        resources = None
        for name, checker in named:
            if resources is None or checker(resources):
                resources = wait(inventory, checker)
            if not record(steps, report, name, checker(resources)):
                return False
        return True

    def command(*args):
        code = run_pdt(*args)
        name = " ".join(arg for arg in args if arg != "--yes")
        return record(steps, report, name,
                      [] if code == 0 else [f"pdt {name} exited {code}"])

    def deploy_again(app, *flags):
        code, said = pdt_output("deploy", app, "--yes", *flags)
        name = " ".join(("deploy", app, *flags))
        if code != 0:
            return record(steps, report, name, [f"pdt {name} exited {code}"])
        if flags:
            return record(steps, report, f"{name} deploys an unchanged app",
                          [f"pdt said that {app} {UNCHANGED}"] if UNCHANGED in said else [])
        return record(steps, report, f"{name} again changes nothing",
                      [] if UNCHANGED in said else [f"pdt did not say that {app} {UNCHANGED}"])

    if not command("deploy", "--all", "--yes"):
        return
    if pdt_output:
        for app in apps:
            if not deploy_again(app):
                return
        if not deploy_again(apps[0], "--force"):
            return
    for app in apps:
        if not command("health", app) or not command("runs", app):
            return
    tagged = untagged_check(apps, baseline)
    resources = wait(inventory, tagged)
    if not record(steps, report, "every resource is tagged", tagged(resources)):
        return
    owned, shared = ownership(
        [resource for resource in resources if resource.id not in baseline], apps)
    if not record(steps, report, "every resource has an owner",
                  owner_problems(owned, apps)):
        return
    for index, app in enumerate(apps):
        if not command("destroy", app, "--yes"):
            return
        remaining = apps[index + 1:]
        named = [(f"{app} resources are gone", gone_check(owned[app])),
                 (f"other apps are untouched after destroy {app}",
                  untouched_check(owned, shared, remaining, baseline))]
        if not remaining:
            named.append(("account holds what it held before deploy",
                          baseline_check(baseline)))
        if not checks(*named):
            return


def verify(apps, run_pdt, inventory, report=print_step, wait=wait_for, pdt_output=None):
    steps: list[Step] = []
    cleanup = False
    try:
        try:
            if not clear_leftovers(steps, apps, run_pdt, inventory, report):
                return steps
            leftovers = leftover_check(apps)
            resources = wait(inventory, leftovers)
            if not record(steps, report, "no resource of these apps exists before deploy",
                          leftovers(resources)):
                return steps
            baseline = frozenset(resource.id for resource in resources)
            cleanup = True
            scenario(steps, apps, run_pdt, inventory, report, wait, baseline, pdt_output)
        except Exception as exc:
            record(steps, report, "unexpected error",
                   [f"{type(exc).__name__}: {exc}"])
    finally:
        if cleanup and any(not step.ok for step in steps):
            for app in apps:
                run_pdt("destroy", app, "--yes")
    return steps


def junit_tree(provider, steps):
    failures = sum(1 for step in steps if not step.ok)
    suite = ET.Element("testsuite", name=f"verify:{provider}",
                       tests=str(len(steps)), failures=str(failures))
    for step in steps:
        case = ET.SubElement(suite, "testcase", classname=f"verify.{provider}",
                             name=step.name)
        if not step.ok:
            failure = ET.SubElement(
                case, "failure",
                message=step.detail.splitlines()[0] if step.detail else step.name)
            failure.text = step.detail
    return ET.ElementTree(suite)


def write_report(path, provider, steps):
    junit_tree(provider, steps).write(path, encoding="utf-8", xml_declaration=True)


def matrix_rows(provider):
    matrix = yaml.safe_load((PROJECT / "pdt.yml").read_text())
    return [entry for entry in matrix["apps"]
            if (entry.get("platform") or {}).get("provider") == provider]


def provider_project(folder, rows):
    """Copy the project to `folder` with the apps of `rows` only, so `pdt deploy --all` there
    deploys no app of another provider."""
    shutil.copy(PROJECT / "pdt.yml", folder)
    for row in rows:
        shutil.copytree(PROJECT / row["name"], folder / row["name"])


def run_pdt(project, *args: str) -> int:
    return subprocess.run(["pdt", *args], cwd=project, check=False).returncode


def pdt_output(project, *args: str) -> tuple[int, str]:
    """The exit code of pdt and its lines as one line, because pdt wraps a long line."""
    proc = subprocess.run(["pdt", *args], cwd=project, check=False, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(proc.stdout, end="", flush=True)
    return proc.returncode, " ".join(proc.stdout.split())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="verify.py", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("provider", choices=sorted(INVENTORIES))
    parser.add_argument("--report", help="write a JUnit XML report to this file")
    args = parser.parse_args(argv)
    rows = matrix_rows(args.provider)
    if not rows:
        print(f"error: no app in verify/pdt.yml uses provider {args.provider}")
        return 1
    settings = SETTINGS[args.provider](rows[0].get("platform") or {})
    inventory = functools.partial(listing, functools.partial(INVENTORIES[args.provider], settings))
    with tempfile.TemporaryDirectory(prefix="pdt-verify-") as folder:
        project = Path(folder)
        provider_project(project, rows)
        steps = verify([row["name"] for row in rows], functools.partial(run_pdt, project),
                       inventory, pdt_output=functools.partial(pdt_output, project)
                       if args.provider != "windows" else None)
    if args.report:
        write_report(args.report, args.provider, steps)
    return 0 if all(step.ok for step in steps) else 1


if __name__ == "__main__":
    raise SystemExit(main())
