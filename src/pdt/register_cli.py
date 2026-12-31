"""`pdt register`: connect this computer to AutoIDM managed services with a one-time code.

AutoIDM ties a code to the first public key that uses it. So pdt writes the key
as pending-<hash of the code>.key before it sends the code, and deletes that
file last: a retry after a crash or a lost answer sends the same key.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import socket
import subprocess
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pdt import __version__, config, console, managed_services
from pdt.utils import autoidm

# Full control for SYSTEM (the scheduled task) and Administrators, and read for {user}, the
# account that runs pdt register, so its terminals without Run as administrator can read the key.
FOLDER_SDDL = "O:BAD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FR;;;{user})"
SYSTEM_READ = "(A;OICI;FR;;;S-1-5-18)"
# What %ProgramData% gives a folder in it: every account can read and add files and folders, as an
# install of PowerShell does, and only an administrator can rename or replace registrations.
PDT_FOLDER_SDDL = ("O:BAD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICIIO;GA;;;CO)"
                   "(A;OICI;0x1200a9;;;BU)(A;CI;DCLCRPCR;;;BU)")
# SYSTEM, Administrators, and CREATOR OWNER, which Windows gives only to what an account adds.
ADMINISTRATORS = ("S-1-5-18", "S-1-5-32-544", "S-1-3-0")
# The rights that PDT_FOLDER_SDDL gives Users: on files, and on folders.
FILE_RIGHTS, FOLDER_RIGHTS = 0x1200a9, 0x1201bf
OBJECT_INHERIT = 2
FOLDER_ENV = "PDT_REGISTRATIONS_FOLDER"
SDDL_ENV = "PDT_REGISTRATIONS_SDDL"
# .NET calls only, not Get-Acl, Set-Acl, or New-Object: Windows PowerShell started under
# PowerShell 7 inherits its PSModulePath and cannot load the modules that hold those commands.
# .NET rewrites an access list, so this prints .NET's form of it both before and after it saves.
SET_FOLDER_SDDL = ("$ErrorActionPreference = 'Stop'; "
                   f"$folder = [IO.DirectoryInfo]$env:{FOLDER_ENV}; "
                   f"$sddl = $env:{SDDL_ENV}.Replace('{{user}}', "
                   "[Security.Principal.WindowsIdentity]::GetCurrent().User.Value)"
                   f".Replace('{SYSTEM_READ}', ''); "
                   "$acl = $folder.GetAccessControl(); "
                   "$acl.SetSecurityDescriptorSddlForm($sddl); "
                   "$acl.GetSecurityDescriptorSddlForm('Owner, Access'); "
                   "$folder.SetAccessControl($acl); "
                   "$folder.GetAccessControl().GetSecurityDescriptorSddlForm('Owner, Access')")

# One line for each entry of the access list: the account, Allow or Deny, the rights, and what
# inherits them.
SHOW_ACCESS = ("$ErrorActionPreference = 'Stop'; "
               f"$folder = [IO.DirectoryInfo]$env:{FOLDER_ENV}; "
               "foreach ($rule in $folder.GetAccessControl().GetAccessRules($true, $true, "
               "[Security.Principal.SecurityIdentifier])) { '{0} {1} {2} {3}' -f "
               "$rule.IdentityReference.Value, $rule.AccessControlType, "
               "[int]$rule.FileSystemRights, [int]$rule.InheritanceFlags }")


def windows_powershell() -> str:
    folder = ctypes.create_unicode_buffer(260)
    ctypes.WinDLL("kernel32").GetSystemDirectoryW(folder, len(folder))
    return str(Path(folder.value) / "WindowsPowerShell" / "v1.0" / "powershell.exe")


def make_folder(folder: Path) -> None:
    """Make `folder` and the pdt folder that holds it. On Windows, lock both, and delete each file
    in `folder` that an administrator does not own. A pdt folder that is already locked keeps its
    access list."""
    if os.name != "nt":
        folder.mkdir(parents=True, exist_ok=True)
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


def powershell(script: str, folder: Path, sddl: str = "") -> str:
    return subprocess.run([windows_powershell(), "-NoProfile", "-NonInteractive", "-Command",
                           script],
                          env={**os.environ, FOLDER_ENV: str(folder), SDDL_ENV: sddl},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          check=True).stdout


def locked(folder: Path) -> bool:
    """Whether an administrator owns `folder` and no other account has more rights than
    PDT_FOLDER_SDDL gives Users."""
    if not autoidm.owned_by_administrators(folder):
        return False
    for line in powershell(SHOW_ACCESS, folder).splitlines():
        account, kind, rights, inherit = line.split()
        allowed = FILE_RIGHTS if int(inherit) & OBJECT_INHERIT else FOLDER_RIGHTS
        if kind == "Allow" and account not in ADMINISTRATORS and int(rights) & ~allowed:
            return False
    return True


def restrict_folder(folder: Path, sddl: str) -> None:
    shown = powershell(SET_FOLDER_SDDL, folder, sddl).split()
    if len(shown) != 2:
        raise RuntimeError(f"PowerShell printed {' '.join(shown) or 'nothing'}, not the access "
                           "list pdt set and the one it read back")
    if shown[0] != shown[1]:
        raise RuntimeError(f"its owner and access list are {shown[1]}, not {shown[0]}")


def write_key(path: Path, key: Ed25519PrivateKey) -> None:
    config.write_text_atomically(path, autoidm.private_pem(key).decode(), newline="\n")


def register(code: str, api_url: str) -> int:
    folder = autoidm.folder()
    if os.name == "nt" and not ctypes.windll.shell32.IsUserAnAdmin():
        console.error(f"pdt register writes the key of this computer in {console.value(folder)}, "
                      "which only an administrator can do. Run it in a terminal opened with "
                      "Run as administrator.")
        return 1
    code = code.strip().upper()
    api_url = api_url.strip().rstrip("/")
    if not autoidm.encrypted(api_url):
        console.error(f"--api-url {console.value(api_url)} is not an https address. Use one that "
                      f"starts with {console.value('https://')}, so nobody on the network can "
                      "read the code.")
        return 1
    try:
        make_folder(folder)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
        console.error(f"pdt could not limit {console.value(folder)} to SYSTEM, "
                      f"Administrators, and your account, so it wrote no key: "
                      f"{console.escape(str(e))}")
        return 1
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
                pending.unlink()
            if e.code == "unknown_code":
                console.error(f"AutoIDM does not know the code {console.value(code)}, or it "
                              "expired. Ask AutoIDM for a new code.")
            elif e.code == "code_used":
                console.error(f"Another computer already used the code {console.value(code)}. "
                              "Ask AutoIDM for a new code.")
            elif not e.code and e.status in (403, 429, 502, 503, 504):
                console.error(f"{console.escape(str(e))}. Wait 5 minutes, then run this command "
                              "again.")
            else:
                console.error(console.escape(str(e)))
            return 1
        customer = answer["customer_id"]
        info, key_path = autoidm.files(customer)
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
                              f"{console.value(info)}. To register it again, delete "
                              f"{console.value(info)} and {console.value(key_path)}, then run "
                              "this command again with the same code.")
                save_customer(customer)
                return 1
        else:
            write_key(key_path, key)
            config.write_text_atomically(info, json.dumps({
                "installation_id": answer["installation_id"], "customer_id": customer,
                "api_url": api_url}) + "\n")
        console.done(f"Registered this computer to AutoIDM for {console.value(customer)} as "
                     f"{console.value(answer['installation_id'])}.")
        console.field("Saved in", str(info))
        save_customer(customer)
        pending.unlink()
    return 0


def save_customer(customer: str) -> None:
    try:
        path = config.find_project() / config.PROJECT_FILE
    except config.ConfigError:
        console.next_steps([("pdt.yml", f"add {console.value('managed_services:')} with "
                                        f"{console.value('customer: ' + customer)} to send the "
                                        "run history of a project to AutoIDM")])
        return
    found = config.load_yaml(path).get(managed_services.KEY)
    if found is None:
        config.save_managed_customer(customer)
        console.done(f"Saved {console.value('managed_services:')} with "
                     f"{console.value('customer: ' + customer)} to {console.value(path)}.")
    elif not isinstance(found, dict) or found.get("customer") != customer:
        console.warn(f"{console.value(path)} names another customer in "
                     f"{console.value('managed_services:')}, so this project does not send to "
                     f"AutoIDM for {console.value(customer)}.")
