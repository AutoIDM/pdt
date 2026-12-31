"""`pdt register`: connect this computer to AutoIDM, in a browser or with a one-time code.

AutoIDM ties a code to the first public key that uses it. So pdt writes the key
as pending-<hash of the code>.key before it sends the code, and deletes that
file last: a retry after a crash or a lost answer sends the same key. The browser
makes a new code each time, so that flow makes a new key each time.

After the registration, pdt installs the pdt service on a Windows computer that
runs the project's jobs, and opens the Connect page of each cloud place of the
project. AutoIDM has both only with the portal, which answers `commands_approved`.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pdt import __version__, config, console, grants, managed_services, service_access
from pdt.config import can_prompt
from pdt.service_access import restrict_folder
from pdt.utils import autoidm

# Full control for SYSTEM (the scheduled task) and Administrators, and read for {user}, the
# account that runs pdt register, so its terminals without Run as administrator can read the key.
FOLDER_SDDL = "O:BAD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FR;;;{user})"
# What %ProgramData% gives a folder in it: every account can read and add files and folders, as an
# install of PowerShell does, and only an administrator can rename or replace registrations.
PDT_FOLDER_SDDL = ("O:BAD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICIIO;GA;;;CO)"
                   "(A;OICI;0x1200a9;;;BU)(A;CI;DCLCRPCR;;;BU)")
# SYSTEM, Administrators, and CREATOR OWNER, which Windows gives only to what an account adds.
ADMINISTRATORS = ("S-1-5-18", "S-1-5-32-544", "S-1-3-0")
# The rights that PDT_FOLDER_SDDL gives Users: on files, and on folders.
FILE_RIGHTS, FOLDER_RIGHTS = 0x1200a9, 0x1201bf
OBJECT_INHERIT = 2
# One line for each entry of the access list: the account, Allow or Deny, the rights, and what
# inherits them.
SHOW_ACCESS = ("$ErrorActionPreference = 'Stop'; "
               f"$folder = [IO.DirectoryInfo]$env:{service_access.PATH_ENV}; "
               "foreach ($rule in $folder.GetAccessControl().GetAccessRules($true, $true, "
               "[Security.Principal.SecurityIdentifier])) { '{0} {1} {2} {3}' -f "
               "$rule.IdentityReference.Value, $rule.AccessControlType, "
               "[int]$rule.FileSystemRights, [int]$rule.InheritanceFlags }")
DEVICE_KEY = "pending-device.key"
DEFAULT_POLL_SECONDS = 3
GRANT_POLL_SECONDS = 5
GRANT_WAIT_SECONDS = 15 * 60
PLATFORM_NAMES = {"win32": "windows", "darwin": "macos"}
SEND_QUESTIONS = {
    "send_run_history": ("Send the start, the end, and the result of each run to AutoIDM?", True),
    "send_logs": ("Send the log of each run to AutoIDM?", True),
    "send_artifacts": ("Send the output files of each run to AutoIDM?", False),
}


def make_folder(folder: Path) -> None:
    """Make `folder` and the pdt folder that holds it. On Windows, lock both, and delete each file
    in `folder` that an administrator does not own. A pdt folder that is already locked keeps its
    access list."""
    if os.name != "nt":
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        return
    for path, sddl in ((folder.parent, PDT_FOLDER_SDDL), (folder, FOLDER_SDDL)):
        path.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or path.is_junction():
            raise RuntimeError(f"{path} is a link to another folder; delete it")
        if path == folder or not locked(path):
            restrict_folder(path, sddl)
        if not autoidm.owned_by_administrators(path):
            raise RuntimeError(f"an administrator does not own {path}")
    for path in folder.iterdir():
        if not autoidm.owned_by_administrators(path):
            path.unlink()
            console.warn(f"Deleted {console.value(path)}, because an administrator did not "
                         "own it.")


def locked(folder: Path) -> bool:
    """Whether an administrator owns `folder` and no other account has more rights than
    PDT_FOLDER_SDDL gives Users."""
    if not autoidm.owned_by_administrators(folder):
        return False
    shown = service_access.run_powershell(SHOW_ACCESS, {service_access.PATH_ENV: str(folder)})
    for line in shown.splitlines():
        account, kind, rights, inherit = line.split()
        allowed = FILE_RIGHTS if int(inherit) & OBJECT_INHERIT else FOLDER_RIGHTS
        if kind == "Allow" and account not in ADMINISTRATORS and int(rights) & ~allowed:
            return False
    return True


def write_key(path: Path, key: Ed25519PrivateKey) -> None:
    config.write_text_atomically(path, autoidm.private_pem(key).decode(), newline="\n")


def prepare_folder() -> int:
    folder = autoidm.folder()
    if os.name == "nt" and not service_access.is_admin():
        console.error(f"pdt register writes the key of this computer in {console.value(folder)}, "
                      "which only an administrator can do. Run it in a terminal opened with "
                      "Run as administrator.")
        return 1
    try:
        make_folder(folder)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
        reason = str(e)
        if isinstance(e, subprocess.CalledProcessError) and (e.stderr or "").strip():
            reason = " ".join(e.stderr.split())
        console.error(f"pdt could not limit {console.value(folder)} to SYSTEM, "
                      f"Administrators, and your account, so it wrote no key: "
                      f"{console.escape(reason)}")
        return 1
    return 0


def default_api_url() -> str:
    return os.environ.get(autoidm.URL_ENV, "").strip() or config.AUTOIDM_API_URL


def register(code: str | None, api_url: str | None, assume_yes: bool = False,
             install_service: bool = True) -> int:
    api_url = (api_url or default_api_url()).strip().rstrip("/")
    if not autoidm.encrypted(api_url):
        console.error(f"--api-url {console.value(api_url)} is not an https address. Use one that "
                      f"starts with {console.value('https://')}, so nobody on the network can "
                      "read the code.")
        return 1
    prepared = prepare_folder()
    if prepared != 0:
        return prepared
    if code is None:
        answer, key, pending, user_code = register_in_browser(api_url)
    else:
        answer, key, pending, user_code = register_with_code(code, api_url)
    if answer is None:
        return 1
    customer = answer["customer_id"]
    other = other_customer(customer)
    if other is not None:
        return refuse_second_customer(answer, key, api_url, pending, other)
    if answer.get("email"):
        console.field("Signed in as", str(answer["email"]))
    with config.locked(autoidm.folder()):
        saved = save_registration(answer, key, api_url, pending, assume_yes)
    if saved != 0:
        return saved
    found = autoidm.machine_registration(customer)
    if user_code is not None:
        try:
            autoidm.post(found, "/v1/device/confirm", {"version": 1, "user_code": user_code})
        except autoidm.AutoidmError as e:
            console.warn(f"The portal page may not show success: {console.escape(str(e))}")
    if "commands_approved" not in answer:
        return 0
    result = install_here(customer, assume_yes) if install_service else 0
    approved = answer["commands_approved"] is True
    if not approved:
        console.say(f"The registration {console.value(answer['installation_id'])} receives no "
                    "commands until a customer administrator approves it on the Registrations "
                    "tab of the portal. It sends run history now.")
    return connect_places(answer.get("grants") or [], found, assume_yes, approved) or result


def say_backend_error(api_url: str, e: autoidm.AutoidmError) -> None:
    if not e.code and e.status in (403, 429, 502, 503, 504):
        console.error(f"{console.escape(str(e))}. Wait 5 minutes, then run this command again.")
        return
    if e.code or e.status not in (0, 404, 405):
        console.error(console.escape(str(e)))
        return
    if e.status:
        console.error(f"The address {console.value(api_url)} answered HTTP "
                      f"{console.value(e.status)}, so it is not an AutoIDM backend.")
    else:
        console.error(console.escape(str(e)))
    console.next_steps([("pdt register --api-url ADDRESS",
                         "use the AutoIDM address that AutoIDM gave you"),
                        (f"{autoidm.URL_ENV}=ADDRESS", "or set this environment variable")])


def revoke_new(answer: dict, key: Ed25519PrivateKey, api_url: str) -> bool:
    new = autoidm.Registration(answer["installation_id"], api_url, key, "new")
    try:
        autoidm.post(new, "/v1/unregister", {"version": 1})
    except autoidm.AutoidmError as e:
        console.warn(f"AutoIDM did not revoke the new installation "
                     f"{console.value(answer['installation_id'])}: {console.escape(str(e))}")
        return False
    return True


def customer_to_unregister(customer: str | None, found: list[str]) -> str | None:
    """`customer`, else the customer of the current project, else the only registration here.
    None after an error, or when this computer has no registration."""
    if customer is not None:
        if customer in found:
            return customer
        if found:
            console.error(f"This computer has no AutoIDM registration of "
                          f"{console.value(customer)}. It is registered for "
                          f"{', '.join(console.value(item) for item in found)}.")
        else:
            console.error(f"This computer has no AutoIDM registration of "
                          f"{console.value(customer)}.")
        return None
    try:
        project = (managed_services.settings() or {}).get("customer")
    except config.ConfigError:
        project = None
    if project in found:
        return project
    if len(found) == 1:
        return found[0]
    if found:
        console.error(f"This computer is registered to AutoIDM for "
                      f"{', '.join(console.value(item) for item in found)}. Name the customer "
                      "to remove.")
        console.next_steps([("pdt unregister --customer CUS", "remove one registration"),
                            ("pdt unregister", "or run it in the folder of that customer's "
                                               "project")])
    else:
        console.say("This computer is not registered with AutoIDM.")
    return None


def unregister(customer: str | None, assume_yes: bool = False, force: bool = False) -> int:
    """Remove the pdt service when it serves `customer`, revoke this computer's installation at
    AutoIDM, and delete <customer>.json and <customer>.key. A deployed cloud app keeps its own
    cloud registration, so it keeps running and sending to AutoIDM."""
    from pdt import service, service_backends
    from pdt.service_install import InstallError
    found = service.registrations_here()
    target = customer_to_unregister(customer, found)
    if target is None:
        return 0 if customer is None and not found else 1
    if os.name == "nt" and not service_access.is_admin():
        console.error(f"pdt unregister deletes the key of this computer in "
                      f"{console.value(autoidm.folder())} and removes the Windows service "
                      f"{console.value(service_backends.NAME)}, which only an administrator can do. "
                      "Open a terminal with Run as administrator.")
        return 1
    try:
        settings = service.read_settings()
    except InstallError as e:
        console.error(console.escape(str(e)))
        return 1
    served = settings is not None and settings.get("customer") == target
    if not assume_yes:
        console.heading("pdt will:")
        if served:
            console.bullet("stop the pdt service and each command it runs, and remove the "
                           f"Windows service {console.value(service_backends.NAME)}")
        console.bullet(f"revoke the installation of this computer at AutoIDM for "
                       f"{console.value(target)}")
        for path in autoidm.files(target):
            console.bullet(f"delete {console.value(path)}")
        console.say("Each app you deployed to a cloud keeps running and sending to AutoIDM.")
        if not can_prompt(None):
            console.warn("There is no one to answer. Run this in a terminal, or add --yes.")
            return 1
        try:
            if not console.confirm("Unregister this computer?"):
                console.say("Cancelled. Nothing changed.")
                return 0
        except EOFError:
            return 0
    if served:
        removed = service.remove_service(settings)
        if removed != 0:
            return removed
    try:
        found_registration = autoidm.machine_registration(target)
        if found_registration is None:
            raise autoidm.AutoidmError(f"{autoidm.files(target)[0]} is gone")
        autoidm.post(found_registration, "/v1/unregister", {"version": 1})
    except (autoidm.AutoidmError, ValueError) as e:
        if isinstance(e, autoidm.AutoidmError) and e.status == 401:
            console.note("AutoIDM had already revoked this installation")
        elif not force:
            console.error(f"pdt could not revoke this installation at AutoIDM, so the key stays: "
                          f"{console.escape(str(e))}")
            console.next_steps([("pdt unregister", "try again"),
                                ("pdt unregister --force", "delete the registration files of "
                                                           "this computer anyway")])
            return 1
        else:
            console.warn(f"pdt could not revoke this installation at AutoIDM: "
                         f"{console.escape(str(e))}. pdt deletes the registration files anyway.")
    else:
        console.done(f"AutoIDM revoked the installation "
                     f"{console.value(found_registration.installation_id)}.")
    with config.locked(autoidm.folder()):
        for path in autoidm.files(target):
            path.unlink(missing_ok=True)
    console.done(f"This computer is no longer registered to AutoIDM for "
                 f"{console.value(target)}.")
    console.next_steps([("pdt register", "register this computer again")])
    return 0


def register_with_code(code: str, api_url: str) -> tuple:
    folder = autoidm.folder()
    code = code.strip().upper()
    digest = hashlib.sha256(code.replace("-", "").encode()).hexdigest()
    pending = folder / f"pending-{digest[:16]}.key"
    with config.locked(folder):
        try:
            key = autoidm.load_key(pending.read_bytes())
        except (OSError, ValueError, autoidm.AutoidmError):
            key = Ed25519PrivateKey.generate()
            write_key(pending, key)
        try:
            answer = autoidm.register(api_url, {
                "code": code, "public_key": autoidm.public_key(key),
                "hostname": socket.gethostname(), "pdt_version": __version__})
        except autoidm.AutoidmError as e:
            if e.code in ("unknown_code", "code_used"):
                pending.unlink(missing_ok=True)
            if e.code == "unknown_code":
                console.error(f"AutoIDM does not know the code {console.value(code)}, or it "
                              "expired. Ask AutoIDM for a new code.")
            elif e.code == "code_used":
                console.error(f"Another computer already used the code {console.value(code)}. "
                              "Ask AutoIDM for a new code.")
            else:
                say_backend_error(api_url, e)
            return None, None, None, None
    return answer, key, pending, None


def save_registration(answer: dict, key: Ed25519PrivateKey, api_url: str, pending: Path,
                      assume_yes: bool = False) -> int:
    customer = answer["customer_id"]
    info, key_path = autoidm.files(customer)
    saved = {"installation_id": answer["installation_id"], "customer_id": customer,
             "api_url": api_url}
    if answer.get("command_keys"):
        saved |= {"command_keys": answer["command_keys"],
                  "command_keys_version": answer["command_keys_version"]}
    if info.is_file():
        found = json.loads(info.read_text(encoding="utf-8"))
        try:
            kept = autoidm.public_key(autoidm.load_key(key_path.read_bytes()))
        except (OSError, ValueError, autoidm.AutoidmError):
            kept = None
        if not (kept == autoidm.public_key(key)
                and found.get("installation_id") == answer["installation_id"]):
            console.error(f"This computer is already registered to AutoIDM for "
                          f"{console.value(customer)} as "
                          f"{console.value(found.get('installation_id'))} in "
                          f"{console.value(info)}. pdt kept that registration.")
            save_customer(customer)
            console.say("To replace the registration, delete these two files:")
            console.columns([(str(info), "the registration"), (str(key_path), "its key")])
            if pending.name == DEVICE_KEY:
                if revoke_new(answer, key, api_url):
                    console.say("pdt revoked the new installation "
                                f"{console.value(answer['installation_id'])}.")
                pending.unlink(missing_ok=True)
                console.next_steps([("pdt register", "register this computer again")])
            else:
                console.next_steps([("pdt register --code CODE",
                                     "register this computer again with the same code")])
            return 1
        if found != saved:
            config.write_text_atomically(info, json.dumps(saved) + "\n")
    else:
        write_key(key_path, key)
        config.write_text_atomically(info, json.dumps(saved) + "\n")
    console.done(f"Registered this computer to AutoIDM for {console.value(customer)} as "
                 f"{console.value(answer['installation_id'])}.")
    console.field("Saved in", str(info))
    save_customer(customer, assume_yes)
    pending.unlink(missing_ok=True)
    return 0


def device_start_body(key: Ed25519PrivateKey) -> dict:
    projects = []
    try:
        projects = [managed_services.backend_name(config.project_name())]
    except config.ConfigError:
        pass
    return {"public_key": autoidm.public_key(key), "hostname": socket.gethostname(),
            "pdt_version": __version__,
            "platform": PLATFORM_NAMES.get(sys.platform, sys.platform),
            "places": grants.places_of_project(), "projects": projects}


def wait_for_decision(api_url: str, codes: dict) -> dict | None:
    interval = max(1, int(codes.get("interval") or DEFAULT_POLL_SECONDS))
    deadline = time.monotonic() + float(codes.get("expires_in") or 900)
    body = json.dumps({"user_code": codes["user_code"],
                       "device_code": codes["device_code"]}).encode()
    headers = {"Authorization": f"Bearer {codes['device_code']}"}
    with console.waiting("waiting: approval in the browser"):
        while time.monotonic() < deadline:
            try:
                answer = autoidm.send_json(f"{api_url}/v1/device/poll", body, headers)
            except autoidm.AutoidmError as e:
                if e.code == "unknown_code":
                    break
                if e.status and not e.busy:
                    console.error(console.escape(str(e)))
                    return None
                answer = {"state": "waiting"}
            if answer.get("state") == "approved":
                return answer
            if answer.get("state") == "denied":
                console.error("The request was denied in the browser. pdt registered nothing.")
                return None
            time.sleep(interval)
    console.error(f"The code {console.value(codes['user_code'])} expired. Run "
                  f"{console.value('pdt register')} again for a new code.")
    return None


def approve_in_browser(api_url: str, body: dict) -> tuple[dict | None, str | None]:
    data = json.dumps(body).encode()
    try:
        codes = autoidm.answered(autoidm.send_json(f"{api_url}/v1/device/start", data),
                                 "/v1/device/start", "user_code", "device_code", "url")
        autoidm.check_url(codes["url"], "/v1/device/start")
    except autoidm.AutoidmError as e:
        if e.code == "not_found":
            console.error(f"{console.value(api_url)} has no page to sign in on. Ask AutoIDM for a "
                          "code.")
            console.next_steps([("pdt register --code CODE", "register with that code")])
        else:
            say_backend_error(api_url, e)
        return None, None
    console.say("To connect to AutoIDM, open this page and sign in:")
    console.command(codes["url"])
    console.field("Check that the page shows this code", codes["user_code"])
    console.say("On the page, choose your customer. For a new customer, type the registration "
                "code that AutoIDM gave you.")
    webbrowser.open(codes["url"])
    answer = wait_for_decision(api_url, codes)
    if answer is None:
        return None, None
    try:
        autoidm.answered(answer, "/v1/device/poll", "installation_id", "customer_id")
    except autoidm.AutoidmError as e:
        console.error(console.escape(str(e)))
        return None, None
    if not managed_services.CUSTOMER.fullmatch(answer["customer_id"]):
        console.error(f"AutoIDM answered with the customer ID {console.value(answer['customer_id'])}, "
                      "which is not one.")
        return None, None
    return answer, codes["user_code"]


def register_in_browser(api_url: str) -> tuple:
    folder = autoidm.folder()
    pending = folder / DEVICE_KEY
    key = Ed25519PrivateKey.generate()
    with config.locked(folder):
        write_key(pending, key)
    answer, user_code = approve_in_browser(api_url, device_start_body(key))
    if answer is None:
        pending.unlink(missing_ok=True)
    return answer, key, pending, user_code


def other_customer(customer: str) -> str | None:
    from pdt import service, service_install
    try:
        settings = service_install.read_settings()
    except service_install.InstallError:
        settings = None
    if settings and settings.get("customer") not in (None, customer):
        return settings["customer"]
    if os.name == "nt" and service_wanted() and service_access.is_admin():
        others = [name for name in service.registrations_here() if name != customer]
        if others:
            return others[0]
    return None


def refuse_second_customer(answer: dict, key: Ed25519PrivateKey, api_url: str, pending: Path,
                           other: str) -> int:
    from pdt import service
    revoke_new(answer, key, api_url)
    pending.unlink(missing_ok=True)
    console.error(console.escape(service.one_customer_message(other)))
    return 1


def service_wanted() -> bool:
    try:
        found = config.load_yaml(config.find_project() / config.PROJECT_FILE).get("platform")
    except config.ConfigError:
        return True
    provider = found.get("provider") if isinstance(found, dict) else None
    return provider in (None, "windows")


def install_here(customer: str, assume_yes: bool) -> int:
    from pdt import service, service_backends
    if not service_wanted():
        return 0
    if os.name != "nt":
        console.say(console.escape(service.WINDOWS_ONLY))
        return 0
    next_command = [(service.install_next_step(),
                     "manage your apps from the pdt portal on this computer")]
    if not service_access.is_admin():
        console.next_steps(next_command)
        return 0
    try:
        service_backends.choose()
    except service_backends.BackendError as e:
        console.warn(f"pdt did not install the service: {console.escape(str(e))}")
        return 0
    if not service.ask_access(assume_yes):
        console.next_steps(next_command)
        return 0
    return service.install_for(customer, None, None)


def grant_status(found: autoidm.Registration, place: str, retry: bool = False) -> dict:
    return autoidm.post(found, "/v1/grants/status", {"version": 1, "place": place}, retry)


def connect_places(chosen: list[str], found: autoidm.Registration, assume_yes: bool,
                   approved: bool) -> int:
    places = sorted({*chosen, *grants.places_of_project()})
    waiting: dict[str, str] = {}
    for place in places:
        try:
            status = grant_status(found, place, retry=True)
        except autoidm.AutoidmError as e:
            console.warn(f"AutoIDM did not answer about {console.value(place)}: "
                         f"{console.escape(str(e))}")
            continue
        if status.get("status") == "active":
            console.done(f"AutoIDM can deploy and run jobs in {console.value(place)}.")
        elif status.get("connect_url"):
            waiting[place] = status["connect_url"]
    if not waiting:
        return 0
    console.heading("To let AutoIDM deploy and run jobs in a place, open its Connect page:")
    for place, url in waiting.items():
        console.field(place, url)
    if assume_yes or not approved or not can_prompt(None):
        return 0
    for url in waiting.values():
        webbrowser.open(url)
    deadline = time.monotonic() + GRANT_WAIT_SECONDS
    with console.waiting("waiting: the Connect pages"):
        while waiting and time.monotonic() < deadline:
            time.sleep(GRANT_POLL_SECONDS)
            for place in list(waiting):
                try:
                    status = grant_status(found, place).get("status")
                except autoidm.AutoidmError:
                    continue
                if status == "active":
                    del waiting[place]
                    console.done(f"Granted: AutoIDM can deploy and run jobs in "
                                 f"{console.value(place)}.")
    for place in waiting:
        console.warn(f"Not granted: AutoIDM found no active grant for {console.value(place)} "
                     f"in {console.value(GRANT_WAIT_SECONDS // 60)} minutes.")
    return 1 if waiting else 0


def ask_send(key: str, assume_yes: bool) -> bool:
    question, default = SEND_QUESTIONS[key]
    if assume_yes or not can_prompt(None):
        return default
    try:
        return console.confirm(question, default)
    except EOFError:
        return default


def save_customer(customer: str, assume_yes: bool | None = None) -> None:
    """With `assume_yes` None (pdt sync), pdt.yml gets only the customer. pdt register asks for
    each key of SEND_QUESTIONS that pdt.yml does not have."""
    try:
        path = config.find_project() / config.PROJECT_FILE
    except config.ConfigError:
        console.next_steps([("pdt.yml", f"add {console.value('managed_services:')} with "
                                        f"{console.value('customer: ' + customer)} to send the "
                                        "run history of a project to AutoIDM")])
        return
    found = config.load_yaml(path).get(managed_services.KEY)
    update_customer = False
    if found is not None and (not isinstance(found, dict) or found.get("customer") != customer):
        existing = found.get("customer") if isinstance(found, dict) else None
        if (assume_yes is False and can_prompt(None) and isinstance(found, dict)
                and isinstance(existing, str) and existing):
            try:
                update_customer = console.confirm(
                    f"{path} is currently linked to {existing}, not {customer}. "
                    f"Update managed_services.customer to {customer}?",
                    False,
                )
            except EOFError:
                update_customer = False
        if not update_customer:
            if isinstance(existing, str) and existing:
                console.warn(
                    f"{console.value(path)} is linked to {console.value(existing)} in "
                    f"{console.value('managed_services:')}, not {console.value(customer)}, "
                    f"so this project does not send to AutoIDM for {console.value(customer)}."
                )
            else:
                console.warn(
                    f"{console.value(path)} names another customer in "
                    f"{console.value('managed_services:')}, so this project does not send to "
                    f"AutoIDM for {console.value(customer)}."
                )
            return
    asked = [] if assume_yes is None else [key for key in SEND_QUESTIONS
                                           if key not in (found or {})]
    sends = {key: ask_send(key, assume_yes) for key in asked}
    if found is None or update_customer or sends:
        if update_customer:
            config.save_managed_services(customer, sends, update_customer=True)
        else:
            config.save_managed_services(customer, sends)
        saved = [f"customer: {customer}"] if (found is None or update_customer) else []
        saved += [f"{key}: {'true' if value else 'false'}" for key, value in sends.items()]
        console.done(f"Saved {console.value('managed_services:')} with "
                     f"{', '.join(console.value(item) for item in saved)} to "
                     f"{console.value(path)}.")
