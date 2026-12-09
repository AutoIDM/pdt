"""The web profile on Azure: a Container App behind the platform's built-in authentication.

Entered through deploy_azure.py, which owns the uv script header, login, and Key
Vault, and hands every command of a web app to `command` here. The resource
group, ACR, Key Vault, user-assigned identity, environment, and locks are the
job's (deploy_azure_container_apps.py); this module reuses that code.

Per app there is one Container App, named by `job_name` (pdt-<app>-<hash>,
unique across the shared environment), with external HTTPS ingress on
`web.port`, the default name https://<app>.<environment domain>/, min 0 and
max 2 replicas, and a startup probe on `web.health_path`. Built-in
authentication (Easy Auth) in front of it redirects every unauthenticated
request to the sign-in page: with `auth.provider: microsoft`, deploy registers
an application pdt-<app>-<hash> in the signed-in tenant and gives Easy Auth its
client id and a fresh client secret; with `google`, it gives Easy Auth the OAuth
client in PDT_AUTH_CLIENT_ID and PDT_AUTH_CLIENT_SECRET, whose redirect URI the
plan prints. `auth: public` turns the gate off. The gate forwards the visitor in
X-MS-CLIENT-PRINCIPAL-NAME; allowed_domains and allowed_groups are not enforced
by the gate yet, and the plan says so.

With `storage.read`, a second container, the pdt storage sidecar
(`pdt.storage_sync`, image pdt-storage-sync in the project's ACR), copies each
named app's folder of the data store to /pdt/storage/<app>/ on a volume both
containers share, and refreshes it every minute. The app's system-assigned
identity gets Storage Blob Data Reader on those folders, and Storage Blob Data
Contributor on its own, as the job does.
"""

from __future__ import annotations

import datetime
import json
import os
import shutil
import time
from pathlib import Path

from pdt import console, regions, runs_cli
from pdt.deploy import DECLINED, confirm, show_plan
from pdt.deploy_azure import (
    BLOB_ACTION, COMMON_PROVIDERS, JOBS_API_VERSION, MANAGEMENT_API, READ_ROLE, SECRET_ROLE,
    STORAGE_RESOURCE, STORE_ROLE, VAULT_RESOURCE, access_token, arm_get, arm_list, arm_url,
    assign_role, az_json, az_tsv, azure_settings, check_shared_names, cli_credential_store,
    cost_estimate, disable_old_secret_versions, ensure_group_and_vault, ensure_secret,
    ensure_store, held_token_store, managed_secret, note_if_unreadable, other_pdt_apps, owned_by,
    portal_url, preflight, purge_secret, report_shared_kept, require_managed, resource_id, revoke_role,
    run_quiet, secret_actions, secret_name, secret_reads, secret_scope, secret_state,
    secret_versions, store_condition, store_description, store_exists, store_plan, store_settings,
    store_url,
)
from pdt.deploy_azure_container_apps import (
    PROVIDERS, acr_arm_auth_enabled, build_image, check_environment, enable_acr_arm_auth,
    ensure_environment, environment_actions, environment_resource, has_image, job_name, log_query,
    lock_owner, pushed_image, read_state, registry_resource, shared_locks,
)
from pdt.deploy_common import (
    BUILD_TAG, SYNC_IMAGE, CostEstimate, build_in_cloud, context_fingerprint, ensure_image, fail,
    gather_secrets, image_action, run_secrets, stage_sync_context, store_cost_label, store_kept_line,
    warn_if_locked,
)
from pdt.profiles import web

APPS_API_VERSION = JOBS_API_VERSION
APP_CPU, APP_MEMORY = 0.5, "1Gi"
SIDECAR_CPU, SIDECAR_MEMORY = 0.25, "0.5Gi"
APP_CONTAINER, SYNC_CONTAINER, VOLUME = "app", "storage-sync", "pdt-storage"
SYNC_TAG = "pdt-sync-build"
MIN_REPLICAS, MAX_REPLICAS = 0, 2
# The app has this long to answer health_path after a start: 60 x 5 s.
PROBE_PERIOD, PROBE_FAILURES = 5, 60
UPDATE_POLLS, UPDATE_POLL_SECONDS = 150, 2
MICROSOFT_SECRET = "microsoft-provider-authentication-secret"
GOOGLE_SECRET = "google-provider-authentication-secret"
REVISION_STATUS = {"Running": "running", "Provisioning": "running", "Activating": "running",
                   "Failed": "failed", "Degraded": "failed"}


def app_url(settings: dict, name: str) -> str:
    return (f"{MANAGEMENT_API}{resource_id(settings, 'Microsoft.App', 'containerApps', name)}"
            f"?api-version={APPS_API_VERSION}")


def app_resource(settings: dict, name: str) -> dict | None:
    return arm_get(settings["token"], app_url(settings, name),
                   ("containerapp", "show", "--name", name))


def default_domain(environment: dict | None) -> str:
    """The environment's DNS suffix, or "" until the environment exists."""
    return str(((environment or {}).get("properties") or {}).get("defaultDomain") or "")


def site_url(name: str, domain: str) -> str:
    return f"https://{name}.{domain}/" if domain else ""


def redirect_uri(url: str, provider: str) -> str:
    return url + ".auth/login/" + ("aad" if provider == "microsoft" else provider) + "/callback"


def read_condition(app_names: list[str]) -> str:
    """Limit Storage Blob Data Reader to the folders of `app_names`, read and list only.

    The grammar is `store_condition`'s; several folders are joined with OR.
    """
    read = f"ActionMatches{{'{BLOB_ACTION}/read'}}"
    paths = " OR ".join(f"(@Resource[{BLOB_ACTION}:path] StringStartsWith '{name}/')"
                        for name in app_names)
    prefixes = " OR ".join(f"(@Request[{BLOB_ACTION}:prefix] StringStartsWith '{name}/')"
                           for name in app_names)
    return (f"((!({read} AND NOT SubOperationMatches{{'Blob.List'}})) OR ({paths}))"
            f" AND ((!({read} AND SubOperationMatches{{'Blob.List'}})) OR ({prefixes}))")


def read_urls(store: dict, app: dict) -> dict[str, str]:
    return {other: store_url(store, other) for other in app["storage_read"]}


def app_body(settings: dict, app: dict, name: str, image: str, sync_image: str | None,
             identity_id: str, secret_uri: str | None, store: dict | None, fingerprint: str,
             sync_fingerprint: str, url: str, auth_secret: str | None) -> dict:
    """The Container App as the resource manager API takes it."""
    env = [{"name": web.ENV_PORT, "value": str(web.port(app))},
           {"name": web.ENV_URL, "value": url}]
    if secret_uri:
        env.append({"name": "PDT_ENV_JSON", "secretRef": "pdt-env"})
        env.append({"name": "PDT_ENV_SECRET_RESOURCE", "value": secret_uri})
    if store and app["storage"]:
        env.append({"name": "PDT_STORAGE_URL", "value": store_url(store, app["name"])})
    secrets = []
    if secret_uri:
        secrets.append({"name": "pdt-env", "keyVaultUrl": secret_uri, "identity": identity_id})
    if auth_secret is not None:
        secrets.append({"name": MICROSOFT_SECRET if web.auth_provider(app) == "microsoft"
                        else GOOGLE_SECRET, "value": auth_secret})
    containers = [{
        "name": APP_CONTAINER, "image": image, "env": env,
        "resources": {"cpu": APP_CPU, "memory": APP_MEMORY},
        "probes": [{"type": "Startup", "periodSeconds": PROBE_PERIOD,
                    "failureThreshold": PROBE_FAILURES,
                    "httpGet": {"path": web.health_path(app), "port": web.port(app)}}],
    }]
    volumes = []
    tags = {"managed-by": "pdt", "pdt-app": app["name"], BUILD_TAG: fingerprint}
    if sync_image and store:
        urls = json.dumps(read_urls(store, app), sort_keys=True)
        env += [{"name": web.ENV_STORAGE_READ_DIR, "value": web.STORAGE_READ_DIR},
                {"name": "PDT_STORAGE_READ_URLS", "value": urls}]
        mount = [{"volumeName": VOLUME, "mountPath": web.STORAGE_READ_DIR}]
        containers[0]["volumeMounts"] = mount
        containers.append({
            "name": SYNC_CONTAINER, "image": sync_image,
            "env": [{"name": "PDT_STORAGE_READ_URLS", "value": urls},
                    {"name": web.ENV_STORAGE_READ_DIR, "value": web.STORAGE_READ_DIR}],
            "resources": {"cpu": SIDECAR_CPU, "memory": SIDECAR_MEMORY},
            "volumeMounts": mount,
        })
        volumes.append({"name": VOLUME, "storageType": "EmptyDir"})
        tags[SYNC_TAG] = sync_fingerprint
    return {
        "location": settings["region"],
        "identity": {"type": "SystemAssigned,UserAssigned",
                     "userAssignedIdentities": {identity_id: {}}},
        "tags": tags,
        "properties": {
            "managedEnvironmentId": settings["environment"].resource_id(settings["subscription"]),
            "configuration": {
                "activeRevisionsMode": "Single",
                "ingress": {"external": True, "targetPort": web.port(app), "transport": "auto",
                            "allowInsecure": False},
                "registries": [{"server": f"{settings['registry']}.azurecr.io",
                                "identity": identity_id}],
                "secrets": secrets,
            },
            "template": {
                "containers": containers,
                "volumes": volumes,
                "scale": {"minReplicas": MIN_REPLICAS, "maxReplicas": MAX_REPLICAS},
            },
        },
    }


def normalized_app(resource: dict) -> dict:
    """What `app_body` sets, read from the app or a body in one form, so equal settings compare
    equal. Secret values never come back from Azure, so only secret names compare."""
    identity = resource.get("identity") or {}
    properties = resource.get("properties") or {}
    configuration = properties.get("configuration") or {}
    template = properties.get("template") or {}
    ingress = configuration.get("ingress") or {}
    scale = template.get("scale") or {}
    return {
        "identity": sorted(part.strip() for part in (identity.get("type") or "").split(",")),
        "user_identities": sorted(key.lower() for key in identity.get("userAssignedIdentities") or {}),
        "tags": {key: value for key, value in (resource.get("tags") or {}).items()
                 if key in ("managed-by", "pdt-app", BUILD_TAG, SYNC_TAG)},
        "ingress": [bool(ingress.get("external")), ingress.get("targetPort"),
                    bool(ingress.get("allowInsecure"))],
        "registries": [[registry.get("server"), (registry.get("identity") or "").lower()]
                       for registry in configuration.get("registries") or []],
        "secrets": sorted(secret.get("name") for secret in configuration.get("secrets") or []),
        "scale": [scale.get("minReplicas") or 0, scale.get("maxReplicas")],
        "volumes": sorted(volume.get("name") for volume in template.get("volumes") or []),
        "containers": [{
            "name": container.get("name"),
            "image": container.get("image"),
            "env": sorted([var.get("name"), var.get("value") or None, var.get("secretRef") or None]
                          for var in container.get("env") or []),
            "cpu": float((container.get("resources") or {}).get("cpu") or 0),
            "memory": str((container.get("resources") or {}).get("memory") or "")
            .replace("1.0Gi", "1Gi"),
            "mounts": sorted(mount.get("mountPath") for mount in container.get("volumeMounts") or []),
            "probe": [(probe.get("httpGet") or {}).get("path")
                      for probe in container.get("probes") or []],
        } for container in template.get("containers") or []],
    }


def reconcile_app(settings: dict, name: str, body: dict, current: dict | None) -> dict:
    """Create or update the Container App with one PUT. Return it as Azure now holds it."""
    desired = normalized_app(body)
    if current is not None and normalized_app(current) == desired:
        console.done(f"Container App {console.value(name)} is unchanged; skipped the update.")
        return current
    verb = "update" if current else "create"
    with console.waiting(f"{verb[:-1]}ing: Container App {console.value(name)}"):
        run_quiet("rest", "--method", "put", "--url", app_url(settings, name),
                  "--body", json.dumps(body), retry_access=True, retry_internal=True)
        for _ in range(UPDATE_POLLS):
            resource = json.loads(run_quiet("rest", "--method", "get",
                                            "--url", app_url(settings, name)) or "{}")
            state = (resource.get("properties") or {}).get("provisioningState")
            if state in ("Failed", "Canceled"):
                fail(f"Azure could not {verb} Container App {console.value(name)} "
                     f"(provisioning state {console.value(state)})")
            if state == "Succeeded":
                return resource
            time.sleep(UPDATE_POLL_SECONDS)
        fail(f"Container App {console.value(name)} did not finish the {verb} after "
             f"{console.value(UPDATE_POLLS * UPDATE_POLL_SECONDS)} seconds (provisioning state "
             f"{console.value(state)})")


def registration(name: str) -> dict | None:
    """The Entra application pdt registered for this app, or None."""
    found = az_json("ad", "app", "list", "--display-name", name) or []
    return found[0] if found else None


def ensure_registration(name: str, url: str) -> tuple[str, str]:
    """The Entra application for the Microsoft sign-in: its client id and a new client secret."""
    uri = redirect_uri(url, "microsoft")
    existing = registration(name)
    if existing is None:
        console.step(f"registering application {console.value(name)} in Microsoft Entra")
        existing = az_json("ad", "app", "create", "--display-name", name,
                           "--sign-in-audience", "AzureADMyOrg",
                           "--web-redirect-uris", uri, "--enable-id-token-issuance", "true")
        if not existing:
            fail(f"could not register application {console.value(name)} in Microsoft Entra")
    else:
        run_quiet("ad", "app", "update", "--id", existing["appId"],
                  "--web-redirect-uris", uri, "--enable-id-token-issuance", "true")
    app_id = existing["appId"]
    if not az_json("ad", "sp", "show", "--id", app_id):
        run_quiet("ad", "sp", "create", "--id", app_id)
    secret = az_tsv("ad", "app", "credential", "reset", "--id", app_id, "--display-name", "pdt",
                    "--years", "2", "--query", "password")
    return app_id, secret


def configure_auth(settings: dict, app: dict, name: str, app_id: str | None) -> None:
    """Point built-in authentication at the sign-in provider, or turn it off."""
    rg = settings["resource_group"]
    where = ("--name", name, "--resource-group", rg)
    provider = web.auth_provider(app)
    if web.is_public(app):
        run_quiet("containerapp", "auth", "update", *where, "--enabled", "false", "--yes")
        return
    console.step(f"setting up {console.value(provider)} sign-in on {console.value(name)}")
    if provider == "microsoft":
        run_quiet("containerapp", "auth", "microsoft", "update", *where,
                  "--client-id", app_id, "--client-secret-name", MICROSOFT_SECRET,
                  "--tenant-id", settings["tenant"],
                  "--issuer", f"https://login.microsoftonline.com/{settings['tenant']}/v2.0",
                  "--yes")
        redirect = "azureactivedirectory"
    else:
        run_quiet("containerapp", "auth", "google", "update", *where,
                  "--client-id", os.environ[web.ENV_CLIENT_ID],
                  "--client-secret-name", GOOGLE_SECRET, "--yes")
        redirect = "google"
    run_quiet("containerapp", "auth", "update", *where, "--enabled", "true",
              "--unauthenticated-client-action", "RedirectToLoginPage",
              "--redirect-provider", redirect, "--require-https", "true", "--yes")


def set_ingress(settings: dict, app: dict, name: str, enabled: bool) -> None:
    where = ("--name", name, "--resource-group", settings["resource_group"])
    if enabled:
        run_quiet("containerapp", "ingress", "enable", *where, "--type", "external",
                  "--target-port", str(web.port(app)), "--transport", "auto",
                  slow=f"enabling: ingress of Container App {console.value(name)}")
    else:
        run_quiet("containerapp", "ingress", "disable", *where,
                  slow=f"disabling: ingress of Container App {console.value(name)}")


def auth_plan(app: dict, url: str, name: str) -> list[console.Markup]:
    provider = web.auth_provider(app)
    if web.is_public(app):
        return [console.Markup(f"serve {console.value(url or 'the app')} to everyone "
                               "(auth: public; no sign-in)")]
    lines = []
    if provider == "microsoft":
        lines.append(console.Markup(
            f"register application {console.value(name)} in your Microsoft Entra tenant with "
            f"redirect URI {console.value(redirect_uri(url, provider) if url else '(known after the environment exists)')}, "
            "and give built-in authentication its client id and a new client secret; only "
            "accounts of that tenant can sign in"))
    else:
        lines.append(console.Markup(
            f"give built-in authentication the Google OAuth client in "
            f"{console.value(web.ENV_CLIENT_ID)} and {console.value(web.ENV_CLIENT_SECRET)}; "
            f"register {console.value(redirect_uri(url, provider) if url else '<URL>/.auth/login/google/callback')} "
            "as its redirect URI in the Google Cloud console"))
    lines.append(console.Markup(
        "send every unauthenticated request to the sign-in page; the app sees the visitor in "
        f"{console.value('X-MS-CLIENT-PRINCIPAL-NAME')}"))
    for key in ("allowed_domains", "allowed_groups"):
        if app["auth"].get(key):
            lines.append(console.Markup(
                f"note: {console.value(key)} is not enforced by the gate on Azure yet; the app "
                "must check the header itself"))
    return lines


def web_cost(settings: dict, price_read, usage: tuple[int, int] | None,
             num_secrets: int, sidecar: bool) -> CostEstimate:
    try:
        unit, shown, converted = price_read.result()
    except Exception as exc:
        fail(f"could not calculate the required monthly cost estimate: "
             f"{console.escape(str(exc))}")
    cpu = APP_CPU + (SIDECAR_CPU if sidecar else 0)
    gib = float(APP_MEMORY.rstrip("Gi")) + (float(SIDECAR_MEMORY.rstrip("Gi")) if sidecar else 0)
    hourly = 3600 * (cpu * unit["vCPU"] + gib * unit["memory"])
    items = [(f"Container App: 0 replicas while idle ({cpu:g} vCPU / {gib:g} GiB per replica, "
              f"{hourly:.3f}/hour while one serves)", 0.0),
             ("Container Registry (Basic, shared)", unit["registry"] * 30.44)]
    if num_secrets:
        items.append(("Key Vault: 1 secret, read at each start", 0.0))
    if usage is not None:
        count, size = usage
        items.append((store_cost_label(count, size), size / 1024 ** 3 * unit["storage"]))
    return cost_estimate(settings["region"], items,
                         "excludes replica time, ACR storage, and Log Analytics ingestion",
                         shown, converted)


def deploy(app: dict, assume_yes: bool, plan_only: bool = False) -> int:
    cloud = build_in_cloud(app, "ACR Tasks", "linux/amd64")
    console.status("Checking your Azure sign-in...")
    settings = preflight(app, azure_settings(app))
    name = app["name"]
    resource_name = job_name(settings, name)
    values = gather_secrets(app)
    payload = json.dumps(values, sort_keys=True)
    sid = secret_name(name)
    rg = settings["resource_group"]
    sidecar = bool(app["storage_read"])
    store_needed = app["storage"] or sidecar

    console.status("Checking current state in Azure subscription "
                   f"{console.value(settings['subscription'])} "
                   f"({console.value(settings['region'])})...")
    locks = shared_locks(settings, lock_owner(name))
    store = store_settings(settings) if store_needed else None
    state = read_state(settings, resource_name, resource_name, sid, bool(values), locks, store,
                       held_token_store(settings, name, access_token(STORAGE_RESOURCE))
                       if store else None, regions.local_currency())
    current = app_resource(settings, resource_name)
    check_shared_names(settings, state["resources"])
    group = state["group"]
    require_managed(group, f"resource group {console.value(rg)}")
    registry = state["registry"]
    require_managed(registry, f"ACR {console.value(settings['registry'])}")
    environment = state["environment"]
    check_environment(settings, environment)
    environment_exists = environment is not None
    identity = state["identity"]
    require_managed(identity, f"managed identity {console.value(settings['identity'])}")
    logs_exist = shared_group_exists = False
    shared_group = None
    if settings["environment"].managed:
        shared_group = state["shared_group"]
        require_managed(shared_group,
                        f"resource group {console.value(settings['environment'].resource_group)}")
        shared_group_exists = shared_group is not None
        workspace = state["workspace"]
        require_managed(workspace,
                        f"Log Analytics workspace {console.value(settings['workspace'])}")
        logs_exist = workspace is not None
    arm_auth_enabled = acr_arm_auth_enabled(registry)
    if current and not owned_by(current, name):
        fail(f"Container App {console.value(resource_name)} already exists but is not owned by "
             f"PDT app {console.value(name)}; choose another resource group")
    missing_locks = state["missing_locks"]
    vault_exists, current_secret = secret_state(settings, sid, name, state["secret"])
    store_present, usage = False, None
    if store:
        store_found, store_used = state["store"]
        store_present = store_exists(store, store_found)
        usage = (store_used if store_present else (0, 0)) if app["storage"] else None
        if app["storage"]:
            note_if_unreadable(usage)
    url = site_url(resource_name, default_domain(environment))
    if web.auth_provider(app) == "google" and not web.is_public(app):
        for var in (web.ENV_CLIENT_ID, web.ENV_CLIENT_SECRET):
            if not os.environ.get(var, "").strip():
                fail(f"{console.value(var)} is not set; put the Google OAuth client's values in "
                     f"{console.value('.env')} and run the deploy again")

    image = f"{settings['registry']}.azurecr.io/{name}:latest"
    tags = (current or {}).get("tags") or {}
    actions = ["register required Azure resource providers"]
    actions += environment_actions(settings, environment_exists, logs_exist, shared_group_exists)
    actions.append(console.Markup(("use existing" if group else "create")
                                  + f" resource group {console.value(rg)}"))
    actions.append(console.Markup(("use existing" if registry else "create")
                                  + f" ACR {console.value(settings['registry'])} (Basic)"))
    actions.append(console.Markup(
        ("keep" if arm_auth_enabled else "enable")
        + f" ACR authentication-as-arm on {console.value(settings['registry'])} "
        "(required for managed-identity image pulls)"))
    for lock in locks:
        actions.append(console.Markup(
            f"create lock {console.value(lock.name)} on {lock.label} (keeps it while "
            f"{console.value(name)} is deployed)"
            if lock in missing_locks
            else f"use existing lock {console.value(lock.name)} on {lock.label}"))
    actions.append(console.Markup(("use existing" if identity else "create")
                                  + f" managed identity {console.value(settings['identity'])}"))
    actions.append(console.Markup(("use existing" if vault_exists else "create")
                                  + f" Key Vault {console.value(settings['vault'])} (RBAC)"))
    actions.append("ensure scoped Key Vault secret permissions for the deployer "
                   "and managed identity")
    if store and app["storage"]:
        actions += store_plan(store, store_present, name, resource_name)
    actions.append(image_action(
        app, console.Markup(f"build and push image {console.value(image)}"),
        "ACR Tasks" if cloud else ""))
    if sidecar:
        actions.append(console.Markup(
            f"build and push the pdt storage sidecar image {console.value(SYNC_IMAGE)} when the "
            "registry lacks this pdt's copy"))
        actions.append(console.Markup(
            f"run the sidecar next to the app; it copies the files of "
            f"{', '.join(console.value(other) for other in app['storage_read'])} to "
            f"{console.value(web.STORAGE_READ_DIR)} every minute, and the app's identity gets "
            f"{console.value(READ_ROLE)} on those folders"))
    actions += secret_actions(sid, values, current_secret, payload)
    if values:
        actions.append(console.Markup(f"allow {console.value(resource_name)} to update its own "
                                      f"Key Vault secret {console.value(sid)}"))
    actions.append(console.Markup(
        ("update, if it changed," if current else "create")
        + f" Container App {console.value(resource_name)}: HTTPS at "
        f"{console.value(url or '<app>.<environment domain>')}, port "
        f"{console.value(web.port(app))}, {console.value(MIN_REPLICAS)} to "
        f"{console.value(MAX_REPLICAS)} replicas, startup probe on "
        f"{console.value(web.health_path(app))}"
        + (" (paused: ingress disabled)" if app["pause"] else "")))
    actions += auth_plan(app, url, resource_name)
    cost = web_cost(settings, state["price_read"], usage, 1 if values else 0, sidecar)
    if plan_only:
        return show_plan(actions, cost)
    if not confirm(actions, assume_yes, cost):
        console.warn("Aborted; nothing was changed.")
        return DECLINED

    found = {"Microsoft.App": environment_exists or current is not None,
             "Microsoft.ContainerRegistry": registry is not None,
             "Microsoft.OperationalInsights": logs_exist,
             "Microsoft.KeyVault": vault_exists,
             "Microsoft.ManagedIdentity": identity is not None}
    ensure_environment(settings, environment_exists, logs_exist, shared_group)
    vault_id = ensure_group_and_vault(
        settings, tuple(name for name in (*COMMON_PROVIDERS, *PROVIDERS) if not found[name]),
        vault_exists, group)
    if registry is None:
        console.step(f"creating ACR {console.value(settings['registry'])}")
        run_quiet("acr", "create", "--name", settings["registry"],
                  "--resource-group", rg, "--location", settings["region"],
                  "--sku", "Basic", "--admin-enabled", "false",
                  "--tags", "managed-by=pdt",
                  slow=f"creating: ACR {console.value(settings['registry'])}")
    for lock in missing_locks:
        lock.create()
    if not identity:
        console.step(f"creating managed identity {console.value(settings['identity'])}")
        created = az_json("identity", "create", "--name", settings["identity"],
                          "--resource-group", rg, "--location", settings["region"],
                          "--tags", "managed-by=pdt")
        identity = created and {"id": created["id"],
                                "properties": {"principalId": created["principalId"]}}
    if not identity:
        fail(f"could not read managed identity {console.value(settings['identity'])}")
    identity_id = identity["id"]
    principal_id = identity["properties"]["principalId"]
    acr_id = resource_id(settings, "Microsoft.ContainerRegistry",
                         "registries", settings["registry"])
    assign_role(acr_id, principal_id, "AcrPull")
    assign_role(vault_id, principal_id, "Key Vault Secrets User")
    if store:
        ensure_store(settings, store, store_present)
    if not arm_auth_enabled:
        console.step(f"enabling ACR authentication-as-arm on {console.value(settings['registry'])}")
        enable_acr_arm_auth(settings["registry"])
    if not url:
        url = site_url(resource_name, default_domain(environment_resource(settings)))
        if not url:
            fail(f"could not read the default domain of Container Apps environment "
                 f"{console.value(settings['environment'])}")

    containers = (((current or {}).get("properties") or {}).get("template") or {}).get(
        "containers") or [{}]
    pinned = containers[0].get("image") or ""

    def image_current() -> bool:
        return az_json("acr", "manifest", "show", "--registry", settings["registry"],
                       "--name", pinned.rpartition("/")[2]) is not None

    def build(stage: Path) -> None:
        nonlocal pinned
        build_image(stage, settings, name, cloud)
        pinned = pushed_image(settings, name)

    fingerprint = ensure_image(app, image, "linux/amd64", "ACR Tasks" if cloud else "",
                               tags.get(BUILD_TAG), image_current, build)
    sync_image = sync_fingerprint = None
    if sidecar:
        sync_image, sync_fingerprint = ensure_sync_image(settings, cloud, tags.get(SYNC_TAG))
    secret_uri = ensure_secret(settings, sid, values, payload, current_secret, name)
    app_id = auth_secret = None
    if not web.is_public(app):
        if web.auth_provider(app) == "microsoft":
            app_id, auth_secret = ensure_registration(resource_name, url)
        else:
            auth_secret = os.environ[web.ENV_CLIENT_SECRET]
    console.step(f"reconciling Container App {console.value(resource_name)}")
    body = app_body(settings, app, resource_name, pinned, sync_image, identity_id, secret_uri,
                    store, fingerprint, sync_fingerprint or "", url, auth_secret)
    resource = reconcile_app(settings, resource_name, body, current)
    principal = (resource.get("identity") or {}).get("principalId")
    if not principal:
        fail(f"could not read the identity of Container App {console.value(resource_name)}")
    configure_auth(settings, app, resource_name, app_id)
    ingress_on = bool(((resource.get("properties") or {}).get("configuration") or {}).get("ingress"))
    if ingress_on == app["pause"]:
        set_ingress(settings, app, resource_name, not app["pause"])
    if secret_uri:
        if current_secret != payload:
            disable_old_secret_versions(settings, sid)
        assign_role(secret_scope(settings, sid), principal, SECRET_ROLE)
    if store and app["storage"]:
        assign_role(store["container_id"], principal, STORE_ROLE, condition=store_condition(name))
    if store and sidecar:
        assign_role(store["container_id"], principal, READ_ROLE,
                    condition=read_condition(sorted(app["storage_read"])))
    console.done(f"Deployed {console.value(name)}: {console.value(url)}")
    return 0


def ensure_sync_image(settings: dict, cloud: bool, deployed: str | None) -> tuple[str, str]:
    """Build and push the storage sidecar image unless the registry holds this pdt's copy.
    Returns the image by digest and its fingerprint."""
    stage = stage_sync_context()
    try:
        fingerprint = context_fingerprint(stage, "linux/amd64")
        exists = az_json("acr", "repository", "show", "--name", settings["registry"],
                         "--repository", SYNC_IMAGE) is not None
        if deployed == fingerprint and exists:
            console.done(f"Sidecar image {console.value(SYNC_IMAGE)} is unchanged; skipped the "
                         "build and push.")
        else:
            console.step(f"building the storage sidecar image {console.value(SYNC_IMAGE)}")
            build_image(stage, settings, SYNC_IMAGE, cloud)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return pushed_image(settings, SYNC_IMAGE), fingerprint


def revision_run(revision: dict) -> runs_cli.Run:
    props = revision.get("properties") or {}
    started = datetime.datetime.fromisoformat(props["createdTime"])
    active = bool(props.get("active"))
    state = str(props.get("runningState") or "")
    status = REVISION_STATUS.get(state, "failed") if active else "succeeded"
    return runs_cli.Run(str(revision.get("name") or ""), started, None if active else started,
                        status)


def list_runs(settings: dict, name: str) -> list[runs_cli.Run]:
    """One row per revision of the app, newest first; the active one is the running server."""
    revisions = az_json("containerapp", "revision", "list", "--name", name,
                        "--resource-group", settings["resource_group"]) or []
    found = [revision_run(revision) for revision in revisions]
    found.sort(key=lambda run: run.started, reverse=True)
    return found


def read_lines(settings: dict, name: str, revision: str,
               since: datetime.datetime | None = None) -> list[runs_cli.Line]:
    after = "" if since is None else (
        f"| where written >= datetime({since.astimezone(datetime.UTC):%Y-%m-%dT%H:%M:%S.%fZ}) ")
    rows = log_query(settings, f"ContainerAppConsoleLogs_CL | where ContainerAppName_s == '{name}' "
                               f"and RevisionName_s == '{revision}' | extend written = coalesce("
                               "column_ifexists('time_t', datetime(null)), TimeGenerated) "
                               f"{after}| project written, Log_s | order by written asc")
    return [runs_cli.parse_line(log, datetime.datetime.fromisoformat(written))
            for written, log in rows]


def app_page(settings: dict, name: str) -> str:
    return portal_url(settings, "resource" + resource_id(settings, "Microsoft.App",
                                                           "containerApps", name))


def runs(app: dict, settings: dict, rest: list[str]) -> int:
    name = job_name(settings, app["name"])
    return runs_cli.runs(lambda: list_runs(settings, name), app["name"], rest,
                         page=app_page(settings, name))


def logs(app: dict, settings: dict, rest: list[str]) -> int:
    name = job_name(settings, app["name"])
    return runs_cli.logs(lambda: list_runs(settings, name),
                         lambda run, since: read_lines(settings, name, run.id, since),
                         app["name"], rest, store="Azure Log Analytics", delay=runs_cli.LOG_DELAY,
                         hold=datetime.timedelta(seconds=150),
                         place=runs_cli.LogPlace("Log Analytics workspace",
                                                 f"{settings['workspace']}, by revision name",
                                                 "Revision", lambda runs: [run.id for run in runs],
                                                 lambda: app_page(settings, name),
                                                 lambda revision: app_page(settings, name)))


def pause(app: dict, settings: dict, paused: bool) -> int:
    name = job_name(settings, app["name"])
    if app_resource(settings, name) is None:
        fail(f"{console.value(app['name'])} has no Container App yet; run "
             f"{console.value('pdt deploy ' + app['name'])} first.")
    set_ingress(settings, app, name, not paused)
    console.done(f"{'Paused' if paused else 'Unpaused'} {console.value(app['name'])}: the ingress "
                 f"of Container App {console.value(name)} is "
                 f"{'disabled, so nothing reaches it and it scales to zero' if paused else 'enabled'}.")
    return 0


def start(app: dict, settings: dict, follow: bool = False) -> int:
    console.error(f"{console.value(app['name'])} is a web app; it runs all the time, so it has no "
                  f"run to start. {console.value(f'pdt deploy {app['name']}')} restarts it with "
                  "the deployed code.")
    return 1


def secrets(app: dict, settings: dict, action: str, assume_yes: bool,
            name: str | None = None) -> int:
    app_name = app["name"]
    sid = secret_name(app_name)
    resource_name = job_name(settings, app_name)
    _vault_exists, current = secret_state(
        settings, sid, app_name, secret_reads(settings, access_token(VAULT_RESOURCE), sid, True))

    def write(values: dict[str, str]) -> None:
        payload = json.dumps(values, sort_keys=True)
        secret_uri = ensure_secret(settings, sid, values, payload, current, app_name)
        identity_id = az_tsv("identity", "show", "--name", settings["identity"],
                             "--resource-group", settings["resource_group"], "--query", "id")
        run_quiet("containerapp", "secret", "set", "--name", resource_name,
                  "--resource-group", settings["resource_group"], "--secrets",
                  f"pdt-env=keyvaultref:{secret_uri},identityref:{identity_id}",
                  retry_access=True)
        disable_old_secret_versions(settings, sid)

    return run_secrets(action, app, current, write, assume_yes, name)


def environment_web_users(settings: dict) -> int:
    """Container Apps outside this project's group that run in the environment. The job's
    `environment_users` counts jobs only, so a destroy that may release the environment asks
    here too."""
    wanted = settings["environment"].resource_id(settings["subscription"]).lower()
    count = 0
    for item in arm_list(settings["token"], arm_url(
            f"/subscriptions/{settings['subscription']}/providers/Microsoft.App/containerApps"),
            ("containerapp", "list")) or []:
        if f"/resourcegroups/{settings['resource_group'].lower()}/" in str(item.get("id")).lower():
            continue
        if str((item.get("properties") or {}).get("managedEnvironmentId") or "").lower() == wanted:
            count += 1
    return count


def destroy(app: dict, assume_yes: bool) -> int:
    from pdt.deploy_azure_container_apps import (
        environment_release, release_actions, release_environment)
    from pdt.deploy_azure import (
        destroy_group, group_can_be_deleted, list_remaining, store_reads, store_usage)
    console.status("Checking your Azure sign-in...")
    settings = preflight(app, azure_settings(app))
    name = app["name"]
    resource_name = job_name(settings, name)
    sid = secret_name(name)
    rg = settings["resource_group"]
    token = settings["token"]
    group_id = f"/subscriptions/{settings['subscription']}/resourceGroups/{rg}"
    locks = shared_locks(settings, lock_owner(name))
    store = store_settings(settings) if app["storage"] or app["storage_read"] else None
    console.status("Checking current state in Azure subscription "
                   f"{console.value(settings['subscription'])} "
                   f"({console.value(settings['region'])})...")
    with console.waiting("reading: resources"):
        current = app_resource(settings, resource_name)
        group = arm_get(token, arm_url(group_id), ("group", "show", "--name", rg))
        resources = arm_list(token, arm_url(f"{group_id}/resources"),
                             ("resource", "list", "--resource-group", rg))
        held = [lock for lock in locks if lock.exists(token)]
        vault_token = access_token(VAULT_RESOURCE)
        vault, _secret, _versions = secret_reads(settings, vault_token, sid, False)
        secret_owned = vault is not None and managed_secret(
            secret_versions(settings, vault_token, sid), name)
        entra = registration(resource_name) if web.auth_provider(app) == "microsoft" else None
        others = other_pdt_apps(resources or [], name)
        deletable = group is None or group_can_be_deleted(group, resources, others)
        image_exists = False if deletable else has_image(settings, name, registry_resource(settings))
        store_present = store_exists(store, store_reads(token, store)) if store else False
        deployer = cli_credential_store(settings, name) if store_present and app["storage"] else None
        if deployer:
            warn_if_locked(deployer, name)
    managed = owned_by(current, name)
    if current and not managed:
        console.note(f"Container App {console.value(resource_name)} is not owned by this app; "
                     "keeping it")
    principal_id = ((current or {}).get("identity") or {}).get("principalId")
    actions = [console.Markup(f"remove lock {console.value(lock.name)} from {lock.label}")
               for lock in held]
    if store_present and managed and principal_id:
        if app["storage"]:
            actions.append(console.Markup(f"revoke {console.value(resource_name)}'s write access "
                                          f"to {console.value(f'{name}/')} in "
                                          f"{store_description(store)}"))
        if app["storage_read"]:
            actions.append(console.Markup(f"revoke {console.value(resource_name)}'s read access "
                                          f"to {', '.join(console.value(f'{other}/') for other in app['storage_read'])} "
                                          f"in {store_description(store)}"))
    if managed:
        actions.append(console.Markup(f"delete Container App {console.value(resource_name)}"))
    if entra:
        actions.append(console.Markup(f"delete the Microsoft Entra application "
                                      f"{console.value(resource_name)}"))
    release = None
    if deletable:
        if group is not None:
            actions += [
                console.Markup(f"delete resource group {console.value(rg)} and everything in "
                               "it: the shared ACR (with images), managed identity, and Key Vault"),
                console.Markup(f"purge the soft-deleted Key Vault "
                               f"{console.value(settings['vault'])}"),
            ]
        release = environment_release(settings)
        if release.environment and environment_web_users(settings):
            release = type(release)(note=f"Container Apps environment "
                                         f"{console.value(settings['environment'])} still runs "
                                         "web apps of other projects; keeping it")
        actions += release_actions(settings, release)
        if release.note:
            console.note(release.note)
    else:
        if image_exists:
            actions.append(console.Markup(f"delete image repository {console.value(name)} from ACR "
                                          f"{console.value(settings['registry'])}"))
        if secret_owned:
            actions.append(console.Markup(f"delete and purge Key Vault secret {console.value(sid)}"))
    if not actions:
        console.done(f"Nothing owned by {console.value(name)} to remove.")
        return 0
    if not confirm(actions, assume_yes):
        console.warn("Aborted; nothing was changed.")
        return DECLINED
    for lock in held:
        lock.remove()
    if store_present and managed and principal_id:
        if app["storage"]:
            revoke_role(store["container_id"], principal_id, STORE_ROLE)
        if app["storage_read"]:
            revoke_role(store["container_id"], principal_id, READ_ROLE)
    if managed:
        if secret_owned and principal_id:
            revoke_role(secret_scope(settings, sid), principal_id, SECRET_ROLE)
        run_quiet("containerapp", "delete", "--name", resource_name, "--resource-group", rg,
                  "--yes", slow=f"deleting: Container App {console.value(resource_name)}")
    if entra:
        run_quiet("ad", "app", "delete", "--id", entra["appId"])
    if deletable:
        if group is not None and not destroy_group(settings, name):
            settings["token"] = access_token()
            if has_image(settings, name, registry_resource(settings)):
                run_quiet("acr", "repository", "delete", "--name", settings["registry"],
                          "--repository", name, "--yes",
                          slow=f"deleting: ACR repository {console.value(name)}")
            if secret_owned:
                purge_secret(settings, sid)
            list_remaining(rg)
        else:
            release_environment(settings, release)
    else:
        if image_exists:
            run_quiet("acr", "repository", "delete", "--name", settings["registry"],
                      "--repository", name, "--yes",
                      slow=f"deleting: ACR repository {console.value(name)}")
        if secret_owned:
            purge_secret(settings, sid)
        report_shared_kept(rg, others)
    if deployer:
        usage = store_usage(deployer)
        if not note_if_unreadable(usage):
            console.say(store_kept_line(store_description(store), usage[0], name))
    return 0


def command(app: dict, name: str, rest: list[str], assume_yes: bool, plan_only: bool) -> int:
    """One provider command for a web app; `deploy_azure.run_command` calls it."""
    if name == "secrets":
        return secrets(app, preflight(app, azure_settings(app)), rest[0], assume_yes, *rest[1:])
    if name == "runs":
        return runs(app, preflight(app, azure_settings(app)), rest)
    if name == "logs":
        return logs(app, preflight(app, azure_settings(app)), rest)
    if name in ("pause", "unpause"):
        return pause(app, preflight(app, azure_settings(app)), name == "pause")
    if name == "start":
        return start(app, preflight(app, azure_settings(app)), "--follow" in rest)
    if name == "deploy":
        return deploy(app, assume_yes, plan_only)
    return destroy(app, assume_yes)
