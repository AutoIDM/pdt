#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.15"
# dependencies = [
#     "azure-cli==2.91.0",
#     "azure-identity==1.25.3",
#     "azure-storage-blob",
#     "adlfs",
#     "fsspec",
#     "duckdb==1.5.5",
#     "pyyaml",
#     "rich",
#     "python-dotenv",
#     "backoff",
# ]
#
# [tool.uv]
# prerelease = "allow"
# ///
"""Deploy an app to Azure.

Shared login, subscription, resource group, Key Vault, price, and cost code
lives here. The job itself, a scheduled Container Apps Job, is in
deploy_azure_container_apps.py. A web app, a Container App behind built-in
authentication, is in deploy_azure_web.py.

The Azure CLI is a Python package, so the script header installs it and
`az` runs it inside this process. A new `python -m azure.cli` process for
each call cost 2 to 4 seconds on Windows, and a deploy makes dozens of
calls. Only the browser login and `pdt az` start a process, because
they stream to the terminal. No system install is
needed. Login state lives in ~/.azure either way. azure-cli pins a few of
its own dependencies to pre-release versions, so the header allows
pre-releases; without that, uv before 0.12 refuses to resolve it.
The script headers stop below Python 3.15, because azure-cli needs pymsalruntime
on macOS and Windows, and pymsalruntime has no Python 3.15 wheels.

Audit logs (deploy_common.AUDIT_NAME) go to Log Analytics workspace pdt-audit in
the data store's group pdt-data, which destroy keeps, so they outlive the last
app as the data store does: the project group and pdt-shared, whose workspace
pdt-logs holds the jobs' output, both go with the last app. Diagnostic settings
named pdt-audit send it the Key Vault's audit log (each read of a secret), the
read, write, and delete logs of the data store's blobs, and the subscription's
Activity Log (each change, which Azure itself keeps only 90 days). A sign-in to
a web app is in the Microsoft Entra sign-in log of its application already.

Every app owns one tagged Key Vault secret holding its env vars as one
json blob, exposed to the job as PDT_ENV_JSON. Secret values are sent to
Azure through a protected temporary file, never on the command line.

The data store is storage account pdtdata<suffix> in its own resource
group pdt-data, so it survives destroy of resource group pdt. Blob
containers carry no ARM tags, so the container holds STORE_TAGS as
metadata instead, with underscores in the keys because metadata keys
must be C# identifiers. RBAC scope stops at the container, so store_condition
adds an attribute-based access control condition that holds the job
inside its own <app>/ folder.

A shared resource (the project's ACR, and the Container Apps environment in
deploy_azure_container_apps.py) has a set of users, and destroy may delete
it only while that set is empty and nobody can join it. Each deployed app
holds a CanNotDelete management lock on the resource, so Azure refuses the
delete while any other app is deployed: the check and the delete are one
operation on Azure's side. `delete_unless_locked` turns that refusal into
"kept", not a failure. Right before each delete, destroy also re-reads the
users (`destroy_group`), which covers a deploy from an older pdt that takes
no lock.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import importlib.util
import io
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

if "pdt" not in sys.modules:
    _package = Path(__file__).resolve().parent
    _spec = importlib.util.spec_from_file_location("pdt", _package / "__init__.py",
                                                   submodule_search_locations=[str(_package)])
    sys.modules["pdt"] = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(sys.modules["pdt"])
from pdt import config, console, storage_cli
from pdt.deploy_common import (
    AUDIT_NAME, AUDIT_RETENTION_DAYS, STORE_TAGS, CostEstimate, FatalAPIError, RetriableAPIError,
    audit_kept_line, cached_price, data_store_kept_line, everything_hint, fail, fetch_json,
    run_main, secret_contents, store_delete_line, store_kept_line, store_plan_lines, store_suffix)
from pdt.utils.email_auth import can_prompt
from pdt.utils.storage import Store

AZ = [sys.executable, "-m", "azure.cli"]
COMMON_PROVIDERS = ("Microsoft.KeyVault", "Microsoft.ManagedIdentity")
PLACEHOLDER_SUBSCRIPTION = "00000000-0000-0000-0000-000000000000"
# A subscription allows a fixed number of Container Apps environments, so
# every pdt project in a subscription shares one per region, kept in a
# resource group of its own that outlives any one project.
SHARED_GROUP = "pdt-shared"
ENVIRONMENT_TYPE = "Microsoft.App/managedEnvironments"
PRICES_API = "https://prices.azure.com/api/retail/prices"
# The Retail Prices API rounds a converted price to four decimals, so a
# per-second price such as Container Apps vCPU becomes 0 in GBP. Prices stay
# in USD, and this meter (M416ms v2 in UK South, about 124 USD an hour),
# priced in both currencies, gives Azure's own exchange rate.
RATE_METER = "0238d90b-dcb1-5d36-a997-0b1612e97041"
ASSUMED_RUN_MINUTES = 5.0
RECENT_RUNS = 3
STORE_GROUP = "pdt-data"
STORE_ROLE = "Storage Blob Data Contributor"
SECRET_ROLE = "Key Vault Secrets Officer"
# Built-in role ids, the same in every subscription. A role name makes `az role
# assignment list` look the role up, and an assignee makes it ask Microsoft Graph who
# that is, about 2 seconds a check; an id and an object id make it one ARM request.
ROLE_IDS = {
    "AcrPull": "7f951dda-4ed3-4680-a7ca-43fe172d538d",
    "Key Vault Secrets Officer": "b86a8fe4-44ce-4948-aee5-eccb2c155cd7",
    "Key Vault Secrets User": "4633458b-17de-408a-b874-0445c86b69e6",
    "Storage Blob Data Contributor": "ba92f5b4-2d11-453d-a403-e96b0029c9fe",
}
STORE_TAG_ARGS = tuple(f"{key}={value}" for key, value in STORE_TAGS.items())
STORE_METADATA_ARGS = tuple(
    f"{key.replace('-', '_')}={value}" for key, value in STORE_TAGS.items())
BLOB_ACTION = "Microsoft.Storage/storageAccounts/blobServices/containers/blobs"
# "A condition can be up to 8 KB long":
# https://learn.microsoft.com/en-us/azure/role-based-access-control/conditions-faq
CONDITION_LIMIT = 8 * 1024
MANAGEMENT_API = "https://management.azure.com"
# The CLI has no suspend or resume for a job; the resource manager API does,
# from this api-version on, and it is what reports properties.runningState.
JOBS_API_VERSION = "2026-07-01"
API_VERSIONS = {
    "Microsoft.App": JOBS_API_VERSION,
    "Microsoft.Authorization": "2016-09-01",
    "Microsoft.ContainerRegistry": "2025-04-01",
    # Diagnostic settings: the first version with category groups, and the one the CLI uses.
    "Microsoft.Insights": "2021-05-01-preview",
    "Microsoft.KeyVault": "2025-05-01",
    "Microsoft.ManagedIdentity": "2023-01-31",
    "Microsoft.OperationalInsights": "2025-02-01",
    "Microsoft.Resources": "2024-11-01",
    "Microsoft.Storage": "2025-08-01",
}
VAULT_RESOURCE = "https://vault.azure.net"
STORAGE_RESOURCE = "https://storage.azure.com"
VAULT_API_VERSION = "7.4"
VAULT_PURGES = 5
VAULT_PURGE_POLLS = 12
VAULT_PURGE_POLL_SECONDS = 5


def az(*args: str) -> subprocess.CompletedProcess:
    """Run one Azure CLI command in this process and return what it printed."""
    from azure.cli.core import get_default_cli
    from knack.log import cli_logger_names
    loggers = [logging.getLogger(name) for name in ("", *cli_logger_names)]
    before = [list(logger.handlers) for logger in loggers]
    out, err = io.StringIO(), io.StringIO()
    saved = sys.stdin, sys.stderr
    sys.stdin, sys.stderr = io.StringIO(), err
    # The CLI turns Ctrl+C into exit code 1, or into success while it streams a cloud
    # build's log, so the handler records it. Only the main thread can set a handler, and
    # only the main thread gets the KeyboardInterrupt.
    interrupted = []
    on_main = threading.current_thread() is threading.main_thread()

    def interrupt(signum, frame):
        interrupted.append(signum)
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGINT, interrupt) if on_main else None
    try:
        try:
            code = get_default_cli().invoke(list(args), out_file=out)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        if interrupted:
            raise KeyboardInterrupt
    finally:
        if on_main:
            signal.signal(signal.SIGINT, previous)
        sys.stdin, sys.stderr = saved
        # The CLI adds its log handlers once, on sys.stderr as it is then.
        # Removing them makes the next call write its errors to its own buffer.
        for logger, handlers in zip(loggers, before):
            for handler in logger.handlers[:]:
                if handler not in handlers:
                    logger.removeHandler(handler)
    return subprocess.CompletedProcess(args, code, out.getvalue(), err.getvalue())


def run_quiet(*args: str, retry_access: bool = False, retry_internal: bool = False,
              hints: dict[str, str] | None = None, slow: str = "") -> str:
    waits = (10, 20, 40, 0) if retry_access or retry_internal else (0,)
    command = "pdt az " + " ".join(args[:4])
    with console.wait_on(console.value(command), "done", slow, result=False) as wait:
        for seconds in waits:
            proc = az(*args)
            if proc.returncode == 0:
                return proc.stdout
            output = proc.stderr.lower()
            access_error = retry_access and any(text in output for text in (
                "unable to fetch secret", "forbidden", "authorizationfailed",
                "does not have authorization",
            ))
            internal_error = retry_internal and "internalservererror" in output
            retried = seconds != 0 and (access_error or internal_error)
            if proc.stderr.strip():
                console.say(console.escape(proc.stderr.strip()), stderr=retried)
            if not retried:
                break
            wait.now("Azure returned an access error" if access_error
                     else "Azure returned InternalServerError")
            time.sleep(seconds)
        for text, hint in (hints or {}).items():
            if text.lower() in output:
                console.say(console.escape(hint))
        fail(f"{console.value(command)} failed; fix the problem above and re-run")


LOCK_NAME = re.compile(r"Microsoft\.Authorization/locks/([^'\s,]+)", re.IGNORECASE)


def delete_unless_locked(*args: str, slow: str = "") -> str:
    """Run an az delete. Return the lock names that refused it, or "" on success."""
    with console.wait_on("", "", slow):
        proc = az(*args)
    if proc.returncode == 0:
        return ""
    if "scopelocked" in proc.stderr.lower() or LOCK_NAME.search(proc.stderr):
        return ", ".join(sorted(set(LOCK_NAME.findall(proc.stderr)))) or "a lock"
    if proc.stderr.strip():
        console.say(console.escape(proc.stderr.strip()))
    command = "pdt az " + " ".join(args[:4])
    fail(f"{console.value(command)} failed; fix the problem above and re-run")


STALLED_CONNECT_SECONDS = 0.5
CONNECT_TRIES = 4


def connect_retrying_stalls(address, timeout, source_address=None) -> socket.socket:
    for _ in range(CONNECT_TRIES - 1):
        try:
            sock = socket.create_connection(address, STALLED_CONNECT_SECONDS, source_address)
        except TimeoutError:
            continue
        sock.settimeout(timeout)
        return sock
    return socket.create_connection(address, timeout, source_address)


class QuickConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = connect_retrying_stalls


class QuickHTTPS(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(QuickConnection, req, context=self._context)


READ_OPENER = urllib.request.build_opener(QuickHTTPS)


class ReadError(Exception):
    def __init__(self, az_command: tuple[str, ...], message: str):
        super().__init__(message)
        self.az_command = az_command


def arm_url(path: str) -> str:
    providers = re.findall(r"/providers/([^/]+)", path)
    version = API_VERSIONS[providers[-1] if providers else "Microsoft.Resources"]
    return f"{MANAGEMENT_API}{path}?api-version={version}"


def arm_get(token: str, url: str, az_command: tuple[str, ...],
            missing: tuple[int, ...] = (404,)) -> dict | None:
    return read_json(urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"}),
                     az_command, missing)


def read_json(request: urllib.request.Request, az_command: tuple[str, ...],
              missing: tuple[int, ...] = (404,)) -> dict | None:
    """The JSON answer to `request`, or None when its status is in `missing`. Raises ReadError,
    which names `az_command`, the command that reads the same thing."""
    try:
        return fetch_json(request, timeout=30, open_url=READ_OPENER.open)
    except (FatalAPIError, RetriableAPIError) as exc:
        if exc.response.status in missing:
            return None
        raise ReadError(az_command, az_error_line(exc.response)) from exc
    except OSError as exc:
        raise ReadError(az_command, f"ERROR: {exc}") from exc


def arm_list(token: str, url: str, az_command: tuple[str, ...],
             missing: tuple[int, ...] = (404,)) -> list | None:
    items = []
    while url:
        page = arm_get(token, url, az_command, missing)
        if page is None:
            return None
        items += page.get("value") or []
        url = page.get("nextLink")
    return items


def az_error_line(response) -> str:
    try:
        error = json.loads(response.read()).get("error") or {}
    except (OSError, ValueError, AttributeError):
        error = {}
    if not error.get("message"):
        return f"ERROR: {response.status} {response.reason}"
    return f"ERROR: ({error.get('code')}) {error['message']}"


def az_json(*args: str):
    proc = az(*args, "--output", "json")
    if proc.returncode != 0:
        return None
    return json.loads(proc.stdout or "null")


def az_tsv(*args: str) -> str:
    return run_quiet(*args, "--output", "tsv").strip()


def clean_name(value: str, limit: int = 32) -> str:
    name = re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")
    if len(name) <= limit:
        return name
    suffix = hashlib.sha256(name.encode()).hexdigest()[:7]
    return f"{name[:limit - 8].rstrip('-')}-{suffix}"


@dataclass(frozen=True)
class Environment:
    """The Container Apps environment a job runs in.

    `managed` means pdt created it and may delete it. A user-supplied one is
    only used: never created, tagged, checked for the tag, or deleted.
    """

    resource_group: str
    name: str
    managed: bool

    def resource_id(self, subscription: str) -> str:
        return (f"/subscriptions/{subscription}/resourceGroups/{self.resource_group}"
                f"/providers/{ENVIRONMENT_TYPE}/{self.name}")

    def __str__(self) -> str:
        return f"{self.resource_group}/{self.name}"


def parse_environment(value: str, region: str) -> Environment:
    if not value:
        return Environment(SHARED_GROUP, f"pdt-{region}", True)
    group, _, name = value.partition("/")
    return Environment(group, name, False)


def azure_settings(app: dict) -> dict:
    platform = app["platform"]
    subscription = str(
        platform.get("subscription")
        or os.environ.get("PDT_AZURE_SUBSCRIPTION") or "")
    region = str(
        platform.get("region") or os.environ.get("PDT_AZURE_REGION")
        or "eastus")
    resource_group = str(
        platform.get("resource_group")
        or os.environ.get("PDT_AZURE_RESOURCE_GROUP") or "pdt")
    return {
        "subscription": subscription,
        "region": region,
        "resource_group": resource_group,
        "environment": parse_environment(str(
            platform.get("environment")
            or os.environ.get("PDT_AZURE_CONTAINER_APPS_ENVIRONMENT") or ""), region),
        "identity": str(
            os.environ.get("PDT_AZURE_MANAGED_IDENTITY")
            or "pdt-runner"),
        # Log Analytics workspace names must be 4 to 63 characters, so this
        # default cannot be the bare "pdt" the other shared names start from.
        "workspace": str(
            os.environ.get("PDT_AZURE_LOG_WORKSPACE")
            or "pdt-logs"),
        **shared_names(subscription, resource_group),
    }


def shared_names(subscription: str, resource_group: str) -> dict[str, str]:
    # Storage, registry, vault, and Function App names are global, and the
    # resources live in one resource group, so two projects in one
    # subscription need different names.
    seed = f"{subscription}/{resource_group}" if subscription else resource_group
    suffix = hashlib.sha256(seed.encode()).hexdigest()[:10]
    return {
        "suffix": suffix,
        "registry": str(
            os.environ.get("PDT_AZURE_CONTAINER_REGISTRY")
            or f"pdt{suffix}")[:50].replace("-", ""),
        "storage": str(
            os.environ.get("PDT_AZURE_STORAGE_ACCOUNT")
            or f"pdt{suffix}")[:24].replace("-", ""),
        "vault": str(
            os.environ.get("PDT_AZURE_KEY_VAULT")
            or f"pdt-{suffix}")[:24].strip("-"),
    }


def preflight(app: dict, settings: dict) -> dict:
    requested = settings["subscription"]
    if requested == PLACEHOLDER_SUBSCRIPTION:
        requested = ""
    can_ask = can_prompt(None)
    with console.waiting("checking: Azure sign-in", once=True):
        account = az_json("account", "show")
    if not account:
        if not can_ask:
            login_command = "az login --service-principal -u <id> -p <secret> --tenant <tenant>"
            fail(f"no Azure sign-in on this computer; run `{console.value(login_command)}` "
                 "before this command")
        console.warn("You are not logged in to Azure yet.")
        try:
            answer = console.confirm("Log in now (opens a browser)?")
        except EOFError:
            answer = False
        if not answer:
            fail("Azure login is required; run the same command again and answer y")
        login(requested)
        account = az_json("account", "show")
        if not account:
            fail("Azure login failed")
    if requested and requested not in (account.get("id"), account.get("name")):
        account = choose_subscription(app, requested, can_ask)
        if config.unsaved() is not None:
            fail(f"the Azure CLI uses another subscription, and a plan does not change it; run "
                 f"`{console.value('pdt az account set --subscription ' + account['id'])}`, "
                 "then run the plan again")
        run_quiet("account", "set", "--subscription", account["id"])
    problem = subscription_problem(account)
    if problem:
        fail(console.escape(problem))
    if not requested and can_ask:
        save_subscription(app, account)
    settings["subscription"] = str(account["id"])
    settings["tenant"] = str(account.get("tenantId") or "")
    # A first deploy learns the subscription here, and its names must match
    # every later deploy that reads the saved one.
    settings.update(shared_names(settings["subscription"], settings["resource_group"]))
    user = account.get("user") or {}
    is_user = str(user.get("type", "")).lower() == "user"
    with console.waiting("checking: Azure sign-in", once=True):
        settings["token"] = access_token()
    deployer_id = (os.environ.get("PDT_AZURE_DEPLOYER_OBJECT_ID", "").strip()
                   or object_id_from_token(settings["token"]))
    if not deployer_id:
        fail("cannot determine the signed-in Azure principal; set "
             f"{console.value('PDT_AZURE_DEPLOYER_OBJECT_ID')}")
    settings["deployer_object_id"] = deployer_id
    settings["deployer_principal_type"] = "User" if is_user else "ServicePrincipal"
    return settings


# `az account show` reports the billing state. Azure rejects every write to a
# subscription that is not Enabled or PastDue, so deploy stops here instead of
# after the plan, at the first `az group create`.
WRITABLE_SUBSCRIPTION_STATES = ("enabled", "pastdue")
SUBSCRIPTIONS_URL = "https://portal.azure.com/#view/Microsoft_Azure_Billing/SubscriptionsBladeV2"


# `az login --allow-no-subscriptions` lists each directory with no subscription as an
# account whose id is the tenant id. Azure bills no resource to it.
def tenant_level(account: dict) -> bool:
    return (account.get("id") == account.get("tenantId")
            or account.get("name") == "N/A(tenant level account)")


def subscription_problem(account: dict) -> str:
    if tenant_level(account):
        return (f"{account.get('id')} is an Azure tenant (directory) id, not a subscription id. "
                f"Create a subscription at {SUBSCRIPTIONS_URL}, or set platform.subscription in "
                f"{config.PROJECT_FILE} to a subscription id.")
    state = str(account.get("state") or "")
    if not state or state.lower() in WRITABLE_SUBSCRIPTION_STATES:
        return ""
    return (f"Azure subscription {account.get('name')} ({account.get('id')}) is "
            f"{state}, so Azure rejects every change to it. Re-enable it at "
            f"{SUBSCRIPTIONS_URL}, or set platform.subscription in "
            f"{config.PROJECT_FILE} to another subscription id.")


def token_claims(token: str) -> dict:
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(payload))
    except ValueError:
        return {}


def object_id_from_token(token: str) -> str:
    return str(token_claims(token).get("oid") or "")


class HeldToken:
    def __init__(self, token: str):
        self.token = token

    def get_token(self, *scopes, **kwargs):
        from azure.core.credentials import AccessToken
        return AccessToken(self.token, int(token_claims(self.token).get("exp") or 0))


def access_token(resource: str = "") -> str:
    scope = ("--resource", resource) if resource else ()
    return az_tsv("account", "get-access-token", *scope, "--query", "accessToken")


def save_subscription(app: dict, sub: dict) -> None:
    config.save_platform_key(app, "subscription", sub["id"])


def choose_subscription(app: dict, requested: str, can_ask: bool) -> dict:
    available = [sub for sub in az_json("account", "list", "--all") or []
                 if not tenant_level(sub)]
    if not available:
        fail("your Azure account has no subscription yet; create one at "
             f"{console.value(SUBSCRIPTIONS_URL)}")
    for sub in available:
        if requested in (sub.get("id"), sub.get("name")):
            return sub
    if os.environ.get(config.DEPLOYED_PLATFORM_ENV):
        console.error(f"{console.value(app['name'])} is deployed to Azure subscription "
                      f"{console.value(requested)}. This Azure login cannot use it.")
        console.next_steps([("pdt az login", "log in with an account that can use it"),
                            (f"pdt destroy {app['name']}", "")])
        raise SystemExit(1)
    console.warn(f"platform.subscription {console.value(repr(requested))} in "
                 f"{console.value('pdt.yml')} is not one of your subscriptions.")
    if not can_ask:
        fail(f"no Azure subscription selected; set {console.value('platform.subscription')} in "
             f"{console.value('pdt.yml')}, or set {console.value('PDT_AZURE_SUBSCRIPTION')}, "
             "to a subscription id this login can use")
    console.heading("Your Azure subscriptions:")
    numbered = True
    try:
        if console.can_menu():
            answer = str(console.choose_one(
                [str(sub.get("name")) for sub in available] + ["Another subscription"],
                details=[str(sub.get("id")) for sub in available] + [""]) + 1)
            if answer == str(len(available) + 1):
                numbered = False
                answer = console.read("Type the id of the subscription: ")
        else:
            for index, sub in enumerate(available, 1):
                console.choice(index, str(sub.get("name")), str(sub.get("id")))
            answer = console.read(
                f"Deploy to which one? [1-{len(available)}, or a subscription id] ")
    except EOFError:
        answer = ""
    typed = [sub for sub in available if answer in (sub.get("id"), sub.get("name"))]
    if numbered and answer.isdigit() and 1 <= int(answer) <= len(available):
        sub = available[int(answer) - 1]
    elif typed:
        sub = typed[0]
    elif not numbered:
        fail("no Azure subscription selected; type one of the subscription ids")
    else:
        fail("no Azure subscription selected; type a number from the list or one of the subscription ids")
    save_subscription(app, sub)
    return sub


def login(requested: str) -> None:
    console.status("Opening your browser for the Azure login...")
    with console.waiting("waiting: Azure login in the browser"):
        proc = subprocess.run([*AZ, "login"], capture_output=True, text=True)
    if proc.returncode == 0:
        return
    output = proc.stdout + proc.stderr
    if "No subscriptions found" not in output:
        console.say(console.escape(output.strip()))
        fail(f"{console.value('pdt az login')} failed; fix the problem above and re-run")
    user = re.search(r"No subscriptions found for (\S+)\.", output)
    who = user.group(1) if user else "your Azure account"
    console.warn(f"The login worked, but {console.value(who)} has no Azure subscription.")
    console.say("Azure bills every resource to a subscription, so deploy cannot continue without one.")
    console.bullet(f"1. Create one at {console.value(SUBSCRIPTIONS_URL)}")
    console.bullet("(an Azure free account also works: "
                   f"{console.value('https://azure.microsoft.com/free')}).", indent=5)
    console.bullet(f"2. Put its Subscription ID in {console.value('platform.subscription')} in "
                   f"{console.value('pdt.yml')}.")
    console.bullet("3. Run the same command again.")
    if requested in output:
        console.note(f"{console.value(requested)} in {console.value('pdt.yml')} is your tenant "
                     "(directory) id, not a subscription id.")
    raise SystemExit(1)


def relogin(requested: str) -> int:
    console.status("Clearing the cached Azure login on this computer...")
    az("account", "clear")
    console.say("Choose a different account in the browser to sign in as someone else.")
    login(requested)
    account = az_json("account", "show")
    if not account:
        fail("Azure login failed")
    user = (account.get("user") or {}).get("name") or "unknown"
    console.done(f"Signed in as {console.value(user)}")
    console.field("Subscription", f"{account.get('name')} ({account.get('id')})")
    return 0


def resource_id(settings: dict[str, str], provider: str, kind: str, name: str) -> str:
    return (f"/subscriptions/{settings['subscription']}/resourceGroups/"
            f"{settings['resource_group']}/providers/{provider}/{kind}/{name}")


def portal_url(settings: dict, page: str) -> str:
    """`page` in the Azure portal's directory for the subscription's tenant, so the portal
    opens it without asking which account to use."""
    return f"https://portal.azure.com/#@{settings['tenant']}/{page}"


def secret_name(app_name: str) -> str:
    return clean_name(f"pdt-{app_name}-env", 127)


def secret_scope(settings: dict[str, str], sid: str) -> str:
    return resource_id(settings, "Microsoft.KeyVault", "vaults", settings["vault"]) + f"/secrets/{sid}"


def set_key_vault_secret(vault: str, name: str, payload: str, app_name: str) -> str:
    fd, filename = tempfile.mkstemp(prefix="pdt-secret-")
    try:
        os.chmod(filename, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(payload)
        return run_quiet(
            "keyvault", "secret", "set", "--vault-name", vault, "--name", name,
            "--file", filename, "--encoding", "utf-8", "--tags",
            "managed-by=pdt", f"pdt-app={app_name}",
            "--query", "id", "--output", "tsv", retry_access=True).strip()
    finally:
        Path(filename).unlink(missing_ok=True)


READ_ROLES: dict[tuple[str, str, str], list[dict]] = {}
ROLES_API_VERSION = "2022-04-01"


def read_roles(token: str, wanted: list[tuple[str, str, str]]) -> None:
    """Read the role assignments of each (scope, principal id, role) in `wanted` at the same
    time over ARM, as `az role assignment list` reads one: the assignments at the scope, of
    that principal and role. A read that fails is left to `role_assignments`."""
    def read(key: tuple[str, str, str]) -> list[dict] | None:
        scope, principal_id, role = key
        try:
            found = arm_list(token, f"{MANAGEMENT_API}{scope}/providers/Microsoft.Authorization/"
                             f"roleAssignments?$filter=atScope()&api-version={ROLES_API_VERSION}",
                             ("role", "assignment", "list"))
        except ReadError:
            return None
        return [{"id": item["id"], "name": item["name"], **item["properties"]}
                for item in found or []
                if item["properties"]["scope"].lower() == scope.lower()
                and item["properties"]["principalId"] == principal_id
                and item["properties"]["roleDefinitionId"].endswith(f"/{ROLE_IDS[role]}")]

    with ThreadPoolExecutor(max(len(wanted), 1)) as pool:
        for key, found in zip(wanted, pool.map(read, wanted)):
            if found is not None:
                READ_ROLES[key] = found


def role_assignments(scope: str, principal_id: str, role: str) -> list[dict]:
    held = READ_ROLES.pop((scope, principal_id, role), None)
    if held is not None:
        return held
    return az_json(
        "role", "assignment", "list", "--assignee-object-id", principal_id,
        "--role", ROLE_IDS[role], "--scope", scope,
        "--fill-role-definition-name", "false", "--fill-principal-name", "false") or []


def assign_role(scope: str, principal_id: str, role: str,
                principal_type: str = "ServicePrincipal", condition: str = "") -> None:
    existing = role_assignments(scope, principal_id, role)
    if existing and (existing[0].get("condition") or "") == condition:
        return
    if existing and condition:
        # An update keeps the assignment, so the principal has access the whole time.
        run_quiet("role", "assignment", "update", "--role-assignment", json.dumps(
            {**existing[0], "condition": condition, "conditionVersion": "2.0"}))
        return
    if existing:
        run_quiet("role", "assignment", "delete", "--ids", existing[0]["id"])
    args = ["role", "assignment", "create", "--assignee-object-id", principal_id,
            "--assignee-principal-type", principal_type, "--role", ROLE_IDS[role],
            "--scope", scope]
    if condition:
        args += ["--condition", condition, "--condition-version", "2.0"]
    run_quiet(*args)


def revoke_role(scope: str, principal_id: str, role: str) -> None:
    existing = role_assignments(scope, principal_id, role)
    if not existing:
        return
    run_quiet("role", "assignment", "delete", "--ids", existing[0]["id"])


def retail_price(region: str, service: str, meter: str, sku: str,
                 product: str = "", currency: str = "USD") -> tuple[float, str]:
    query = (f"serviceName eq '{service}' and armRegionName eq '{region}' "
             f"and meterName eq '{meter}' and skuName eq '{sku}' "
             f"and type eq 'Consumption'")
    if product:
        query += f" and productName eq '{product}'"
    url = f"{PRICES_API}?currencyCode='{currency}'&$filter={urllib.parse.quote(query)}"

    def read() -> list:
        items = fetch_json(url, timeout=30).get("Items") or []
        items = [i for i in items if i.get("retailPrice")
                 and i.get("currencyCode", currency) == currency]
        if not items:
            raise LookupError(f"no {meter!r} {currency} price for {service} in region {region}")
        return [float(items[0]["retailPrice"]), items[0].get("unitOfMeasure", "")]

    price, unit = cached_price("azure", region, currency, query, read,
                               "reading: prices from the Azure Retail Prices API")
    return price, unit


def exchange_rate(currency: str) -> float:
    """What one USD costs in `currency`, at the rate Azure prices with."""
    if currency == "USD":
        return 1.0
    meter = f"meterId eq '{RATE_METER}' and type eq 'Consumption'"
    query = urllib.parse.quote(meter)

    def read() -> float:
        prices = []
        for code in ("USD", currency):
            items = fetch_json(f"{PRICES_API}?currencyCode='{code}'&$filter={query}",
                               timeout=30).get("Items") or []
            if not items or not items[0].get("retailPrice"):
                raise LookupError(f"no {code} price for the exchange-rate meter {RATE_METER}")
            prices.append(float(items[0]["retailPrice"]))
        return prices[1] / prices[0]

    return cached_price("azure", "", currency, meter, read,
                        "reading: prices from the Azure Retail Prices API")


def owned_by(resource: dict | None, app_name: str) -> bool:
    tags = (resource or {}).get("tags") or {}
    return (tags.get("managed-by"), tags.get("pdt-app")) == ("pdt", app_name)


def managed_by_pdt(resource: dict | None) -> bool:
    return ((resource or {}).get("tags") or {}).get("managed-by") == "pdt"


def require_managed(resource: dict | None, label: str) -> None:
    if resource is not None and not managed_by_pdt(resource):
        fail(f"{label} exists but is not managed by PDT")


SHARED_TYPES = {
    "microsoft.storage/storageaccounts": ("Storage account", "storage"),
    "microsoft.keyvault/vaults": ("Key Vault", "vault"),
    "microsoft.containerregistry/registries": ("Container Registry", "registry"),
}


def check_shared_names(settings: dict[str, str], group_resources: list | None) -> None:
    for resource in group_resources or []:
        shared = SHARED_TYPES.get(str(resource.get("type", "")).lower())
        if shared is None or not managed_by_pdt(resource):
            continue
        label, key = shared
        if resource.get("name") != settings[key]:
            delete_command = f"pdt az resource delete --ids {resource.get('id')}"
            fail(f"an earlier deploy created the {label} {console.value(resource['name'])} in "
                 "Azure. "
                 f"This deploy would create a second one, {console.value(settings[key])}, and "
                 f"leave the first one unused. This happens when the subscription or the "
                 f"resource group in {console.value(config.PROJECT_FILE)} changed after that "
                 f"deploy.\n"
                 f"If other apps still use {console.value(resource['name'])}, put the earlier "
                 f"subscription and resource group back in "
                 f"{console.value(config.PROJECT_FILE)}.\n"
                 f"If nothing uses it, remove it and deploy again:\n"
                 f"  {console.value(delete_command)}")


PROFILE_TYPES = {"job": "microsoft.app/jobs", "web": "microsoft.app/containerapps"}


def refuse_profile_change(group_resources: list | None, name: str, profile: str) -> None:
    """Stop when the app is deployed under its other profile: neither profile's deploy or
    destroy removes the other's resources."""
    other = "job" if profile == "web" else "web"
    if any(str(item.get("type")).lower() == PROFILE_TYPES[other] and owned_by(item, name)
           for item in group_resources or []):
        fail(f"{console.value(name)} is still deployed from when it was a {console.value(other)} "
             f"app; set app_profile: {console.value(other)} and run "
             f"{console.value(f'pdt destroy {name}')}, then set app_profile: "
             f"{console.value(profile)} and run {console.value(f'pdt deploy {name}')} again")


SECRET_MISSING_OR_NOT_GRANTED = (403, 404)


def secret_reads(settings: dict[str, str], vault_token: str, app_name: str,
                 wanted: bool) -> tuple[dict | None, dict | None, list]:
    vault = arm_get(settings["token"], arm_url(resource_id(
        settings, "Microsoft.KeyVault", "vaults", settings["vault"])),
        ("keyvault", "show", "--name", settings["vault"]))
    if vault is None or not wanted:
        return vault, None, []
    sid = secret_name(app_name)
    url = f"https://{settings['vault']}.vault.azure.net/secrets/{sid}"
    current = arm_get(vault_token, f"{url}?api-version={VAULT_API_VERSION}",
                      ("keyvault", "secret", "show", "--vault-name", settings["vault"]),
                      missing=SECRET_MISSING_OR_NOT_GRANTED)
    if current is None:
        return vault, None, []
    if owned_by(current, app_name):
        return vault, current, [current]
    return vault, current, secret_versions(settings, vault_token, sid)


def secret_versions(settings: dict[str, str], vault_token: str, sid: str) -> list:
    """Each version's tags. A read of the value fails while the latest version is disabled."""
    url = f"https://{settings['vault']}.vault.azure.net/secrets/{sid}/versions"
    return arm_list(vault_token, f"{url}?api-version={VAULT_API_VERSION}",
                    ("keyvault", "secret", "list-versions", "--vault-name", settings["vault"]),
                    missing=SECRET_MISSING_OR_NOT_GRANTED) or []


def secret_owned(settings: dict[str, str], vault_token: str, sid: str, app_name: str) -> bool:
    """Whether the secret belongs to `app_name`, checking the latest version before listing all."""
    vault = arm_get(settings["token"], arm_url(resource_id(
        settings, "Microsoft.KeyVault", "vaults", settings["vault"])),
        ("keyvault", "show", "--name", settings["vault"]))
    if vault is None:
        return False
    url = f"https://{settings['vault']}.vault.azure.net/secrets/{sid}"
    current = arm_get(vault_token, f"{url}?api-version={VAULT_API_VERSION}",
                      ("keyvault", "secret", "show", "--vault-name", settings["vault"]),
                      missing=SECRET_MISSING_OR_NOT_GRANTED)
    if current is not None and owned_by(current, app_name):
        return True
    return managed_secret(secret_versions(settings, vault_token, sid), app_name)


def secret_state(settings: dict[str, str], sid: str, app_name: str,
                 reads: tuple[dict | None, dict | None, list]) -> tuple[bool, str | None]:
    vault, current, versions = reads
    require_managed(vault, f"Key Vault {console.value(settings['vault'])}")
    if current and not managed_secret(versions, app_name):
        fail(f"Key Vault secret {console.value(sid)} already exists but is not owned "
             f"by PDT app {console.value(app_name)}; choose another Key Vault")
    return vault is not None, current.get("value") if current else None


def secret_actions(sid: str, values: dict, current: str | None,
                   payload: str) -> list[console.Markup]:
    if not values:
        return []
    state = "unchanged" if current == payload else (
        "update" if current else "create")
    return [console.Markup(f"{state} Key Vault secret {console.value(sid)} "
                           f"({secret_contents(values)})")]


def register_providers(names: tuple[str, ...]) -> None:
    pending = [name for name in names
               if az_tsv("provider", "show", "--namespace", name,
                         "--query", "registrationState") != "Registered"]
    if not pending:
        return
    console.step("registering Azure providers: "
                 f"{', '.join(console.value(name) for name in pending)}")
    console.bullet("(a new subscription can take several minutes for this)", indent=4)
    for name in pending:
        run_quiet("provider", "register", "--namespace", name)
    with console.wait_on("Azure providers", "registered") as wait:
        while pending:
            wait.now(f"registering {', '.join(console.value(name) for name in pending)}")
            time.sleep(10)
            pending = [name for name in pending
                       if az_tsv("provider", "show", "--namespace", name,
                                 "--query", "registrationState") != "Registered"]


def ensure_group(settings: dict, name: str, group: dict | None) -> None:
    """Create the group, or fail on one in another region as `az group create` does.

    The plan read the group and stopped on one without the pdt tag, so a group in the
    region needs no write; writing it again would also replace any tag a user added.
    """
    console.step(f"reconciling resource group {console.value(name)}")
    location = str((group or {}).get("location") or "").lower().replace(" ", "")
    if location != settings["region"]:
        run_quiet("group", "create", "--name", name, "--location", settings["region"],
                  "--tags", "managed-by=pdt")


def ensure_group_and_vault(settings: dict[str, str], providers: tuple[str, ...],
                           vault_exists: bool, group: dict | None) -> str:
    """`providers` are the ones the plan found no resource of; Azure refuses to
    unregister a provider while a resource of it exists."""
    rg = settings["resource_group"]
    register_providers(providers)
    ensure_group(settings, rg, group)
    if not vault_exists:
        purge_deleted_vault(settings)
        console.step(f"creating Key Vault {console.value(settings['vault'])}")
        run_quiet("keyvault", "create", "--name", settings["vault"],
                  "--resource-group", rg, "--location", settings["region"],
                  "--enable-rbac-authorization", "true",
                  "--tags", "managed-by=pdt",
                  slow=f"creating: Key Vault {console.value(settings['vault'])}")
    vault_id = resource_id(settings, "Microsoft.KeyVault", "vaults", settings["vault"])
    assign_role(vault_id, settings["deployer_object_id"], "Key Vault Secrets Officer",
                settings["deployer_principal_type"])
    return vault_id


def deleted_vault(settings: dict[str, str]) -> dict | None:
    vaults = arm_list(settings["token"], arm_url(
        f"/subscriptions/{settings['subscription']}/providers/Microsoft.KeyVault/deletedVaults"),
        ("keyvault", "show-deleted", "--name", settings["vault"])) or []
    return next((vault for vault in vaults
                 if str(vault.get("name")).lower() == settings["vault"].lower()), None)


def purge_deleted_vault(settings: dict[str, str]) -> None:
    """A soft-deleted vault still owns its name, so create fails until it is purged."""
    deleted = az_json("keyvault", "show-deleted", "--name", settings["vault"])
    if not deleted:
        return
    tags = (deleted.get("properties") or {}).get("tags") or {}
    if tags.get("managed-by") != "pdt":
        fail(f"a soft-deleted Key Vault named {console.value(settings['vault'])} exists but is not "
             "managed by PDT; purge it or deploy to another subscription")
    purge_vault(settings)


def purge_vault(settings: dict[str, str]) -> None:
    # Azure can report the purge done and still list the vault for minutes, and a
    # listed vault still owns its name; a purge sent again then finishes the job.
    vault = settings["vault"]
    console.step(f"purging soft-deleted Key Vault {console.value(vault)}")
    with console.waiting(f"purging: Key Vault {console.value(vault)}"):
        for _ in range(VAULT_PURGES):
            run_quiet("keyvault", "purge", "--name", vault)
            for _ in range(VAULT_PURGE_POLLS):
                time.sleep(VAULT_PURGE_POLL_SECONDS)
                if not az_json("keyvault", "show-deleted", "--name", vault):
                    return
    console.warn(f"Azure still lists the soft-deleted Key Vault {console.value(vault)} after "
                 f"{console.value(str(VAULT_PURGES))} purges")


def workspace_resource(settings: dict) -> dict | None:
    group = settings["environment"].resource_group
    return arm_get(settings["token"], arm_url(
        f"/subscriptions/{settings['subscription']}/resourceGroups/{group}"
        f"/providers/Microsoft.OperationalInsights/workspaces/{settings['workspace']}"),
        ("monitor", "log-analytics", "workspace", "show"))


def ensure_workspace(settings: dict, exists: bool) -> None:
    if not exists:
        console.step(f"creating Log Analytics workspace {console.value(settings['workspace'])}")
        run_quiet("monitor", "log-analytics", "workspace", "create",
                  "--resource-group", settings["environment"].resource_group,
                  "--workspace-name", settings["workspace"],
                  "--location", settings["region"], "--tags", "managed-by=pdt",
                  slow=f"creating: Log Analytics workspace {console.value(settings['workspace'])}")


def workspace_keys(settings: dict) -> tuple[str, str]:
    group = settings["environment"].resource_group
    logs_id = az_tsv("monitor", "log-analytics", "workspace", "show",
                     "--resource-group", group, "--workspace-name",
                     settings["workspace"], "--query", "customerId")
    logs_key = az_tsv("monitor", "log-analytics", "workspace", "get-shared-keys",
                      "--resource-group", group, "--workspace-name",
                      settings["workspace"], "--query", "primarySharedKey")
    return logs_id, logs_key


def ensure_secret(settings: dict[str, str], sid: str, values: dict,
                  payload: str, current: str | None, app_name: str) -> str | None:
    """Write the secret when it changed; return its URI without a version.

    A URI that names a version pins the job to that version, so a later
    change in the vault never reaches a run.
    """
    if not values:
        return None
    if current != payload:
        console.step(f"writing Key Vault secret {console.value(sid)}")
        uri = set_key_vault_secret(settings["vault"], sid, payload, app_name)
    else:
        uri = az_tsv("keyvault", "secret", "show", "--vault-name", settings["vault"],
                     "--name", sid, "--query", "id")
    return uri.rsplit("/", 1)[0]


def disable_secret_version(version_id: str | None) -> None:
    """Key Vault cannot delete one version, so the previous version is disabled."""
    if version_id:
        run_quiet("keyvault", "secret", "set-attributes", "--id", version_id,
                  "--enabled", "false", retry_access=True)


def managed_secret(versions: list, app_name: str) -> bool:
    # Tags belong to a version, and a version added in the portal has none.
    return any(owned_by(version, app_name) for version in versions)


def delete_secret(settings: dict[str, str], sid: str) -> None:
    run_quiet("keyvault", "secret", "delete", "--vault-name",
              settings["vault"], "--name", sid, retry_access=True)


DIAGNOSTICS = "providers/Microsoft.Insights/diagnosticSettings"
# A failed audit write names the role it needs and the key that turns audit logs off.
AUDIT_HINTS = {"AuthorizationFailed": "Sending audit logs to Log Analytics needs the role "
                                      "Monitoring Contributor (or Contributor) on the "
                                      "subscription; or set audit-logs: false in pdt.yml"}


@dataclass
class AuditSetting:
    """A diagnostic setting named AUDIT_NAME that sends `logs` of the resource `scope` (or of
    the subscription) to the audit workspace. `current` is the setting as read, or None."""
    label: str
    scope: str
    logs: tuple[dict, ...]
    current: dict | None

    @property
    def path(self) -> str:
        return f"{self.scope}/{DIAGNOSTICS}/{AUDIT_NAME}"

    def changed(self, workspace_id: str) -> bool:
        if self.current is None:
            return True
        properties = self.current.get("properties") or {}
        if str(properties.get("workspaceId") or "").lower() != workspace_id.lower():
            return True
        held = [entry for entry in properties.get("logs") or [] if entry.get("enabled")]
        return any(not any(all(entry.get(key) == value for key, value in wanted.items())
                           for entry in held)
                   for wanted in self.logs)

    def body(self, workspace_id: str) -> dict:
        return {"properties": {"workspaceId": workspace_id, "logs": [
            {**wanted, "enabled": True} for wanted in self.logs]}}


def audit_logs(*categories: str) -> tuple[dict, ...]:
    return tuple({"category": category} for category in categories)


def audit_workspace_id(settings: dict) -> str:
    return (f"/subscriptions/{settings['subscription']}/resourceGroups/{STORE_GROUP}"
            f"/providers/Microsoft.OperationalInsights/workspaces/{AUDIT_NAME}")


class Audit:
    """What the subscription holds of pdt's audit logs, read by `audit_reads`, and the changes
    that make it hold all of them. The data store's setting waits for its storage account:
    `store_coming` says this deploy creates it."""

    def __init__(self, settings: dict, group: dict | None, workspace: dict | None,
                 vault: AuditSetting, store: AuditSetting, activity: AuditSetting,
                 store_found: bool):
        self.settings = settings
        self.group = group
        self.workspace = workspace
        self.vault = vault
        self.store = store
        self.activity = activity
        self.store_found = store_found
        self.store_coming = False

    @property
    def workspace_id(self) -> str:
        return audit_workspace_id(self.settings)

    @property
    def retention_changed(self) -> bool:
        return (self.workspace is not None
                and (self.workspace.get("properties") or {}).get("retentionInDays")
                != AUDIT_RETENTION_DAYS)

    def settings_to_write(self) -> list[AuditSetting]:
        wanted = [self.vault, self.activity]
        if self.store_found or self.store_coming:
            wanted.insert(1, self.store)
        return [item for item in wanted if item.changed(self.workspace_id)]

    def actions(self) -> list[console.Markup]:
        label = f"Log Analytics workspace {console.value(AUDIT_NAME)}"
        lines = []
        if self.workspace is None:
            lines.append(console.Markup(
                f"create {label} in resource group {console.value(STORE_GROUP)}, which keeps "
                f"each audit log {console.value(f'{AUDIT_RETENTION_DAYS} days')} and stays "
                "after destroy, as the data store does"))
        elif self.retention_changed:
            lines.append(console.Markup(
                f"keep each audit log in {label} "
                f"{console.value(f'{AUDIT_RETENTION_DAYS} days')}"))
        lines += [console.Markup(f"send {item.label} to {label}")
                  for item in self.settings_to_write()]
        return lines

    def apply(self) -> None:
        settings = self.settings
        register_providers(("Microsoft.OperationalInsights", "Microsoft.Insights"))
        if self.group is None:
            console.step(f"creating resource group {console.value(STORE_GROUP)}")
            run_quiet("group", "create", "--name", STORE_GROUP, "--location",
                      settings["region"], "--tags", *STORE_TAG_ARGS, hints=AUDIT_HINTS)
        if self.workspace is None:
            console.step(f"creating Log Analytics workspace {console.value(AUDIT_NAME)}")
            run_quiet("monitor", "log-analytics", "workspace", "create",
                      "--resource-group", STORE_GROUP, "--workspace-name", AUDIT_NAME,
                      "--location", settings["region"],
                      "--retention-time", str(AUDIT_RETENTION_DAYS), "--tags", *STORE_TAG_ARGS,
                      hints=AUDIT_HINTS,
                      slow=f"creating: Log Analytics workspace {console.value(AUDIT_NAME)}")
        elif self.retention_changed:
            console.step(f"setting the retention of Log Analytics workspace "
                         f"{console.value(AUDIT_NAME)}")
            run_quiet("monitor", "log-analytics", "workspace", "update",
                      "--resource-group", STORE_GROUP, "--workspace-name", AUDIT_NAME,
                      "--retention-time", str(AUDIT_RETENTION_DAYS), hints=AUDIT_HINTS)
        for item in self.settings_to_write():
            console.step(f"sending {item.label} to Log Analytics workspace "
                         f"{console.value(AUDIT_NAME)}")
            run_quiet("rest", "--method", "put", "--url", arm_url(item.path),
                      "--body", json.dumps(item.body(self.workspace_id)),
                      retry_access=True, hints=AUDIT_HINTS)


def audit_reads(settings: dict) -> Audit:
    """What the subscription holds of pdt's audit logs. Reads only, so it runs in a worker."""
    token = settings["token"]
    store = store_settings(settings)
    vault_id = resource_id(settings, "Microsoft.KeyVault", "vaults", settings["vault"])
    blobs = f"{store['account_id']}/blobServices/default"
    subscription = f"/subscriptions/{settings['subscription']}"

    def setting(scope: str) -> dict | None:
        return arm_get(token, arm_url(f"{scope}/{DIAGNOSTICS}/{AUDIT_NAME}"),
                       ("monitor", "diagnostic-settings", "show", "--name", AUDIT_NAME))

    group = arm_get(token, arm_url(store["group_id"]), ("group", "show", "--name", STORE_GROUP))
    workspace = arm_get(token, arm_url(audit_workspace_id(settings)),
                        ("monitor", "log-analytics", "workspace", "show"))
    account = arm_get(token, arm_url(store["account_id"]),
                      ("storage", "account", "show", "--name", store["account"]))
    return Audit(
        settings, group, workspace,
        AuditSetting(console.Markup(f"the audit log of Key Vault "
                                    f"{console.value(settings['vault'])} (each read of a "
                                    "secret)"),
                     vault_id, ({"categoryGroup": "audit"},), setting(vault_id)),
        AuditSetting(console.Markup(f"the read, write, and delete logs of the blobs in storage "
                                    f"account {console.value(store['account'])}"),
                     blobs, audit_logs("StorageRead", "StorageWrite", "StorageDelete"),
                     setting(blobs) if account is not None else None),
        AuditSetting(console.Markup(f"the Activity Log of subscription "
                                    f"{console.value(settings['subscription'])} (each change)"),
                     subscription, audit_logs("Administrative", "Security", "Policy"),
                     setting(subscription)),
        account is not None)


def audit_check(audit: Audit | None) -> None:
    """Stops the deploy on a workspace named AUDIT_NAME that pdt did not make."""
    if audit is not None:
        require_managed(audit.group, f"resource group {console.value(STORE_GROUP)}")
        require_managed(audit.workspace,
                        f"Log Analytics workspace {console.value(AUDIT_NAME)} (set "
                        f"{console.value('audit-logs: false')} in pdt.yml to leave audit logs "
                        "alone)")


class Retained:
    """What an Azure destroy keeps by design: the app's blobs under `<app>/` in the data store
    and, after the last pdt app in the subscription, the data store's storage account and the
    audit logs' workspace in resource group STORE_GROUP. `pdt destroy --everything` deletes them
    instead (deploy_common.destroy_everything). Read by `retained_state`. `objects` is None when
    this login cannot count the app's blobs."""

    def __init__(self, settings: dict, name: str, objects: int | None, last_app: bool,
                 deployer: Store | None = None, group: dict | None = None,
                 group_resources: list | None = None, account: dict | None = None,
                 workspace: dict | None = None, activity: dict | None = None):
        self.settings = settings
        self.name = name
        self.store = store_settings(settings)
        self.objects = objects
        self.last_app = last_app
        self.deployer = deployer
        # pdt deletes only what it made: resources tagged managed-by=pdt, and the Activity Log
        # setting named AUDIT_NAME that sends to pdt's workspace.
        self.group = group if managed_by_pdt(group) else None
        self.account = account if managed_by_pdt(account) else None
        self.workspace = workspace if managed_by_pdt(workspace) else None
        workspace_id = str(((activity or {}).get("properties") or {}).get("workspaceId") or "")
        self.activity = (activity if workspace_id.lower()
                         == audit_workspace_id(settings).lower() else None)
        # The group goes whole when it holds nothing but what this destroy deletes.
        self.group_whole = self.group is not None and group_resources is not None and all(
            managed_by_pdt(resource) for resource in group_resources)

    @property
    def has_objects(self) -> bool:
        return self.deployer is not None and self.objects != 0

    @property
    def audit_label(self) -> str:
        return (f"Log Analytics workspace {console.value(AUDIT_NAME)} in resource group "
                f"{console.value(STORE_GROUP)}")

    @property
    def account_label(self) -> console.Markup:
        return console.Markup(f"storage account {console.value(self.store['account'])}")

    def objects_line(self, kept: bool) -> console.Markup:
        if self.objects is None:
            return console.Markup(("" if kept else "delete ") + "the app's stored data under "
                                  f"{console.value(f'{self.name}/')} in "
                                  f"{store_description(self.store)}")
        line = store_kept_line if kept else store_delete_line
        return line(store_description(self.store), self.objects, self.name)

    def kept(self, everything: bool) -> list[console.Markup]:
        if everything:
            return []
        lines = [self.objects_line(True)] if self.has_objects else []
        if not self.last_app:
            return lines
        if self.account is not None:
            lines.append(data_store_kept_line(self.account_label))
        if self.workspace is not None:
            lines.append(audit_kept_line(self.audit_label))
        return lines

    def hint(self, everything: bool) -> tuple[str, str] | None:
        return None if everything or not self.kept(False) else everything_hint(self.name,
                                                                                self.last_app)

    def actions(self, everything: bool) -> list[console.Markup]:
        if not everything:
            return []
        lines = []
        if self.last_app and self.account is not None:
            lines.append(console.Markup(f"delete {self.account_label}, the data store, and "
                                        "everything in it"))
        elif self.has_objects:
            lines.append(self.objects_line(False))
        if not self.last_app:
            return lines
        if self.activity is not None:
            lines.append(console.Markup(
                f"stop sending the Activity Log of subscription "
                f"{console.value(self.settings['subscription'])} to Log Analytics workspace "
                f"{console.value(AUDIT_NAME)}"))
        if self.workspace is not None:
            lines.append(console.Markup(f"delete {self.audit_label} and the audit logs in it, "
                                        "with no soft-delete to recover it from"))
        if self.delete_group:
            lines.append(console.Markup(f"delete resource group {console.value(STORE_GROUP)} "
                                        "(nothing else is in it)"))
        return lines

    @property
    def delete_group(self) -> bool:
        return self.group_whole and (self.account is not None or self.workspace is not None)

    def apply(self) -> None:
        store = self.store
        if self.has_objects and not (self.last_app and self.account is not None):
            console.step(f"deleting the stored data of {console.value(self.name)}")
            run_quiet("storage", "blob", "delete-batch", "--account-name", store["account"],
                      "--source", store["container"], "--pattern", f"{self.name}/*",
                      "--auth-mode", "login", retry_access=True,
                      slow=f"deleting: {console.value(f'{self.name}/')}")
        if not self.last_app:
            return
        if self.activity is not None:
            path = f"/subscriptions/{self.settings['subscription']}/{DIAGNOSTICS}/{AUDIT_NAME}"
            console.step("stopping the Activity Log audit logs")
            run_quiet("rest", "--method", "delete", "--url", arm_url(path))
        # Deleted with the group, the workspace would wait 14 days in soft-delete.
        if self.workspace is not None:
            console.step(f"deleting Log Analytics workspace {console.value(AUDIT_NAME)}")
            run_quiet("monitor", "log-analytics", "workspace", "delete",
                      "--resource-group", STORE_GROUP, "--workspace-name", AUDIT_NAME,
                      "--force", "true", "--yes",
                      slow=f"deleting: Log Analytics workspace {console.value(AUDIT_NAME)}")
        if self.delete_group:
            console.step(f"deleting resource group {console.value(STORE_GROUP)}")
            run_quiet("group", "delete", "--name", STORE_GROUP, "--yes",
                      slow=f"deleting: resource group {console.value(STORE_GROUP)}")
        elif self.account is not None:
            console.step(f"deleting {self.account_label}")
            run_quiet("storage", "account", "delete", "--name", store["account"],
                      "--resource-group", STORE_GROUP, "--yes",
                      slow=f"deleting: {self.account_label}")


def subscription_apps(settings: dict, exclude_app: str) -> list[str] | None:
    """The other pdt apps deployed anywhere in the subscription, or None when pdt cannot list
    them. Reads only, so it runs in a worker."""
    query = urllib.parse.quote("tagName eq 'managed-by' and tagValue eq 'pdt'")
    resources = arm_list(settings["token"],
                         arm_url(f"/subscriptions/{settings['subscription']}/resources")
                         + f"&$filter={query}",
                         ("resource", "list", "--tag", "managed-by=pdt"))
    return None if resources is None else other_pdt_apps(resources, exclude_app)


def retained_state(settings: dict, name: str, deployer: Store | None,
                   deletable: bool) -> Retained:
    """What destroy keeps by design (Retained). `deployer` reads the app's blobs when it uses
    the data store; `deletable` says the project's group goes, so the app may be the last in
    the subscription. Reads only, so it runs in a worker."""
    objects = 0
    if deployer is not None:
        usage = store_usage(deployer)
        objects = None if usage is None else usage[0]
    others = subscription_apps(settings, name) if deletable else None
    if others is None or others:
        return Retained(settings, name, objects, False, deployer)
    token = settings["token"]
    store = store_settings(settings)
    group = arm_get(token, arm_url(store["group_id"]), ("group", "show", "--name", STORE_GROUP))
    resources = (arm_list(token, arm_url(f"{store['group_id']}/resources"),
                          ("resource", "list", "--resource-group", STORE_GROUP))
                 if group is not None else None)
    account = arm_get(token, arm_url(store["account_id"]),
                      ("storage", "account", "show", "--name", store["account"]))
    workspace = arm_get(token, arm_url(audit_workspace_id(settings)),
                        ("monitor", "log-analytics", "workspace", "show"))
    subscription = f"/subscriptions/{settings['subscription']}"
    activity = arm_get(token, arm_url(f"{subscription}/{DIAGNOSTICS}/{AUDIT_NAME}"),
                       ("monitor", "diagnostic-settings", "subscription", "show",
                        "--name", AUDIT_NAME))
    return Retained(settings, name, objects, True, deployer, group, resources, account,
                    workspace, activity)


def other_pdt_apps(resources: list, exclude_app: str) -> list[str]:
    names = set()
    for resource in resources:
        tags = resource.get("tags") or {}
        if tags.get("managed-by") == "pdt" and tags.get("pdt-app"):
            names.add(tags["pdt-app"])
    names.discard(exclude_app)
    return sorted(names)


PLAN_TYPE = "microsoft.web/serverfarms"
INSIGHTS_TYPE = "microsoft.insights/components"
SMART_RULE_TYPE = "microsoft.alertsmanagement/smartDetectorAlertRules"
ACTION_GROUP_TYPE = "microsoft.insights/actionGroups"
SMART_ACTION_GROUP = "Application Insights Smart Detection"
SMART_ACTION_SHORT_NAME = "SmartDetect"
# Azure's own copy of the action group emails these two built-in roles, so
# pdt's copy names them too and nobody loses a notification.
SMART_ACTION_ROLES = (
    ("MonitoringContributor", "749f88d5-cbae-40b8-bcfc-e573ddc772fa"),
    ("MonitoringReader", "43d0d8ad-25c7-4714-9337-8ba259a9fe05"),
)


def failure_rule_name(function_app: str) -> str:
    return f"Failure Anomalies - {function_app}"


def side_resource(rg: str, name: str, kind: str) -> dict | None:
    return az_json("resource", "show", "--resource-group", rg,
                   "--name", name, "--resource-type", kind)


def tag_side_resource(rg: str, name: str, kind: str, *tags: str) -> None:
    # Azure creates these next to a Function App; tag them so destroy owns them.
    if side_resource(rg, name, kind):
        run_quiet("resource", "tag", "--resource-group", rg, "--name", name,
                  "--resource-type", kind, "--tags", *tags)


def ensure_action_group(rg: str) -> None:
    """Create the Smart Detection action group before Azure gets to it.

    Azure adds this group beside the first Application Insights component in
    the subscription, minutes after the component and never on request. A
    deploy that only tagged what it found had nothing to tag yet, so the group
    stayed untagged and destroy could not claim it. Creating it first, under
    the name Azure looks for, leaves one tagged group both sides use.
    """
    if side_resource(rg, SMART_ACTION_GROUP, ACTION_GROUP_TYPE):
        return
    receivers = []
    for name, role in SMART_ACTION_ROLES:
        receivers += ["--action", "armrole", name, role]
    console.step(f"creating action group {console.value(SMART_ACTION_GROUP)}")
    run_quiet("monitor", "action-group", "create", "--name", SMART_ACTION_GROUP,
              "--resource-group", rg, "--short-name", SMART_ACTION_SHORT_NAME,
              *receivers, "--tags", "managed-by=pdt")


def platform_side_resource(resource: dict) -> bool:
    kind = str(resource.get("type", "")).lower()
    name = str(resource.get("name", ""))
    return (kind == PLAN_TYPE
            or (kind == SMART_RULE_TYPE.lower() and name.startswith("Failure Anomalies - "))
            or (kind == ACTION_GROUP_TYPE.lower() and name == SMART_ACTION_GROUP))


def group_can_be_deleted(group: dict | None, resources: list | None, others: list[str]) -> bool:
    if others or not managed_by_pdt(group) or resources is None:
        return False
    # Older pdt versions left the plans, alert rules, and action group that
    # Azure creates beside a Function App untagged; they go with the group.
    return all(managed_by_pdt(resource) or platform_side_resource(resource)
               for resource in resources)


def purge_secret(settings: dict[str, str], sid: str) -> None:
    # No recovery windows: purge right after the soft delete lands.
    with console.waiting(f"deleting: Key Vault secret {console.value(sid)}"):
        delete_secret(settings, sid)
        for _ in range(30):
            if az_json("keyvault", "secret", "show-deleted", "--vault-name",
                       settings["vault"], "--name", sid):
                break
            time.sleep(2)
        run_quiet("keyvault", "secret", "purge", "--vault-name",
                  settings["vault"], "--name", sid, retry_access=True)


def destroy_group(settings: dict[str, str], app_name: str) -> bool:
    """Delete the project's group. False means another app holds it, so it stays."""
    rg = settings["resource_group"]
    others = other_pdt_apps(az_json("resource", "list", "--resource-group", rg) or [], app_name)
    if others:
        console.note(f"kept: resource group {console.value(rg)} (apps deployed since the plan: "
                     f"{', '.join(console.value(other) for other in others)})")
        return False
    console.step(f"deleting resource group {console.value(rg)} (takes a few minutes)")
    locked = delete_unless_locked("group", "delete", "--name", rg, "--yes",
                                  slow=f"deleting: resource group {console.value(rg)}")
    if locked:
        console.note(f"kept: resource group {console.value(rg)} with its ACR and Key Vault "
                     f"(locked by {console.value(locked)})")
        return False
    if az_json("keyvault", "show-deleted", "--name", settings["vault"]):
        purge_vault(settings)
    if az_tsv("group", "exists", "--name", rg) == "false":
        console.done(f"Nothing remains in resource group {console.value(rg)}.")
    return True


def report_shared_kept(rg: str, others: list[str]) -> None:
    if others:
        console.note(f"apps still deployed in resource group {console.value(rg)}: "
                     f"{', '.join(console.value(other) for other in others)}. "
                     "Shared resources stay until the last app is destroyed.")
    else:
        console.note(f"resource group {console.value(rg)} is not fully owned by PDT, so PDT "
                     "kept it.")
    list_remaining(rg)


def list_remaining(rg: str) -> None:
    console.heading("Still present:")
    for resource in az_json("resource", "list", "--resource-group", rg) or []:
        console.bullet(f"{console.value(resource.get('name'))}  "
                       f"({console.escape(str(resource.get('type')))})")


def store_settings(settings: dict[str, str]) -> dict[str, str]:
    suffix = store_suffix(settings["subscription"])
    account = f"pdtdata{suffix}"
    container = f"pdt-data-{suffix}"
    group_id = f"/subscriptions/{settings['subscription']}/resourceGroups/{STORE_GROUP}"
    account_id = f"{group_id}/providers/Microsoft.Storage/storageAccounts/{account}"
    return {
        "group": STORE_GROUP,
        "account": account,
        "container": container,
        "group_id": group_id,
        "account_id": account_id,
        "container_id": f"{account_id}/blobServices/default/containers/{container}",
    }


def store_url(store: dict[str, str], app_name: str) -> str:
    return (f"abfs://{store['container']}@{store['account']}.dfs.core.windows.net"
            f"/{app_name}/")


def store_description(store: dict[str, str]) -> console.Markup:
    return console.Markup(f"storage account {console.value(store['account'])}, "
                          f"container {console.value(store['container'])}")


def store_reads(token: str, store: dict[str, str]) -> tuple[dict | None, dict | None, dict | None]:
    with ThreadPoolExecutor(3) as pool:
        group = pool.submit(arm_get, token, arm_url(store["group_id"]),
                            ("group", "show", "--name", store["group"]))
        account = pool.submit(arm_get, token, arm_url(store["account_id"]),
                              ("storage", "account", "show", "--name", store["account"]))
        container = pool.submit(arm_get, token, arm_url(store["container_id"]), (
            "storage", "container-rm", "show", "--storage-account", store["account"]))
        group_val, account_val = group.result(), account.result()
        container_val = container.result() if account_val else None
    return group_val, account_val, container_val


def store_exists(store: dict[str, str],
                 reads: tuple[dict | None, dict | None, dict | None]) -> bool:
    group, account, container = reads
    require_managed(group, f"resource group {console.value(store['group'])}")
    require_managed(account, f"Storage account {console.value(store['account'])}")
    if account is None or container is None:
        return False
    metadata = (container.get("properties") or {}).get("metadata") or {}
    if metadata and metadata.get("managed_by") != "pdt":
        fail(f"container {console.value(store['container'])} exists but is not managed by PDT")
    return bool(metadata)


def store_condition(app_name: str, read_apps: list[str] | tuple[str, ...] = (),
                    write: bool = True) -> str:
    """The grammar and the action names come from "Example Azure role assignment
    conditions for Blob Storage":
    https://learn.microsoft.com/en-us/azure/storage/blobs/storage-auth-abac-examples
    """
    read = f"ActionMatches{{'{BLOB_ACTION}/read'}}"
    folders = [f"{name}/" for name in ([app_name, *read_apps] if write else read_apps)]
    paths = " OR ".join(f"@Resource[{BLOB_ACTION}:path] StringStartsWith '{folder}'"
                        for folder in folders)
    prefixes = " OR ".join(f"@Request[{BLOB_ACTION}:prefix] StringStartsWith '{folder}'"
                           for folder in folders)
    writes = (f"!(ActionMatches{{'{BLOB_ACTION}/write'}})"
              f" AND !(ActionMatches{{'{BLOB_ACTION}/add/action'}})"
              f" AND !(ActionMatches{{'{BLOB_ACTION}/delete'}})")
    write_clause = (f"(({writes}) OR (@Resource[{BLOB_ACTION}:path] StringStartsWith "
                    f"'{app_name}/'))" if write else f"({writes})")
    return (
        f"{write_clause}"
        f" AND ((!({read} AND NOT SubOperationMatches{{'Blob.List'}}))"
        f" OR ({paths}))"
        f" AND ((!({read} AND SubOperationMatches{{'Blob.List'}}))"
        f" OR ({prefixes}))")


def check_condition_size(app_name: str, read_apps: list[str], write: bool = True) -> None:
    condition = store_condition(app_name, read_apps, write=write).encode()
    if len(condition) > CONDITION_LIMIT:
        fail(f"storage.read in {console.value(f'{app_name}/{config.APP_FILE}')} names "
             f"{len(read_apps)} apps. The access rule that names them is {len(condition)} "
             f"bytes long, and Azure allows {CONDITION_LIMIT} bytes. Remove names from the list.")


def store_plan(store: dict[str, str], exists: bool, app_name: str,
               identity: str,
               read_apps: list[str] | tuple[str, ...] = (),
               write: bool = True) -> list[console.Markup]:
    base = store_plan_lines(store_description(store), exists, identity, app_name)
    if not write:
        base = base[:1]
    return base + [
        console.Markup(f"grant {console.value(identity)} read access to "
                       f"{console.value(f'{name}/')} in {store_description(store)}")
        for name in read_apps
    ] + [
        console.Markup("grant the signed-in Azure account write access to "
                       f"{console.value(store['container'])} (for pdt storage)"),
    ]


def ensure_store(settings: dict[str, str], store: dict[str, str], exists: bool) -> None:
    if not exists:
        register_providers(("Microsoft.Storage",))
        console.step(f"creating {store_description(store)}")
        # The audit logs' workspace may have made the group already, in an earlier region.
        if az_json("group", "show", "--name", store["group"]) is None:
            run_quiet("group", "create", "--name", store["group"],
                      "--location", settings["region"], "--tags", *STORE_TAG_ARGS)
        run_quiet("storage", "account", "create", "--name", store["account"],
                  "--resource-group", store["group"], "--location", settings["region"],
                  "--sku", "Standard_LRS", "--allow-blob-public-access", "false",
                  "--min-tls-version", "TLS1_2", "--tags", *STORE_TAG_ARGS,
                  slow=f"creating: storage account {console.value(store['account'])}")
        container = az_json("storage", "container-rm", "show",
                            "--storage-account", store["account"],
                            "--resource-group", store["group"], "--name", store["container"])
        run_quiet("storage", "container-rm", "update" if container else "create",
                  "--storage-account", store["account"],
                  "--resource-group", store["group"], "--name", store["container"],
                  "--metadata", *STORE_METADATA_ARGS)
    assign_role(store["container_id"], settings["deployer_object_id"], STORE_ROLE,
                settings["deployer_principal_type"])


def held_token_store(settings: dict[str, str], app_name: str, token: str) -> Store:
    return Store(store_url(store_settings(settings), app_name), HeldToken(token))


def cli_credential_store(settings: dict[str, str], app_name: str) -> Store:
    from azure.identity import AzureCliCredential
    os.environ["PATH"] = os.pathsep.join(
        [str(Path(sys.executable).parent), os.environ.get("PATH", "")])
    return Store(store_url(store_settings(settings), app_name), AzureCliCredential())


STORE_UNREADABLE = ("this login cannot read the data store yet; the deploy grants it "
                    "the role, and the next plan shows the stored data")


def store_usage(deployer: Store) -> tuple[int, int] | None:
    try:
        return deployer.usage()
    except Exception as exc:  # the SDK raises HttpResponseError; tests have no SDK
        if "AuthorizationPermissionMismatch" not in str(exc):
            raise
        return None


def note_if_unreadable(usage: tuple[int, int] | None) -> bool:
    if usage is None:
        console.note(STORE_UNREADABLE)
    return usage is None


def storage(app: dict, settings: dict[str, str], rest: list[str], assume_yes: bool) -> int:
    store = store_settings(settings)
    page = portal_url(settings, "blade/Microsoft_Azure_Storage/ContainerMenuBlade/overview/"
                      f"storageAccountId/{urllib.parse.quote(store['account_id'], safe='')}/path/"
                      f"{urllib.parse.quote(store['container'] + '/' + app['name'], safe='')}")
    return storage_cli.run(cli_credential_store(settings, app["name"]), app, rest, assume_yes,
                           page)


def run_basis(seconds: float | None) -> tuple[float, str]:
    if seconds is None:
        return ASSUMED_RUN_MINUTES * 60, f"{ASSUMED_RUN_MINUTES:g} min assumed"
    return seconds, f"{seconds / 60:.1f} min avg of recent runs"


def cost_estimate(region: str, items: list[tuple[str, float]],
                  excludes: str, currency: str, converted: str = "") -> CostEstimate:
    return CostEstimate(items, f"{region} list prices{converted}, before free grants",
                        excludes, currency)


def load_app(app_name: str) -> dict:
    try:
        app = config.merged_app(app_name)
    except config.ConfigError as exc:
        fail(console.escape(str(exc)))
    config.load_env(app["dir"])
    return app


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "az":
        return subprocess.run([*AZ, *sys.argv[2:]]).returncode
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",
                        choices=("deploy", "destroy", "login", "storage", "secrets", "runs", "logs",
                                 "pause", "unpause", "start", "deployed"))
    parser.add_argument("app")
    parser.add_argument("rest", nargs="*")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--plan", action="store_true")
    args = parser.parse_intermixed_args()
    app = load_app(args.app)
    try:
        return run_command(app, args)
    except ReadError as exc:
        console.say(console.escape(str(exc)))
        command = "pdt az " + " ".join(exc.az_command[:4])
        fail(f"{console.value(command)} failed; fix the problem above and re-run")


def run_command(app: dict, args: argparse.Namespace) -> int:
    if args.command == "login":
        requested = azure_settings(app)["subscription"]
        return relogin("" if requested == PLACEHOLDER_SUBSCRIPTION else requested)
    if args.command == "storage":
        return storage(app, preflight(app, azure_settings(app)), args.rest, args.yes)
    if app["app_profile"] == "web":
        from pdt import deploy_azure_web as web_module
        return web_module.command(app, args.command, args.rest, args.yes, args.plan)
    from pdt import deploy_azure_container_apps as module
    if args.command == "runs":
        return module.runs(app, preflight(app, azure_settings(app)), args.rest)
    if args.command == "logs":
        return module.logs(app, preflight(app, azure_settings(app)), args.rest)
    if args.command in ("pause", "unpause"):
        return module.pause(app, preflight(app, azure_settings(app)), args.command == "pause")
    if args.command == "start":
        return module.start(app, preflight(app, azure_settings(app)), "--follow" in args.rest)
    if args.command == "deployed":
        return module.deployed(app, preflight(app, azure_settings(app)))
    if app["timezone"] not in ("Etc/UTC", "UTC"):
        fail("Azure evaluates cron schedules only in UTC; set "
             f"{console.value('timezone: Etc/UTC')}")
    if args.command == "secrets":
        return module.secrets(app, args.rest[0], args.yes, *args.rest[1:])
    if args.command == "deploy":
        return module.deploy(app, args.yes, args.plan)
    return module.destroy(app, args.yes)


if __name__ == "__main__":
    console.json_output()
    run_main(main)
