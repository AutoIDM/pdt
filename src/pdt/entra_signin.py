"""Microsoft Entra steps of a web deploy to a cloud other than Azure.

A web app on Google Cloud with `web.auth.provider: microsoft` signs visitors in
with accounts of one Microsoft Entra tenant, so its deploy registers an
application in that tenant. This module makes that registration through
Microsoft Graph. It reads a Graph token from the Azure CLI that pdt manages (the
`pdt az` command, which installs itself), so the person signs in to Microsoft on
this computer once, the way an Azure deploy does. It imports no provider module.

The tenant of a domain comes from Microsoft's public sign-in metadata, which
needs no sign-in, so a plan can name it.
"""

from __future__ import annotations

import base64
import binascii
import datetime
import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from pdt import console
from pdt.deploy import announce_install, script_ready
from pdt.deploy_common import fail
from pdt.utils.email_auth import can_prompt

GRAPH = "https://graph.microsoft.com/v1.0"
LOGIN = "https://login.microsoftonline.com"
# Personal Microsoft accounts (outlook.com, hotmail.com) sign in through this tenant.
CONSUMER_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"
REGISTRATION_TAG = "managed-by-pdt"
SECRET_NAME = "pdt"
SECRET_RENEW_DAYS = 30
GUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
AZURE_SCRIPT = Path(__file__).with_name("deploy_azure.py")
REGISTER_HINT = ("Your Microsoft account must be allowed to register applications in Microsoft "
                 "Entra: the role Application Developer allows it.")


def tenant_of(domain: str) -> str:
    """The ID of the Microsoft Entra tenant that holds `domain`, or "" when no tenant does."""
    url = f"{LOGIN}/{urllib.parse.quote(domain)}/v2.0/.well-known/openid-configuration"
    try:
        with urllib.request.urlopen(url, timeout=30) as answer:
            issuer = str(json.load(answer).get("issuer") or "")
    except urllib.error.HTTPError:
        return ""
    except (OSError, ValueError) as exc:
        fail(f"could not read the Microsoft tenant of {console.value(domain)} "
             f"({console.escape(str(exc))}); run the same command again")
    found = GUID.search(issuer)
    return found.group(0).lower() if found else ""


def az(*args: str, capture: bool = True) -> subprocess.CompletedProcess:
    """The Azure CLI that `pdt az` runs, with `args`."""
    announce_install(AZURE_SCRIPT)
    return subprocess.run(["uv", "run", "--project", str(Path.cwd()), "--script",
                           str(AZURE_SCRIPT), "az", *args],
                          capture_output=capture, text=True,
                          stdin=subprocess.DEVNULL if capture else None)


def graph_token(tenant: str, plan_only: bool) -> str:
    """A Microsoft Graph token for `tenant`, or for the tenant of the sign-in when `tenant` is
    "". With no sign-in, a deploy asks once and opens the browser; a plan installs nothing,
    signs in to nothing, and returns ""."""
    if plan_only and not script_ready(AZURE_SCRIPT):
        return ""
    chosen = ("--tenant", tenant) if tenant else ()
    read = ("account", "get-access-token", "--resource-type", "ms-graph", "--query",
            "accessToken", "--output", "tsv", *chosen)
    with console.waiting("checking: Microsoft sign-in", once=True):
        proc = az(*read)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    if plan_only:
        return ""
    login = ("login", "--allow-no-subscriptions", *chosen)
    where = f"Microsoft Entra tenant {console.value(tenant)}" if tenant else "Microsoft Entra"
    if not can_prompt(None):
        fail(f"no Microsoft sign-in for {where} on this computer; run "
             f"{console.value('pdt az ' + ' '.join(login))} before this command")
    console.warn(f"pdt needs a Microsoft sign-in for {where} on this computer.")
    try:
        answer = console.confirm("Sign in now (opens a browser)?")
    except EOFError:
        answer = False
    if not answer:
        fail("a Microsoft sign-in is required; run the same command again and answer y")
    if az(*login, capture=False).returncode != 0:
        fail(f"{console.value('pdt az login')} failed")
    proc = az(*read)
    if proc.returncode != 0 or not proc.stdout.strip():
        console.say(console.escape(proc.stderr.strip()))
        fail(f"{console.value('pdt az account get-access-token')} failed; fix the problem above "
             "and re-run")
    return proc.stdout.strip()


def token_tenant(token: str) -> str:
    """The tenant ID a Graph token was issued for."""
    payload = token.split(".")[1] if token.count(".") == 2 else ""
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, binascii.Error):
        return ""
    return str(claims.get("tid") or "").lower() if isinstance(claims, dict) else ""


def graph(token: str, method: str, path: str, body: dict | None = None) -> dict | None:
    """The answer of Microsoft Graph, or None when it answers 404. Any other failure stops
    the command with Graph's reason."""
    request = urllib.request.Request(
        GRAPH + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            text = answer.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        try:
            detail = str((json.loads(exc.read() or b"{}").get("error") or {}).get("message") or "")
        except ValueError:
            detail = ""
        call = f"{method} {path.split('?')[0]}"
        fail(f"Microsoft Graph refused {console.value(call)} (HTTP {console.value(exc.code)}"
             f"{': ' + console.escape(detail) if detail else ''})"
             + (f". {REGISTER_HINT}" if exc.code == 403 else ""))
    except OSError as exc:
        fail(f"Microsoft Graph did not answer ({console.escape(str(exc))}); run the same "
             "command again")
    return json.loads(text) if text else {}


def verified_domains(token: str) -> set[str]:
    answer = graph(token, "GET", "/organization?$select=verifiedDomains") or {}
    return {str(domain.get("name")).lower() for tenant in answer.get("value") or []
            for domain in tenant.get("verifiedDomains") or []}


def group_id(token: str, group: str) -> str:
    """The object ID of the security group with this email address, name, or object ID. The
    sign-in names only security groups (`groupMembershipClaims` SecurityGroup)."""
    if GUID.fullmatch(group):
        found = [graph(token, "GET", f"/groups/{group}?$select=id,securityEnabled")]
        found = [item for item in found if item]
    else:
        quoted = group.replace("'", "''")
        query = urllib.parse.quote(f"mail eq '{quoted}' or displayName eq '{quoted}'")
        found = (graph(token, "GET", f"/groups?$filter={query}&$select=id,securityEnabled")
                 or {}).get("value") or []
    if len(found) != 1:
        fail(f"web.auth.allowed_groups: {console.value(group)} names "
             f"{'no group' if not found else f'{console.value(len(found))} groups'} in the "
             "Microsoft Entra tenant; write the email address, the name, or the object ID of "
             "one group")
    if not found[0].get("securityEnabled"):
        fail(f"web.auth.allowed_groups: {console.value(group)} is not a security group, so the "
             "sign-in does not name its members; use a security group")
    return str(found[0]["id"]).lower()


def applications(token: str, name: str) -> list[dict]:
    """Every application named `name` that pdt registered."""
    quoted = urllib.parse.quote(f"displayName eq '{name}'")
    found = (graph(token, "GET", f"/applications?$filter={quoted}"
                                 "&$select=id,appId,displayName,tags,passwordCredentials")
             or {}).get("value") or []
    return [item for item in found if REGISTRATION_TAG in (item.get("tags") or [])]


def ensure_application(token: str, existing: dict | None, name: str, redirect_uri: str) -> dict:
    """Register the application, or update the one that exists, so that its ID token carries
    the visitor's security groups and the `acct` claim (0 for a member of the tenant, 1 for a
    guest). Returns it."""
    if existing is None:
        console.step(f"registering application {console.value(name)} in Microsoft Entra")
        existing = graph(token, "POST", "/applications",
                         {"displayName": name, "signInAudience": "AzureADMyOrg",
                          "tags": [REGISTRATION_TAG]}) or {}
    graph(token, "PATCH", f"/applications/{existing['id']}", {
        "tags": [REGISTRATION_TAG],
        "groupMembershipClaims": "SecurityGroup",
        "optionalClaims": {"idToken": [{"name": "acct", "essential": False}]},
        "web": {"redirectUris": [redirect_uri]}})
    if graph(token, "GET", f"/servicePrincipals(appId='{existing['appId']}')?$select=id") is None:
        graph(token, "POST", "/servicePrincipals", {"appId": existing["appId"]})
    return existing


def secret_usable(application: dict | None, key_id: str,
                  now: datetime.datetime | None = None) -> bool:
    """Whether the application's client secret `key_id` exists and lasts SECRET_RENEW_DAYS more."""
    soon = (now or datetime.datetime.now(datetime.timezone.utc)) + datetime.timedelta(
        days=SECRET_RENEW_DAYS)
    for credential in (application or {}).get("passwordCredentials") or []:
        if key_id and credential.get("keyId") == key_id:
            ends = datetime.datetime.fromisoformat(str(credential.get("endDateTime"))
                                                   .replace("Z", "+00:00"))
            return ends > soon
    return False


def add_secret(token: str, application: dict) -> tuple[str, str]:
    """A new client secret of the application, valid for Microsoft's default two years, as
    (its key ID, its value). The value is never shown again."""
    console.step(f"adding a client secret to application {console.value(application['displayName'])}")
    made = graph(token, "POST", f"/applications/{application['id']}/addPassword",
                 {"passwordCredential": {"displayName": SECRET_NAME}}) or {}
    return str(made["keyId"]), str(made["secretText"])


def remove_secrets(token: str, application: dict, keep: str) -> None:
    """Remove each client secret pdt added to the application, other than `keep`."""
    for credential in application.get("passwordCredentials") or []:
        if credential.get("displayName") == SECRET_NAME and credential.get("keyId") != keep:
            graph(token, "POST", f"/applications/{application['id']}/removePassword",
                  {"keyId": credential["keyId"]})


def delete_application(token: str, application: dict) -> None:
    console.step(f"deleting application {console.value(application['displayName'])} from "
                 "Microsoft Entra")
    graph(token, "DELETE", f"/applications/{application['id']}")
