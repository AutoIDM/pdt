"""What a project sends to AutoIDM when its pdt.yml has `managed_services`:

    managed_services:
      customer: cus_7a1c09e4b2
      send_run_history: true    # or a list of app names; true by default
      send_logs: [report]       # or true; false by default
      send_artifacts: false     # or a list, or true; false by default

A request that fails is a warning, and pdt does not send it again. After a 401,
which means AutoIDM refused the registration, pdt sends nothing more. A deployed
web app and a run in CI send nothing.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from pdt import config, console

KEY = "managed_services"
SEND_DEFAULTS = {"send_run_history": True, "send_logs": False, "send_artifacts": False}
CUSTOMER = re.compile(r"cus_[0-9a-f]{10}")
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_LISTED_ARTIFACTS = 500
WARNED_ENV = "PDT_MANAGED_SERVICES_WARNED"
APP_DEPLOYED = "app:deployed"
APP_DESTROYED = "app:destroy-completed"
# The project, app, run, and file names that AutoIDM takes.
BACKEND_NAME = re.compile(r"(?!\.{1,2}$)(?!-)[A-Za-z0-9._-]{1,128}")


def backend_name(name: str) -> str:
    """`name` as AutoIDM takes it. The hash keeps `My Jobs` apart from `My-Jobs`."""
    if BACKEND_NAME.fullmatch(name):
        return name
    readable = re.sub(r"[^A-Za-z0-9._-]+", "-", name)[:119]
    return f"{readable}-{hashlib.sha256(name.encode()).hexdigest()[:8]}".lstrip("-")


def event_body(name: str, at: str, params: dict) -> dict:
    params = {**params, "project": backend_name(params["project"]),
              "app": backend_name(params["app"])}
    return {"version": 1, "event": {"name": name, "at": at, "params": params}}


def output_folder(app_dir: Path, run_id: str, fallback: Path) -> Path:
    """The folder that storage.sync gives the run, or `fallback` when pdt cannot write in the
    app folder."""
    folder = app_dir / ".pdt" / "runs" / run_id / "output"
    try:
        folder.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        fallback.parent.mkdir(parents=True, exist_ok=True)
        return fallback
    return folder


def artifact_files(output: Path) -> list[Path]:
    """Leaves out each link to a place outside `output`, so a run cannot send a file from
    elsewhere on the computer."""
    if not output.is_dir():
        return []
    if output.is_symlink() or output.is_junction():
        console.warn(f"AutoIDM did not get the artifacts of this run: {console.value(output)} "
                     "links to another place.")
        return []
    root = output.resolve()
    files = []
    for path in sorted(output.rglob("*")):
        try:
            inside = path.resolve().is_relative_to(root)
        except (OSError, RuntimeError):
            inside = False
        if not inside:
            console.warn(f"AutoIDM did not get {console.value(path)}: it links to a place "
                         f"outside {console.value(output)}, or into a loop.")
        elif path.is_file():
            files.append(path)
    return files


def artifact_list(output: Path, files: list[Path]) -> dict[str, object]:
    paths = sorted(path.relative_to(output).as_posix() for path in files)
    listed = {"artifacts": [{"path": path, "size": (output / path).stat().st_size}
                            for path in paths[:MAX_LISTED_ARTIFACTS]]}
    if len(paths) > MAX_LISTED_ARTIFACTS:
        listed["artifacts_more"] = len(paths) - MAX_LISTED_ARTIFACTS
    return listed


def parse(raw: object, where: str) -> dict:
    example = "for example customer: cus_7a1c09e4b2"
    if not isinstance(raw, dict):
        raise config.ConfigError(f"{where}: managed_services must hold customer, {example}")
    for key in raw:
        if key != "customer" and key not in SEND_DEFAULTS:
            raise config.ConfigError(
                f"{where}: managed_services: unknown key {key!r}; it takes: customer, "
                + ", ".join(SEND_DEFAULTS))
    customer = raw.get("customer")
    if not (isinstance(customer, str) and CUSTOMER.fullmatch(customer)):
        raise config.ConfigError(
            f"{where}: managed_services: customer must be the customer ID that AutoIDM gave "
            f"you, {example}")
    parsed = {"customer": customer}
    for key, default in SEND_DEFAULTS.items():
        value = raw.get(key, default)
        if not (isinstance(value, bool) or (
                isinstance(value, list) and all(isinstance(name, str) for name in value))):
            raise config.ConfigError(
                f"{where}: managed_services: {key} must be true, false, or a list of app names")
        parsed[key] = value
    return parsed


def problems(raw: object, apps: list[str]) -> list[str]:
    try:
        parsed = parse(raw, config.PROJECT_FILE)
    except config.ConfigError as e:
        return [str(e)]
    return [f"{config.PROJECT_FILE}: managed_services: {key} names {name!r}, which is not an "
            "app in this project"
            for key in SEND_DEFAULTS if isinstance(parsed[key], list)
            for name in parsed[key] if name not in apps]


def settings() -> dict | None:
    root = config.load_yaml(config.find_project() / config.PROJECT_FILE)
    if KEY not in root:
        return None
    return parse(root[KEY], config.PROJECT_FILE)


def sends(found: dict, key: str, app: str) -> bool:
    value = found[key]
    return value is True or (isinstance(value, list) and app in value)


def warn_once(message: str) -> None:
    if os.environ.get(WARNED_ENV):
        return
    os.environ[WARNED_ENV] = "1"
    console.warn(message)


def place(platform: dict) -> str | None:
    """`<provider>:<account, subscription, or project>:<region>`, or None for windows."""
    provider = platform.get("provider")
    if provider not in config.CONTAINER_PROVIDERS:
        return None
    scope = next((str(platform[key]) for key in config.FOUND_KEYS if platform.get(key)), "")
    return f"{provider}:{scope}:{platform.get('region') or ''}"


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Sender:
    app: str
    settings: dict
    registration: object
    refused: bool = False

    def wants(self, key: str) -> bool:
        return sends(self.settings, key, self.app)

    def send(self, what: str, call) -> None:
        from pdt.utils import autoidm
        if self.refused:
            return
        try:
            call()
        except autoidm.AutoidmError as e:
            if e.status == 401:
                self.refused = True
                console.warn(self.refusal())
            else:
                console.warn(f"AutoIDM did not get {what}: {console.escape(str(e))}")

    def event(self, name: str, at: str, params: dict) -> None:
        from pdt.utils import autoidm
        body = event_body(name, at, params)
        self.send(f"the {console.value(name)} event",
                  lambda: autoidm.post(self.registration, "/v1/events", body))

    def upload(self, kind: str, data: bytes, filename: str, params: dict) -> None:
        from pdt.utils import autoidm
        body = {"kind": kind, "project": backend_name(params["project"]),
                "app": backend_name(params["app"]),
                "run_id": params["run_id"], "filename": filename}
        self.send(f"the {kind} {console.value(filename)}",
                  lambda: autoidm.upload(self.registration, body, data))

    def run_started(self, at: datetime, name: str, params: dict) -> None:
        if self.wants("send_run_history"):
            self.event(name, at.strftime("%Y-%m-%dT%H:%M:%SZ"), params)

    def run_ended(self, name: str, params: dict, duration: float, log: Path | None,
                  output: Path | None) -> None:
        run_id = str(params["run_id"])
        files = None
        listed = {}
        if output is not None and (self.wants("send_run_history") or self.wants("send_artifacts")):
            try:
                files = artifact_files(output)
                listed = artifact_list(output, files)
            except OSError as e:
                console.warn(f"AutoIDM did not get the artifact list of this run: "
                             f"{console.escape(str(e))}")
        if self.wants("send_run_history"):
            self.event(name, now(), {**params, "duration_seconds": round(duration, 1), **listed})
        if log is not None:
            self.upload_log(log, f"{run_id}.log", params)
        if files and self.wants("send_artifacts") and not self.refused:
            try:
                self.upload_artifacts(output, files, f"{run_id}.zip", params)
            except (OSError, RuntimeError, ValueError, zipfile.BadZipFile,
                    zipfile.LargeZipFile) as e:
                console.warn(f"AutoIDM did not get the artifacts {console.value(run_id + '.zip')}: "
                             f"{console.escape(str(e))}")

    def upload_log(self, log: Path, filename: str, params: dict) -> None:
        try:
            size = log.stat().st_size
            if size > MAX_UPLOAD_BYTES:
                console.warn(f"AutoIDM did not get the log {console.value(filename)}: it is "
                             f"{console.size(size)}, over the {console.size(MAX_UPLOAD_BYTES)} "
                             "limit.")
                return
            with log.open("rb") as kept:
                data = kept.read(size)
        except OSError as e:
            console.warn(f"AutoIDM did not get the log {console.value(filename)}: "
                         f"{console.escape(str(e))}")
            return
        if data:
            self.upload("log", data, filename, params)

    def upload_artifacts(self, output: Path, files: list[Path], filename: str,
                         params: dict) -> None:
        if not files:
            return
        with tempfile.TemporaryDirectory(prefix="pdt-artifacts-") as folder:
            archive = Path(folder) / filename
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED,
                                 strict_timestamps=False) as zipped:
                for path in files:
                    zipped.write(path, path.relative_to(output).as_posix())
            size = archive.stat().st_size
            if size > MAX_UPLOAD_BYTES:
                console.warn(f"AutoIDM did not get the artifacts {console.value(filename)}: the "
                             f"zip is {console.size(size)}, over the "
                             f"{console.size(MAX_UPLOAD_BYTES)} limit.")
                return
            self.upload("artifact", archive.read_bytes(), filename, params)

    def deployed(self, params: dict, app: dict, platform: dict) -> None:
        from pdt import regions
        if not self.wants("send_run_history"):
            return
        zone = regions.local_timezone() if app["timezone"] == "local" else app["timezone"]
        schedule = config.cron_expression(app["schedule"]) if app["schedule"] else None
        self.event(APP_DEPLOYED, now(), {**params, "schedule": schedule, "timezone": zone,
                                         "place": place(platform)})

    def destroyed(self, params: dict, platform: dict) -> None:
        if self.wants("send_run_history"):
            self.event(APP_DESTROYED, now(), {**params, "place": place(platform)})

    def refusal(self) -> str:
        from pdt.utils import autoidm
        found = self.registration
        if found.source == autoidm.ID_ENV:
            return (f"AutoIDM refused the cloud registration "
                    f"{console.value(found.installation_id)} of {console.value(self.app)} "
                    f"({console.value(autoidm.ID_ENV)} in the app's secret), so it isn't "
                    f"receiving this app's runs. To make a new one, run "
                    f"{console.value(f'pdt deploy {self.app} --force')} on a computer that is "
                    "registered to AutoIDM.")
        key = Path(found.source).with_suffix(".key")
        return (f"AutoIDM refused the registration {console.value(found.installation_id)} in "
                f"{console.value(found.source)}, so it isn't receiving this app's runs on this "
                f"computer. Ask AutoIDM whether it was revoked. To register this computer again, delete "
                f"{console.value(found.source)} and {console.value(key)}, then run "
                f"{console.value('pdt register --code CODE')} with a new code.")


def find_registration(customer: str, machine: bool = False, warn: bool = True):
    """Only this computer's own registration when `machine`. None comes with one warning,
    unless `warn` is false."""
    from pdt.utils import autoidm
    try:
        found = (autoidm.machine_registration(customer) if machine
                 else autoidm.registration(customer))
    except (autoidm.AutoidmError, ValueError, KeyError) as e:
        if not warn:
            return None
        warn_once(f"pdt cannot use the AutoIDM registration for {console.value(customer)}: "
                  f"{console.escape(str(e))}. This computer sends nothing to AutoIDM.")
        return None
    if found is None and warn:
        warn_once(f"This computer is not registered to AutoIDM for {console.value(customer)}, "
                  f"so it sends nothing to AutoIDM. To register it, run "
                  f"{console.value('pdt register --code CODE')} with the code from AutoIDM.")
    return found


def in_ci() -> bool:
    return os.environ.get("CI", "").strip() != ""


def sender(app: str, warn: bool = True) -> Sender | None:
    if in_ci():
        return None
    try:
        found = settings()
    except config.ConfigError as e:
        warn_once(f"{console.escape(str(e))}. pdt sends nothing to AutoIDM.")
        return None
    if found is None:
        return None
    registration = find_registration(found["customer"], warn=warn)
    return None if registration is None else Sender(app, found, registration)
