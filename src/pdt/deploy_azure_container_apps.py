"""Deploy an app as a scheduled Azure Container Apps Job.

Entered through
deploy_azure.py, which owns the uv script header, login, and Key Vault.
The resource group, ACR, Key Vault, and user-assigned identity are shared
by the project's apps. The Container Apps environment and its Log
Analytics workspace are shared by every pdt project in the subscription,
one environment per region, unless the user names an environment of their
own. Each app owns one tagged job, named by `job_name`. A job named the
old way, by `legacy_job_name`, is deleted on the next deploy of its app.

The job holds DEPLOY_TAG and SECRET_TAG (`deploy_common.target_labels`),
which deploy removes before its first write and writes as its last step, in
a PATCH of the tags alone, so Azure starts no update of the job. A deploy
that finds the tags it would write stops after one read of the job and
changes nothing. When only the env values
changed, deploy writes the Key Vault secret and the tags and nothing else,
because the job reads its secret at the start of each run.

The shared identity pulls the image and reads the app's Key Vault
secret. Each job's own system-assigned identity holds the grants that
name one app: its secret, and its folder of the data store.

A deploy holds a CanNotDelete lock per app on the environment and on the
ACR from before the image build until the job exists (`shared_locks`), so a
destroy of another app that runs meanwhile cannot delete either; Azure
refuses the delete while a lock exists, and destroy reports the refusal as
"kept". After the deploy the job itself keeps both: destroy re-reads
`environment_users` and the project group right before it deletes them. A
lock for the app's whole life would stop a deploy at Azure's limit of 20
locks on one resource. A deploy that fails leaves its locks and no deploy
tags, so the next deploy of the app, or its destroy, removes them. The project lock sits on the ACR rather than on the
resource group, because a group lock is inherited by every resource in it
and would stop a sibling app from deleting its own job; a locked ACR still
blocks `az group delete`. The lock on the environment carries the
project's resource group in its name, because two projects can each have
an app of the same name.

When Docker on this computer cannot build the image (`build_in_cloud`), an
ACR Tasks quick build (`az acr build`) builds it from the same staged
context and pushes it to the project's ACR. It needs no Azure resource
beyond the ACR: the build runs on Azure's shared agents, and its run
record and log stay in the registry, so destroy removes them with it.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime
import gzip
import hashlib
import http.client
import json
import os
import re
import shutil
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Callable, Iterator

from pdt import config, console, lifecycle, regions, runs_cli, sizes
from pdt.deploy import DECLINED, confirm, show_plan
from pdt.deploy_azure import (
    COMMON_PROVIDERS, ENVIRONMENT_TYPE, GRANT_NAME, JOBS_API_VERSION, MANAGEMENT_API, READ_OPENER,
    RECENT_RUNS, ROLE_IDS, ROLES_API_VERSION, SECRET_ROLE, START_ROLE,
    STORAGE_RESOURCE, STORE_ROLE, VAULT_RESOURCE, access_token, arm_get, arm_list, arm_url,
    assign_role, az, az_json, az_tsv,
    azure_settings, check_condition_size, check_shared_names, clean_name, cli_credential_store, cost_estimate,
    deleted_vault, delete_unless_locked,
    destroy_group, disable_secret_version, exchange_rate, ensure_group, ensure_group_and_vault,
    ensure_secret, ensure_store, ensure_workspace, granted_secret_value, group_can_be_deleted,
    held_token_store, kept_group_deletes, list_remaining,
    managed_by_pdt, note_if_unreadable, other_pdt_apps, owned_by, preflight,
    portal_url, purge_secret, purge_vault, report_shared_kept, refuse_profile_change, require_managed,
    resource_id, retail_price,
    ReadError, read_json, read_roles, retained, revoke_role, run_basis, run_quiet, secret_actions, secret_name,
    secret_owned, secret_reads, secret_scope, secret_state, set_key_vault_secret,
    store_condition, store_description, store_exists, store_plan, store_reads, store_settings,
    store_url, store_usage, workspace_keys, workspace_resource,
)
from pdt.deploy_common import (
    BUILD_TAG, DEPLOY_TAG, SECRET_TAG, CostEstimate, build_in_cloud, cancel_registration,
    convert_from_usd, ensure_image, fail, gather_secrets, held_registration, ignore_sigterm,
    image_action, job_target, keep_paused, keeps_secret, make_registration, only_secrets_changed,
    reads_registration, registration_secrets, report_cloud_name, report_job_page,
    require_start_jobs, run_build, run_secrets, secret_contents, skip_unchanged, ssh_build_args,
    stop_on_sigterm, store_cost_label, store_kept_line, target_labels, warn_if_locked)

PROVIDERS = ("Microsoft.App", "Microsoft.ContainerRegistry",
             "Microsoft.OperationalInsights")
# A job update takes a few seconds; `az containerapp job update` waits a fixed 15.
JOB_UPDATE_POLLS = 150
JOB_UPDATE_POLL_SECONDS = 2
QUOTA_HINT = (
    "This subscription's quota of Container Apps environments is used up. pdt "
    "shares one environment between every pdt project in a subscription and "
    "region.\n"
    "Either set platform.environment: <resource-group>/<name> in pdt.yml to an "
    "environment you already have, or request a quota increase for Container "
    "Apps environments in the Azure portal (Subscriptions > Usage + quotas).")


def build_image(stage: Path, settings: dict, image_name: str, cloud: bool) -> None:
    registry = settings["registry"]
    if cloud:
        cloud_build(settings, stage, image_name)
        return
    image = f"{registry}.azurecr.io/{image_name}:latest"
    login = json.loads(run_quiet("acr", "login", "--name", registry, "--expose-token"))
    run_build(["docker", "login", "--username", "00000000-0000-0000-0000-000000000000",
               "--password-stdin", login["loginServer"]], data=login["accessToken"],
              quiet=True)
    run_build(["docker", "build", "--platform", "linux/amd64", *ssh_build_args(),
               "-t", image, str(stage)])
    run_build(["docker", "push", image])


# A Basic registry has no policy that deletes an old image, so each deploy deletes the manifests
# with no tag that are this old. A new build takes the tag `latest` from the image before it.
IMAGE_KEEP = datetime.timedelta(days=7)
# What a manifest read accepts: an index, as a Docker build pushes, or one image's manifest.
MANIFEST_TYPES = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json"))


def registry_reader(settings: dict, repository: str) -> Callable[[str], dict | None]:
    """A read of a path of the ACR's own API for `repository`, which answers None when the ACR
    does not hold it.

    The token for the ACR comes from the ARM token in two requests (the exchange and the
    token endpoints of "Azure Container Registry authentication with tokens"). `az acr
    manifest show` makes the same requests after it lists every resource of the subscription
    to find the registry, which took 1 to 5 seconds a call.
    """
    server = f"{settings['registry']}.azurecr.io"
    command = ("acr", "manifest", "show", "--registry", settings["registry"])
    access = registry_token(settings, repository, "pull,metadata_read")
    return lambda path: read_json(urllib.request.Request(f"https://{server}{path}", headers={
        "Authorization": f"Bearer {access}", "Accept": MANIFEST_TYPES}), command)


def registry_token(settings: dict, repository: str, actions: str) -> str:
    server = f"{settings['registry']}.azurecr.io"
    command = ("acr", "manifest", "show", "--registry", settings["registry"])

    def token(endpoint: str, **fields: str) -> str:
        form = urllib.parse.urlencode({"service": server, **fields}).encode()
        answer = read_json(urllib.request.Request(f"https://{server}/oauth2/{endpoint}", form),
                           command) or {}
        return answer.get("refresh_token") or answer.get("access_token") or ""

    refresh = token("exchange", grant_type="access_token", tenant=settings["tenant"],
                    access_token=settings["token"])
    return token("token", grant_type="refresh_token", refresh_token=refresh,
                 scope=f"repository:{repository}:{actions}")


def old_images(manifests: list[dict], kept: set[str], now: datetime.datetime) -> list[str]:
    """The digests of the manifests with no tag that are IMAGE_KEEP old or more, but for `kept`."""
    old = []
    for manifest in manifests:
        created = datetime.datetime.fromisoformat(
            manifest["createdTime"][:19]).replace(tzinfo=datetime.UTC)
        if (not manifest.get("tags") and manifest["digest"] not in kept
                and now - created >= IMAGE_KEEP
                and (manifest.get("changeableAttributes") or {}).get("deleteEnabled", True)):
            old.append(manifest["digest"])
    return old


def delete_old_images(settings: dict, image_name: str, pinned: str) -> None:
    """Delete the old images of the app from the ACR. The manifest of the tag `latest`, each
    manifest that it names, and the image that the job runs stay.

    A failed request stops the clean-up and not the deploy: the job already runs the new image.
    """
    registry = settings["registry"]
    try:
        read = registry_reader(settings, image_name)
        latest = read(f"/v2/{image_name}/manifests/latest") or {}
        kept = {entry["digest"] for entry in latest.get("manifests") or []}
        kept.add(pinned.rpartition("@")[2])
        listed = read(f"/acr/v1/{image_name}/_manifests?orderby=timeasc") or {}
        old = old_images(listed.get("manifests") or [], kept, datetime.datetime.now(datetime.UTC))
        if not old:
            return
        console.step(f"deleting {console.value(len(old))} old image manifest(s) of "
                     f"{console.value(image_name)} from "
                     f"ACR {console.value(registry)}")
        access = registry_token(settings, image_name, "delete")
        for digest in old:
            request = urllib.request.Request(
                f"https://{registry}.azurecr.io/v2/{image_name}/manifests/{digest}",
                method="DELETE", headers={"Authorization": f"Bearer {access}"})
            READ_OPENER.open(request, timeout=30).close()
    except (ReadError, OSError) as exc:
        console.note(f"ACR {console.value(registry)} kept the old images of "
                     f"{console.value(image_name)}: {console.escape(str(exc))}")


def pushed_image(settings: dict, image_name: str) -> str:
    """The image the job runs, by the digest of its linux/amd64 manifest.

    A Docker build pushes an index whose attestation changes on every build, so the
    digest of `:latest` changes with no change to the image; the platform manifest's
    digest changes only with the image. A build that pushes no index has its tag's digest.
    """
    registry = settings["registry"]
    read = registry_reader(settings, image_name)
    manifest = read(f"/v2/{image_name}/manifests/latest") or {}
    digests = [entry["digest"] for entry in manifest.get("manifests") or []
               if (entry.get("platform") or {}).get("architecture") == "amd64"]
    digest = digests[0] if digests else (
        (read(f"/acr/v1/{image_name}/_tags/latest") or {}).get("tag") or {}).get("digest")
    if not digest:
        fail(f"ACR {console.value(registry)} holds no image {console.value(image_name)}:latest "
             "after the build")
    return f"{registry}.azurecr.io/{image_name}@{digest}"


ACR_TASKS_ROLE = "Container Registry Tasks Contributor"
DENIED_ACTION = re.compile(r"perform action '([^']+)'")


def cloud_build(settings: dict, stage: Path, image_name: str) -> None:
    """Build and push the image with an ACR Tasks quick build, showing its log as it runs.

    `az acr build` prints the log with print(). A Windows console or pipe in a legacy code
    page cannot encode every character of it, and the UnicodeEncodeError would stop the
    command while the build goes on (Azure/azure-cli#7011, #22301), so stdout replaces such
    a character for the length of the build. `--no-format` keeps colorama from replacing
    sys.stdout for the rest of the deploy.
    """
    registry, rg = settings["registry"], settings["resource_group"]
    errors = getattr(sys.stdout, "errors", None)
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure:
        reconfigure(errors="replace")
    try:
        proc = az("acr", "build", "--registry", registry, "--resource-group", rg,
                  "--image", f"{image_name}:latest", "--platform", "linux/amd64",
                  "--no-format", str(stage))
    finally:
        if reconfigure:
            reconfigure(errors=errors)
    if proc.returncode == 0:
        return
    error = proc.stderr.strip()
    if "tasksoperationsnotallowed" in error.lower():
        fail(f"Azure does not run ACR Tasks builds in subscription "
             f"{console.value(settings['subscription'])}. Azure pauses ACR Tasks for "
             "subscriptions on free credits, such as Free Trial and Azure for Students. Start "
             "Docker on this computer and run the same command again to build the image there, "
             "or upgrade the subscription to pay-as-you-go in the Azure portal.")
    denied = DENIED_ACTION.search(error)
    if denied or "authorizationfailed" in error.lower():
        acr_id = resource_id(settings, "Microsoft.ContainerRegistry", "registries", registry)
        command = (f"pdt az role assignment create --assignee-object-id "
                   f"{settings['deployer_object_id']} --assignee-principal-type "
                   f"{settings['deployer_principal_type']} --role \"{ACR_TASKS_ROLE}\" "
                   f"--scope {acr_id}")
        fail(f"Your Azure sign-in has no permission to build images with ACR Tasks on ACR "
             f"{console.value(registry)}"
             + (f" (Azure refused {console.value(denied.group(1))})" if denied else "")
             + f". Add the role {console.value(ACR_TASKS_ROLE)} on the registry: "
             f"{console.value(command)}. The command needs the Owner or Role Based Access "
             "Control Administrator role. Or start Docker on this computer and run the same "
             "command again to build the image there.")
    if error:
        console.say(console.escape(error))
    fail(f"{console.value('pdt az acr build')} failed; the build log and the error above say why")


def acr_arm_auth_enabled(registry: dict | None) -> bool:
    properties = (registry or {}).get("properties") or {}
    policy = (properties.get("policies") or {}).get("azureADAuthenticationAsArmPolicy")
    return str((policy or {}).get("status") or "").lower() == "enabled"


def enable_acr_arm_auth(registry: str) -> None:
    # Container Apps managed-identity pulls require ACR ARM audience tokens.
    run_quiet("acr", "config", "authentication-as-arm", "update",
              "--registry", registry, "--status", "enabled")


def job_history_url(settings: dict[str, str], job: str) -> str:
    return portal_url(settings, "resource" + resource_id(settings, "Microsoft.App", "jobs", job)
                      + "/executionHistory")


def logs_query_url(settings: dict, job: str, execution: str = "") -> str:
    workspace = (f"/subscriptions/{settings['subscription']}/resourceGroups/"
                 f"{settings['environment'].resource_group}/providers/"
                 f"Microsoft.OperationalInsights/workspaces/{settings['workspace']}")
    query = (f"ContainerAppConsoleLogs_CL | where ContainerJobName_s == '{job}'"
             + (f" and ContainerGroupName_s startswith '{execution}'" if execution else "")
             + " | project TimeGenerated, ContainerGroupName_s, Log_s | order by TimeGenerated asc")
    now = datetime.datetime.now(datetime.UTC)
    span = f"{now - datetime.timedelta(days=30):%Y-%m-%dT%H:%M:%SZ}/{now:%Y-%m-%dT%H:%M:%SZ}"
    return portal_url(
        settings, "blade/Microsoft_OperationsManagementSuite_Workspace/"
        "AnalyticsBlade/initiator/AnalyticsShareLinkToQuery/isQueryEditorVisible/true/scope/"
        + urllib.parse.quote(json.dumps({"resources": [{"resourceId": workspace}]}), safe="")
        + "/query/"
        + urllib.parse.quote(base64.b64encode(gzip.compress(query.encode())).decode(), safe="")
        + "/isQueryBase64Compressed/true/timespan/" + urllib.parse.quote(span, safe=""))


def _activity_error(status_message) -> dict:
    if isinstance(status_message, str):
        try:
            status_message = json.loads(status_message)
        except (TypeError, ValueError):
            return {}
    if not isinstance(status_message, dict):
        return {}
    error = status_message.get("error")
    if not isinstance(error, dict):
        error = status_message
    summary = {key: error[key] for key in ("code", "message")
               if isinstance(error.get(key), str)}
    details = error.get("details")
    if isinstance(details, list):
        summary["details"] = [
            {key: item[key] for key in ("code", "message")
             if isinstance(item, dict) and isinstance(item.get(key), str)}
            for item in details if isinstance(item, dict)
        ]
    return summary


def report_job_failure(settings: dict[str, str], job: str) -> None:
    timestamp = datetime.datetime.now(datetime.UTC).isoformat()
    job_id = resource_id(settings, "Microsoft.App", "jobs", job)
    console.heading("Azure Container Apps failure diagnostics:")
    console.bullet(f"resource group: {console.value(settings['resource_group'])}")
    console.bullet(f"job: {console.value(job)}")
    console.bullet(f"resource: {console.value(job_id)}")
    console.bullet(f"diagnostic time (UTC): {timestamp}")

    try:
        data = az_json(
            "containerapp", "job", "show", "--name", job,
            "--resource-group", settings["resource_group"], "--subscription",
            settings["subscription"], "--query",
            "{id:id,name:name,provisioningState:properties.provisioningState,"
            "environmentId:properties.environmentId,identityType:identity.type,"
            "userAssignedIdentities:identity.userAssignedIdentities,tags:tags}",
            refused_is_missing=True)
    except Exception:
        data = None
    if not isinstance(data, dict):
        console.note("job state is unavailable")
    else:
        tags = data.get("tags") or {}
        if not isinstance(tags, dict):
            tags = {}
        tags = {key: tags[key] for key in ("managed-by", "pdt-app")
                if key in tags}
        identities = data.get("userAssignedIdentities") or {}
        if not isinstance(identities, dict):
            identities = {}
        console.bullet(console.escape(f"provisioning state: {data.get('provisioningState')}"))
        console.bullet(console.escape(f"environment: {data.get('environmentId')}"))
        console.bullet(console.escape(f"identity type: {data.get('identityType')}"))
        console.bullet(console.escape(f"user assigned identities: {list(identities)}"))
        console.bullet(console.escape(f"owned tags: {tags}"))

    try:
        events = az_json(
            "monitor", "activity-log", "list", "--resource-group",
            settings["resource_group"], "--subscription", settings["subscription"],
            "--offset", "1h", "--query",
            "[].{eventTimestamp:eventTimestamp,operationName:operationName.value,"
            "status:status.value,subStatus:subStatus.value,correlationId:"
            "correlationId,resourceId:resourceId,statusMessage:properties.statusMessage}",
            refused_is_missing=True)
    except Exception:
        events = None
    if not isinstance(events, list):
        console.note("activity log is unavailable")
        return
    matching = [event for event in events if isinstance(event, dict)
                and str(event.get("resourceId") or "").lower() == job_id.lower()]
    matching.sort(key=lambda event: str(event.get("eventTimestamp") or ""), reverse=True)
    if not matching:
        console.note("no recent activity log events matched this job")
        return
    for event in matching[:5]:
        console.bullet(console.escape(
            f"activity: {event.get('eventTimestamp')} "
            f"{event.get('operationName')} {event.get('status')} "
            f"{event.get('subStatus')} correlation {event.get('correlationId')} "
            f"error {_activity_error(event.get('statusMessage'))}"))


def set_job_secret(job: str, rg: str, secret_uri: str, identity_id: str) -> None:
    run_quiet(
        "containerapp", "job", "secret", "set", "--name", job,
        "--resource-group", rg, "--secrets",
        f"pdt-env=keyvaultref:{secret_uri},identityref:{identity_id}",
        retry_access=True)


def azure_memory(size: sizes.Size) -> str:
    """"1.0Gi" for 1024 MiB, as `az containerapp` takes it."""
    return f"{Decimal(size.memory_mib) / 1024:.1f}Gi"


def job_body(registry: str, job: str, image: str, cron: str, identity_id: str,
             secret_uri: str | None, storage_url: str | None, app_name: str,
             fingerprint: str, size: sizes.Size,
             read_urls: dict[str, str] | None = None,
             start_targets: dict[str, dict] | None = None) -> dict:
    """The parts of the job resource that deploy sets, as the resource manager API takes them."""
    env = []
    if secret_uri:
        env.append({"name": "PDT_ENV_JSON", "secretRef": "pdt-env"})
        env.append({"name": "PDT_ENV_SECRET_RESOURCE", "value": secret_uri})
    if storage_url:
        env.append({"name": "PDT_STORAGE_URL", "value": storage_url})
    if read_urls:
        env.append({"name": "PDT_STORAGE_READ_URLS", "value": json.dumps(read_urls, sort_keys=True)})
    if start_targets:
        env.append({"name": "PDT_START_TARGETS",
                    "value": json.dumps(start_targets, sort_keys=True)})
    secrets = [{"name": "pdt-env", "keyVaultUrl": secret_uri, "identity": identity_id}]
    return {
        "identity": {"type": "SystemAssigned,UserAssigned",
                     "userAssignedIdentities": {identity_id: {}}},
        "tags": job_tags(app_name, fingerprint),
        "properties": {
            "configuration": {
                "triggerType": "Schedule", "replicaTimeout": 1800, "replicaRetryLimit": 0,
                "scheduleTriggerConfig": {"cronExpression": cron, "parallelism": 1,
                                          "replicaCompletionCount": 1},
                "registries": [{"server": f"{registry}.azurecr.io", "identity": identity_id}],
                "secrets": secrets if secret_uri else [],
            },
            "template": {"containers": [{
                "name": job, "image": image, "env": env,
                # The resource manager API takes the vCPU count as a JSON number.
                "resources": {"cpu": float(size.cpu), "memory": azure_memory(size)},
            }]},
        },
    }


def quantity(value, unit: str = ""):
    """0.5 for "0.5", 1.0 for "1Gi" or "1.0Gi"; any other value as it is."""
    match = re.fullmatch(rf"(\d+(?:\.\d+)?){unit}", str(value))
    return float(match.group(1)) if match else value


def normalized_job(resource: dict) -> dict:
    """What `job_body` sets, read from a job or a body in one form, so equal settings compare equal.

    Azure returns a resource id in another case, "1Gi" for "1.0Gi", 0.5 for "0.5", and
    "SystemAssigned, UserAssigned" for "SystemAssigned,UserAssigned". Any other difference
    compares unequal, so deploy writes the job.
    """
    identity = resource.get("identity") or {}
    properties = resource.get("properties") or {}
    configuration = properties.get("configuration") or {}
    schedule = configuration.get("scheduleTriggerConfig") or {}
    return {
        "identity": sorted(part.strip() for part in (identity.get("type") or "").split(",")),
        "user_identities": sorted(key.lower() for key in identity.get("userAssignedIdentities") or {}),
        "tags": without_target(resource.get("tags") or {}),
        "trigger": configuration.get("triggerType"),
        "replica_timeout": configuration.get("replicaTimeout"),
        "retry_limit": configuration.get("replicaRetryLimit"),
        "schedule": [schedule.get("cronExpression"), schedule.get("parallelism"),
                     schedule.get("replicaCompletionCount")],
        "registries": [[registry.get("server"), (registry.get("identity") or "").lower()]
                       for registry in configuration.get("registries") or []],
        "secrets": [[secret.get("name"), secret.get("keyVaultUrl"),
                     (secret.get("identity") or "").lower()]
                    for secret in configuration.get("secrets") or []],
        "containers": [{
            "name": container.get("name"),
            "image": container.get("image"),
            "env": [[var.get("name"), var.get("value") or None, var.get("secretRef") or None]
                    for var in container.get("env") or []],
            "cpu": quantity((container.get("resources") or {}).get("cpu")),
            "memory": quantity((container.get("resources") or {}).get("memory"), "Gi"),
        } for container in (properties.get("template") or {}).get("containers") or []],
    }


def reconcile_job(settings: dict[str, str], job: str, image: str, cron: str,
                  identity_id: str, secret_uri: str | None, storage_url: str | None,
                  current: dict | None, app_name: str, fingerprint: str,
                  size: sizes.Size,
                  read_urls: dict[str, str] | None = None,
                  start_targets: dict[str, dict] | None = None) -> dict | None:
    """Create or update the job. Return it as Azure now holds it, or None after a create."""
    rg = settings["resource_group"]
    body = job_body(settings["registry"], job, image, cron, identity_id, secret_uri,
                    storage_url, app_name, fingerprint, size, read_urls, start_targets)
    if current is None:
        env = body["properties"]["template"]["containers"][0]["env"]
        args = [
            "containerapp", "job", "create",
            "--name", job, "--resource-group", rg, "--image", image,
            "--cron-expression", cron, "--cpu", size.cpu_text(), "--memory", azure_memory(size),
            "--replica-timeout", "1800", "--replica-retry-limit", "0",
            "--parallelism", "1", "--replica-completion-count", "1",
            "--tags", "managed-by=pdt", f"pdt-app={app_name}", f"{BUILD_TAG}={fingerprint}",
            "--environment", settings["environment"].resource_id(settings["subscription"]),
            "--trigger-type", "Schedule",
            "--mi-system-assigned", "--mi-user-assigned", identity_id,
            "--registry-server", f"{settings['registry']}.azurecr.io",
            "--registry-identity", identity_id,
        ]
        if secret_uri:
            args += [
                "--secrets",
                f"pdt-env=keyvaultref:{secret_uri},identityref:{identity_id}",
            ]
        if env:
            args += ["--env-vars", *(f"{var['name']}=secretref:{var['secretRef']}"
                                     if "secretRef" in var else f"{var['name']}={var['value']}"
                                     for var in env)]
        run_quiet(*args, retry_access=True, retry_internal=True,
                  slow=f"creating: Container Apps Job {console.value(job)}")
        return None

    desired = normalized_job(body)
    if normalized_job(current) == desired:
        console.done(f"Container Apps Job {console.value(job)} is unchanged; skipped the update.")
        return current
    with console.waiting(f"updating: Container Apps Job {console.value(job)}"):
        run_quiet("rest", "--method", "patch", "--url", job_url(settings, job),
                  "--body", json.dumps(body), retry_access=True)
        for _ in range(JOB_UPDATE_POLLS):
            resource = job_resource(settings, job)
            state = (resource.get("properties") or {}).get("provisioningState")
            if state in ("Failed", "Canceled"):
                fail(f"Azure could not update Container Apps Job {console.value(job)} "
                     f"(provisioning state {console.value(state)})")
            if state == "Succeeded" and normalized_job(resource) == desired:
                return resource
            time.sleep(JOB_UPDATE_POLL_SECONDS)
        differ = [key for key, value in normalized_job(resource).items() if value != desired[key]]
        fail(f"Container Apps Job {console.value(job)} did not show the update after "
             f"{console.value(JOB_UPDATE_POLLS * JOB_UPDATE_POLL_SECONDS)} seconds: provisioning "
             f"state {console.value(state)}, settings that differ: "
             f"{console.value(', '.join(differ))}")


def job_principal_id(job: str, rg: str) -> str:
    current = az_json("containerapp", "job", "show", "--name", job,
                      "--resource-group", rg)
    principal = ((current or {}).get("identity") or {}).get("principalId")
    if not principal:
        fail(f"could not read the identity of Container Apps Job {console.value(job)}")
    return principal


def average_run_seconds(executions: list) -> float | None:
    durations = []
    for execution in executions[:RECENT_RUNS]:
        props = execution.get("properties") or {}
        start = props.get("startTime")
        end = props.get("endTime")
        if start and end:
            begun = datetime.datetime.fromisoformat(start)
            done = datetime.datetime.fromisoformat(end)
            durations.append((done - begun).total_seconds())
    if not durations:
        return None
    return sum(durations) / len(durations)


LOG_ANALYTICS_API = "https://api.loganalytics.io"
# A running execution's replicas, and the token for the job's log stream, exist only
# in this preview api-version, the one `az containerapp job logs show` uses.
LOG_STREAM_API_VERSION = "2023-11-02-preview"
# One line of the log stream: the container runtime's time, stdout or stderr, F for a
# whole line or P for part of a long one, and the text the container wrote.
STREAM_LINE = re.compile(r"(\S+Z) (stdout|stderr) ([FP]) ?(.*)")
# A quiet container sends nothing; after this many seconds pdt opens the stream again.
STREAM_TIMEOUT = 60
# The actions the log stream needs. The built-in roles that hold getAuthToken also hold
# listSecrets, which reads the job's secrets
# (https://learn.microsoft.com/en-us/azure/container-apps/jobs#permissions).
STREAM_ACTIONS = ("Microsoft.App/jobs/read", "Microsoft.App/jobs/executions/read",
                  "Microsoft.App/jobs/execution/read", "Microsoft.App/jobs/getAuthToken/action")
# The built-in role, and the one action, that let an account query a workspace
# (https://learn.microsoft.com/en-us/azure/azure-monitor/logs/manage-access).
QUERY_ROLE = "Log Analytics Reader"
QUERY_ACTION = "Microsoft.OperationalInsights/workspaces/query/read"
DENIED_ACTION = re.compile(r"perform action '([^']+)'")
EXIT_CODE = re.compile(r"exit code '(\d+)'")
RUN_STATUS = {"Succeeded": "succeeded", "Running": "running", "Processing": "running"}


def execution_run(execution: dict) -> runs_cli.Run:
    props = execution.get("properties") or {}
    started = datetime.datetime.fromisoformat(props["startTime"])
    end = props.get("endTime")
    ended = datetime.datetime.fromisoformat(end) if end else None
    status = RUN_STATUS.get(str(props.get("status") or ""), "failed")
    return runs_cli.Run(str(execution.get("name") or ""), started, ended, status)


def list_runs(settings: dict, job: str, required: bool = False) -> list[runs_cli.Run]:
    command = ("containerapp", "job", "execution", "list", "--name", job,
               "--resource-group", settings["resource_group"])
    execs = (json.loads(run_quiet(*command, "--output", "json") or "null") if required
             else az_json(*command)) or []
    found = [execution_run(execution) for execution in execs
             if (execution.get("properties") or {}).get("startTime")]
    found.sort(key=lambda run: run.started, reverse=True)
    if not found:
        return found
    # The platform's own record: "Container 'x' was terminated with exit code '1' and reason ...".
    rows = log_query(settings, f"ContainerAppSystemLogs_CL | where JobName_s == '{job}' "
                               "and Reason_s == 'ContainerTerminated' "
                               "| project ExecutionName_s, Log_s")
    codes = {}
    for execution, log in rows:
        match = EXIT_CODE.search(log)
        if match:
            codes[execution] = int(match.group(1))
    for run in found:
        run.exit_code = codes.get(run.id)
    return found


def log_query(settings: dict, query: str) -> list[list]:
    workspace = az("monitor", "log-analytics", "workspace", "show",
                   "--resource-group", settings["environment"].resource_group,
                   "--workspace-name", settings["workspace"], "--query", "customerId",
                   "--output", "tsv")
    if workspace.returncode != 0:
        console.warn_once(f"pdt cannot read Log Analytics workspace "
                          f"{console.value(settings['workspace'])}, so it shows no logs or exit "
                          f"codes: {console.escape(workspace.stderr.strip())}")
        return []
    workspace_id = workspace.stdout.strip()
    # `az monitor log-analytics query` needs an extension that pip cannot install
    # into pdt's uv environment, so this calls the query API directly.
    proc = az("rest", "--method", "post", "--resource", LOG_ANALYTICS_API,
              "--url", f"{LOG_ANALYTICS_API}/v1/workspaces/{workspace_id}/query",
              "--body", json.dumps({"query": query}), "--output", "json")
    if proc.returncode != 0:
        if "InsufficientAccessError" in proc.stderr:
            console.warn_once("your Azure account may not query Log Analytics workspace "
                              f"{console.value(settings['workspace'])}; the role "
                              f"{console.value(QUERY_ROLE)} on the workspace allows it, as does "
                              f"{console.value(QUERY_ACTION)}")
        else:
            console.warn_once("Azure Log Analytics did not answer: "
                              f"{console.escape(proc.stderr.strip())}")
        return []
    result = json.loads(proc.stdout or "null") or {}
    return (result.get("tables") or [{}])[0].get("rows") or []


def read_lines(settings: dict, job: str, execution: str,
               since: datetime.datetime | None = None) -> list[runs_cli.Line]:
    return read_many(settings, job, [execution], since)[execution]


def read_many(settings: dict, job: str, executions: list[str],
              since: datetime.datetime | None = None) -> dict[str, list[runs_cli.Line]]:
    """The lines of several executions from one Log Analytics query, keyed by execution,
    from `since` on.

    A line's time is time_t, the time the container runtime read it from the
    container. TimeGenerated is the time Log Analytics collected it, which one
    batch of lines shares, so it cannot put the lines of a batch in order. A
    workspace that has never had a time_t column has only TimeGenerated."""
    if not executions:
        return {}
    wanted = " or ".join(f"ContainerGroupName_s startswith '{execution}'"
                         for execution in executions)
    after = "" if since is None else (
        f"| where written >= datetime({since.astimezone(datetime.UTC):%Y-%m-%dT%H:%M:%S.%fZ}) ")
    rows = log_query(settings, f"ContainerAppConsoleLogs_CL | where ContainerJobName_s == '{job}' "
                               f"and ({wanted}) | extend written = coalesce("
                               "column_ifexists('time_t', datetime(null)), TimeGenerated) "
                               f"{after}| project written, Log_s, ContainerGroupName_s "
                               "| order by written asc")
    lines = {execution: [] for execution in executions}
    for written, log, group in rows:
        for execution in executions:
            if group.startswith(execution):
                lines[execution].append(
                    runs_cli.parse_line(log, datetime.datetime.fromisoformat(written)))
                break
    return lines


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses a redirect, so the log stream's token goes to no other host."""

    def redirect_request(self, *args):
        return None


STREAM_OPENER = urllib.request.build_opener(NoRedirect)


def stream_json(job: str, *args: str):
    """What one `az` call for the log stream returns; a refusal or an empty answer is a
    StreamError, which names the actions a custom role needs on an authorization error."""
    proc = az(*args, "--output", "json")
    if proc.returncode == 0:
        answer = json.loads(proc.stdout or "null")
        if answer is None:
            raise runs_cli.StreamError(f"Azure sent an empty answer for the log stream of job {job}")
        return answer
    denied = DENIED_ACTION.search(proc.stderr)
    if denied:
        raise runs_cli.StreamError(
            f"your Azure account may not perform {denied.group(1)} on job {job}; "
            f"a custom role on the job with the actions {', '.join(STREAM_ACTIONS)} allows it")
    raise runs_cli.StreamError(proc.stderr.strip()
                               or f"Azure did not open the log stream of job {job}")


def container_started(replica: dict, container: str) -> bool:
    """Whether the replica's container has started. While the image is pulled, a new
    replica lists no container, and the log stream answers 404 ContainerNotFound; then
    it lists the container as Waiting, and the stream answers only once the container
    starts. A Terminated container's log stays readable while its replica is listed."""
    for state in (replica.get("properties") or {}).get("containers") or []:
        if state.get("name") == container:
            return state.get("runningState") != "Waiting"
    return False


def stream_lines(settings: dict, job: str, run: runs_cli.Run,
                 follow: bool) -> Iterator[runs_cli.Line]:
    """The lines a running execution's container has written, from the job's live log stream.

    With `follow`, the stream stays open and yields each new line until the container
    exits. An execution whose container has not started yet has no lines. The
    container runtime splits a long line into parts; the parts of each of stdout and
    stderr are joined again."""
    url = f"{MANAGEMENT_API}{resource_id(settings, 'Microsoft.App', 'jobs', job)}"
    version = f"api-version={LOG_STREAM_API_VERSION}"
    try:
        replicas = stream_json(job, "rest", "--method", "get",
                               "--url", f"{url}/executions/{run.id}/replicas?{version}")
        if not replicas.get("value"):
            return
        token = stream_json(job, "rest", "--method", "post", "--url", f"{url}/getAuthToken?{version}")
        current = stream_json(job, "rest", "--method", "get", "--url", job_url(settings, job))
        endpoint = current["properties"]["eventStreamEndpoint"]
        container = current["properties"]["template"]["containers"][0]["name"]
        if not container_started(replicas["value"][0], container):
            return
        stream_url = (f"{endpoint[:endpoint.index('/subscriptions/')]}"
                      f"/subscriptions/{settings['subscription']}"
                      f"/resourceGroups/{settings['resource_group']}/jobs/{job}"
                      f"/executions/{run.id}/replicas/{replicas['value'][0]['name']}"
                      f"/containers/{container}/logstream?follow={str(follow).lower()}&output=text")
        request = urllib.request.Request(
            stream_url, headers={"Authorization": f"Bearer {token['properties']['token']}"})
        with STREAM_OPENER.open(request, timeout=STREAM_TIMEOUT) as response:
            parts = {"stdout": "", "stderr": ""}
            for raw in response:
                match = STREAM_LINE.fullmatch(raw.decode("utf-8", "replace").rstrip("\r\n"))
                if match is None:
                    continue
                written, output, tag, text = match.groups()
                if tag == "P":
                    parts[output] += text
                    continue
                yield runs_cli.parse_line(parts[output] + text,
                                          datetime.datetime.fromisoformat(written))
                parts[output] = ""
    except TimeoutError:
        return
    except (OSError, http.client.HTTPException) as exc:
        raise runs_cli.StreamError(str(exc)) from exc
    except (LookupError, ValueError) as exc:
        raise runs_cli.StreamError(f"Azure sent a log stream pdt cannot read: {exc!r}") from exc


def history(app: dict, settings: dict) -> runs_cli.RunHistory:
    job, current = find_job(settings, app["name"])
    return runs_cli.RunHistory(
        lambda: list_runs(settings, job, required=current is not None),
        lambda run, since: read_lines(settings, job, run.id, since),
        deployed=current is not None, page=lambda: job_history_url(settings, job),
        store="Azure Log Analytics", delay=runs_cli.LOG_DELAY,
        # Measured in October 2026: Log Analytics showed a line up to 133 s
        # after the write. Only a run with no live log reads it.
        hold=datetime.timedelta(seconds=150),
        read_many=lambda chosen: read_many(settings, job, [run.id for run in chosen]),
        stream=lambda run, follow: stream_lines(settings, job, run, follow),
        place=runs_cli.LogPlace(
            "Log Analytics workspace",
            f"{settings['workspace']}, by execution name", "Execution",
            lambda runs: [run.id for run in runs],
            lambda: logs_query_url(settings, job),
            lambda execution: logs_query_url(settings, job, execution)))


def runs(app: dict, settings: dict, rest: list[str]) -> int:
    return runs_cli.runs(history(app, settings), app["name"], rest)


def job_url(settings: dict, job: str, action: str = "") -> str:
    path = resource_id(settings, "Microsoft.App", "jobs", job)
    return f"{MANAGEMENT_API}{path}{action}?api-version={JOBS_API_VERSION}"


def job_resource(settings: dict, job: str) -> dict:
    return json.loads(run_quiet("rest", "--method", "get", "--url", job_url(settings, job))
                      or "{}")


def job_running_state(settings: dict, job: str) -> str:
    """Ready, Progressing, or Suspended."""
    return str((job_resource(settings, job).get("properties") or {}).get("runningState") or "")


def set_job_paused(settings: dict, job: str, paused: bool, resource: dict | None = None) -> None:
    """`resource` is the job as the resource manager API just returned it, if deploy has it."""
    state = (str((resource.get("properties") or {}).get("runningState") or "") if resource
             else job_running_state(settings, job))
    if (state == "Suspended") == paused:
        return
    run_quiet("rest", "--method", "post",
              "--url", job_url(settings, job, "/suspend" if paused else "/resume"))


def pause(app: dict, settings: dict, paused: bool) -> int:
    job, _current = find_job(settings, app["name"])
    set_job_paused(settings, job, paused)
    console.done(f"{'Paused' if paused else 'Unpaused'} {console.value(app['name'])}: "
                 f"Container Apps Job {console.value(job)} is "
                 f"{'Suspended' if paused else 'Ready'}.")
    return 0


def deployed(app: dict, settings: dict) -> int:
    _job, current = find_job(settings, app["name"])
    console.data(json.dumps(current is not None))
    return 0


def kill(app: dict, settings: dict) -> int:
    job, _current = find_job(settings, app["name"])
    running = [run for run in list_runs(settings, job) if run.status == "running"]
    for run in running:
        run_quiet("containerapp", "job", "stop", "--name", job,
                  "--resource-group", settings["resource_group"], "--job-execution-name", run.id,
                  slow=f"stopping: Container Apps Job execution {console.value(run.id)}")
        console.done(f"Stopped execution {console.value(run.id)} of {console.value(app['name'])}.")
    if not running:
        console.say(f"No execution of {console.value(app['name'])} runs.")
    return 0


MR_ENV_NAMES = ("PDT_RUN_ID", "PDT_APP_ARGS")


def mr_run(app: dict, settings: dict, iid: str) -> int:
    stop_on_sigterm()
    job, current = find_job(settings, app["name"])
    if current is None:
        fail(f"{console.value(app['name'])} has no Container Apps Job yet; run "
             f"{console.value('pdt deploy ' + app['name'])} first.")
    cloud = build_in_cloud(app, "ACR Tasks", "linux/amd64")
    image_name = f"{app['name']}-mr{iid}"
    image = f"{settings['registry']}.azurecr.io/{image_name}:latest"
    container = current["properties"]["template"]["containers"][0]
    skipped = (lifecycle.TRIGGER_ENV, lifecycle.MR_IID_ENV, *MR_ENV_NAMES)
    env = [f"{var['name']}=secretref:{var['secretRef']}" if "secretRef" in var
           else f"{var['name']}={var.get('value', '')}"
           for var in container.get("env") or [] if var["name"] not in skipped]
    env += [f"{lifecycle.TRIGGER_ENV}={lifecycle.MR_TRIGGER}", f"{lifecycle.MR_IID_ENV}={iid}"]
    env += [f"{name}={os.environ[name]}" for name in MR_ENV_NAMES if os.environ.get(name)]
    resources = container.get("resources") or {}
    default = sizes.default("azure")
    name = None
    try:
        ensure_image(app, image, "linux/amd64", "ACR Tasks" if cloud else "", None,
                     lambda: False, lambda stage: build_image(stage, settings, image_name, cloud))
        output = run_quiet("containerapp", "job", "start", "--name", job,
                           "--resource-group", settings["resource_group"],
                           "--container-name", container["name"], "--image", image,
                           "--cpu", str(resources.get("cpu", default.cpu_text())),
                           "--memory", resources.get("memory", azure_memory(default)),
                           "--env-vars", *env, "--output", "json",
                           slow=f"starting: Container Apps Job {console.value(job)}")
        try:
            execution = json.loads(output or "null")
        except ValueError:
            execution = None
        name = (execution or {}).get("name")
        console.done(f"Started execution {console.value(name)} of {console.value(job)} with "
                     f"image {console.value(image)}.")
        return logs(app, settings, ["--follow"], new=lambda run: run.id == name)
    finally:
        ignore_sigterm()
        stop = ("containerapp", "job", "stop", "--name", job,
                "--resource-group", settings["resource_group"], "--job-execution-name", name)
        shown = name and az_json("containerapp", "job", "execution", "show", "--name", job,
                                 "--resource-group", settings["resource_group"],
                                 "--job-execution-name", name,
                                 refused_is_missing=True)
        if shown and RUN_STATUS.get((shown.get("properties") or {}).get("status")) == "running":
            run_quiet(*stop, slow=f"stopping: Container Apps Job execution {console.value(name)}")
        elif name and shown is None and az(*stop).returncode != 0:
            # The status is unknown, and a stop of an execution that already ended also fails.
            console.warn(f"pdt could not read or stop execution {console.value(name)} of "
                         f"{console.value(job)}; if it still runs, stop it with "
                         f"{console.value('pdt az containerapp job stop')}.")
        run_quiet("acr", "repository", "delete", "--name", settings["registry"],
                  "--repository", image_name, "--yes")
        console.done(f"Deleted image {console.value(image)}.")


def start(app: dict, settings: dict, follow: bool = False) -> int:
    job, current = find_job(settings, app["name"])
    if current is None:
        fail(f"{console.value(app['name'])} has no Container Apps Job yet; run "
             f"{console.value('pdt deploy ' + app['name'])} first.")
    # A start with an override replaces the container, so it repeats the job's own one.
    container = current["properties"]["template"]["containers"][0]
    env = [f"{var['name']}=secretref:{var['secretRef']}" if "secretRef" in var
           else f"{var['name']}={var.get('value', '')}"
           for var in container.get("env") or [] if var["name"] != lifecycle.TRIGGER_ENV]
    resources = container.get("resources") or {}
    default = sizes.default("azure")
    output = run_quiet("containerapp", "job", "start", "--name", job,
                       "--resource-group", settings["resource_group"],
                       "--container-name", container["name"], "--image", container["image"],
                       "--cpu", str(resources.get("cpu", default.cpu_text())),
                       "--memory", resources.get("memory", azure_memory(default)),
                       "--env-vars", *env, f"{lifecycle.TRIGGER_ENV}=manual", "--output", "json",
                       slow=f"starting: Container Apps Job {console.value(job)}")
    try:
        execution = json.loads(output or "null")
    except ValueError:
        execution = None
    name = (execution or {}).get("name")
    console.done(f"Started {console.value(app['name'])}: execution {console.value(name)}."
                 if name else f"Started {console.value(app['name'])}.")
    if not follow:
        return 0
    return logs(app, settings, ["--follow"], new=lambda run: run.id == name)


def logs(app: dict, settings: dict, rest: list[str],
         new: Callable[[runs_cli.Run], bool] | None = None) -> int:
    return runs_cli.logs(history(app, settings), app["name"], rest, new=new)


def unit_prices(region: str, currency: str, secrets: bool, storage: bool) -> dict[str, float]:
    meters = {"vCPU": ("Azure Container Apps", "Standard vCPU Active Usage", "Standard", ""),
              "memory": ("Azure Container Apps", "Standard Memory Active Usage", "Standard", ""),
              "registry": ("Container Registry", "Basic Registry Unit", "Basic", "")}
    if secrets:
        meters["Key Vault"] = ("Key Vault", "Operations", "Standard", "")
    if storage:
        meters["storage"] = ("Storage", "Hot LRS Data Stored", "Hot LRS", "General Block Blob v2")
    return {name: retail_price(region, *meter, currency=currency)[0]
            for name, meter in meters.items()}


def price_list(region: str, currency: str, secrets: bool,
               storage: bool) -> tuple[dict[str, float], str, str]:
    try:
        return (unit_prices(region, currency, secrets, storage), currency,
                f", in {currency} from the Azure Retail Prices API" if currency != "USD" else "")
    except Exception:
        if currency == "USD":
            raise
    prices, shown, converted = convert_from_usd(
        list(unit_prices(region, "USD", secrets, storage).items()), currency,
        ("Azure's rate", lambda: exchange_rate(currency)))
    return dict(prices), shown, converted


def cost_estimate_for(region: str, cron: str, run_seconds: float | None, num_secrets: int,
                      usage: tuple[int, int] | None,
                      price_read: Future[tuple[dict[str, float], str, str]],
                      size: sizes.Size) -> CostEstimate:
    try:
        unit, shown, converted = price_read.result()
        items = priced_items(config.runs_per_month(cron), *run_basis(run_seconds), num_secrets,
                             usage, unit, size)
    except Exception as exc:
        fail(f"could not calculate the required monthly cost estimate: "
             f"{console.escape(str(exc))}")
    return cost_estimate(
        region, items, "excludes ACR storage and Log Analytics ingestion", shown,
        converted)


def priced_items(runs: float, seconds: float, basis: str, num_secrets: int,
                 usage: tuple[int, int] | None, prices: dict[str, float],
                 size: sizes.Size) -> list[tuple[str, float]]:
    run_cost = runs * seconds * (float(size.cpu) * prices["vCPU"]
                                 + size.memory_mib / 1024 * prices["memory"])
    items = [
        (f"Container Apps job: ~{runs:.0f} runs x {basis} x {size.describe()}", run_cost),
        ("Container Registry (Basic, shared)", prices["registry"] * 30.44),
    ]
    if num_secrets:
        items.append((f"Key Vault: 1 secret, ~{runs:.0f} reads", runs * prices["Key Vault"] / 10000))
    if usage is not None:
        count, size = usage
        items.append((store_cost_label(count, size), size / 1024 ** 3 * prices["storage"]))
    return items


def environment_resource(settings: dict) -> dict | None:
    environment = settings["environment"]
    return arm_get(settings["token"], arm_url(environment.resource_id(settings["subscription"])),
                   ("containerapp", "env", "show", "--name", environment.name))


def registry_resource(settings: dict) -> dict | None:
    return arm_get(settings["token"], arm_url(resource_id(
        settings, "Microsoft.ContainerRegistry", "registries", settings["registry"])),
        ("acr", "show", "--name", settings["registry"]))


def shared_group_id(settings: dict) -> str:
    return (f"/subscriptions/{settings['subscription']}/resourceGroups/"
            f"{settings['environment'].resource_group}")


def check_environment(settings: dict, resource: dict | None) -> None:
    environment = settings["environment"]
    if environment.managed:
        require_managed(resource, f"Container Apps environment {console.value(environment)}")
        return
    if resource is None:
        fail(f"the Container Apps environment {console.value(environment)} named by "
             f"platform.environment in {console.value(config.PROJECT_FILE)} does not exist in "
             f"subscription {console.value(settings['subscription'])}")
    location = str(resource.get("location") or "").lower().replace(" ", "")
    if location and location != settings["region"]:
        fail(f"the Container Apps environment {console.value(environment)} is in "
             f"{console.value(location)}, but platform.region in "
             f"{console.value(config.PROJECT_FILE)} is {console.value(settings['region'])}. A "
             "job must run in its environment's region; change one of them")


def environment_actions(settings: dict, exists: bool, logs_exist: bool,
                        shared_group_exists: bool) -> list[console.Markup]:
    environment = settings["environment"]
    if not environment.managed:
        return [console.Markup(
            f"use your own Container Apps environment {console.value(environment)}")]
    shared = "(shared by every pdt project in this subscription)"
    return [
        console.Markup(("use existing" if shared_group_exists else "create")
                       + f" resource group {console.value(environment.resource_group)} {shared}"),
        console.Markup(("use existing" if logs_exist else "create")
                       + f" Log Analytics workspace {console.value(settings['workspace'])} in "
                       f"{console.value(environment.resource_group)}"),
        console.Markup(("use existing" if exists else "create")
                       + f" Container Apps environment {console.value(environment)} {shared}"),
    ]


@dataclasses.dataclass(frozen=True)
class Lock:
    """One app's CanNotDelete lock on a shared resource."""

    name: str
    label: str
    scope: tuple[str, ...]
    resource: str

    def exists(self, token: str) -> bool:
        return arm_get(token, arm_url(
            f"{self.resource}/providers/Microsoft.Authorization/locks/{self.name}"),
            ("lock", "show", "--name", self.name)) is not None

    def create(self) -> None:
        console.step(f"creating lock {console.value(self.name)} on {self.label}")
        run_quiet("lock", "create", "--name", self.name, "--lock-type", "CanNotDelete",
                  *self.scope, "--notes", "managed-by=pdt")

    def remove(self) -> None:
        console.step(f"removing lock {console.value(self.name)} from {self.label}")
        run_quiet("lock", "delete", "--name", self.name, *self.scope)


def registry_lock(settings: dict, owner: str) -> Lock:
    return Lock(owner, f"ACR {console.value(settings['registry'])}", (
        "--resource-group", settings["resource_group"],
        "--resource-name", settings["registry"],
        "--resource-type", "Microsoft.ContainerRegistry/registries"),
        resource_id(settings, "Microsoft.ContainerRegistry", "registries", settings["registry"]))


def environment_lock(settings: dict, owner: str) -> Lock:
    environment = settings["environment"]
    return Lock(clean_name(f"{owner}-in-{settings['resource_group']}"),
                f"Container Apps environment {console.value(environment)}", (
                    "--resource-group", environment.resource_group,
                    "--resource-name", environment.name,
                    "--resource-type", ENVIRONMENT_TYPE),
                environment.resource_id(settings["subscription"]))


def lock_owner(app_name: str) -> str:
    """The name an app's locks carry, `pdt-<app>`, so renaming its job leaves them in place."""
    return clean_name(f"pdt-{app_name}")


def shared_locks(settings: dict, owner: str) -> list[Lock]:
    """The locks one app holds during its deploy. A user's own environment gets none."""
    locks = [registry_lock(settings, owner)]
    if settings["environment"].managed:
        locks.append(environment_lock(settings, owner))
    return locks


def ensure_environment(settings: dict, exists: bool, logs_exist: bool,
                       shared_group: dict | None) -> None:
    environment = settings["environment"]
    if not environment.managed:
        return
    ensure_group(settings, environment.resource_group, shared_group)
    ensure_workspace(settings, logs_exist)
    if exists:
        return
    logs_id, logs_key = workspace_keys(settings)
    console.step(f"creating Container Apps environment {console.value(environment)}")
    run_quiet("containerapp", "env", "create", "--name", environment.name,
              "--resource-group", environment.resource_group,
              "--location", settings["region"],
              "--logs-workspace-id", logs_id, "--logs-workspace-key", logs_key,
              "--tags", "managed-by=pdt",
              hints={"EnvironmentsInSubExceeded": QUOTA_HINT},
              slow=f"creating: Container Apps environment {console.value(environment)}")


def job_name(settings: dict[str, str], app_name: str) -> str:
    """pdt-<app>-<hash>, within Azure's 32 characters.

    Job names are unique across the shared environment, so the hash covers the
    project suffix as well as the app. A long app name loses its vowels first,
    then whole words from its start, then its end.
    """
    digest = hashlib.sha256(f"{app_name}/{settings['suffix']}".encode()).hexdigest()[:7]
    room = 32 - len(f"pdt--{digest}")
    words = re.sub(r"[^a-z0-9]+", "-", app_name.lower()).strip("-").split("-")
    if len("-".join(words)) > room:
        words = [word[:1] + re.sub(r"[aeiou]", "", word[1:]) for word in words]
    while len(words) > 1 and len("-".join(words)) > room:
        words.pop(0)
    part = "-".join(words)[:room]
    return f"pdt-{part}-{digest}" if part else f"pdt-{digest}"


def legacy_job_name(app_name: str) -> str:
    return clean_name(f"pdt-{app_name}")


def start_jobs(settings: dict[str, str], others: list[str]) -> dict[str, str]:
    """The resource id of the Container Apps Job of each app `permissions.start` names, or ""
    for one that is not deployed."""
    found = {}
    for other in others:
        job, current = find_job(settings, other)
        found[other] = (resource_id(settings, "Microsoft.App", "jobs", job)
                        if current is not None and owned_by(current, other) else "")
    return found


def start_targets(found: dict[str, str]) -> dict[str, dict]:
    """PDT_START_TARGETS: the Container Apps Job of each app `pdt.utils.jobs.start` may start."""
    return {other: {"provider": "azure", "job": job_id, "api_version": JOBS_API_VERSION}
            for other, job_id in found.items() if job_id}


def held_starts(settings: dict[str, str], principal: str) -> list[str]:
    """The Container Apps Jobs of the resource group on which `principal` holds START_ROLE:
    what a deploy or a destroy must check, whatever the config says now."""
    if not principal:
        return []
    query = urllib.parse.quote(f"principalId eq '{principal}'")
    url = (f"{MANAGEMENT_API}/subscriptions/{settings['subscription']}/resourceGroups/"
           f"{settings['resource_group']}/providers/Microsoft.Authorization/roleAssignments"
           f"?$filter={query}&api-version={ROLES_API_VERSION}")
    try:
        found = arm_list(settings["token"], url, ("role", "assignment", "list",
                                                   "--assignee-object-id", principal, "--all"))
    except ReadError as exc:
        console.note(f"pdt could not read which Container Apps Jobs {console.value(principal)} "
                     f"may start ({console.escape(str(exc))}); it keeps those roles")
        return []
    found = found or []
    # The resource manager API nests each assignment's fields in properties; the CLI does not.
    assignments = [item.get("properties") or item for item in found]
    return [item["scope"] for item in assignments
            if str(item.get("roleDefinitionId") or "").endswith(f"/{ROLE_IDS[START_ROLE]}")
            and "/providers/microsoft.app/jobs/" in str(item.get("scope") or "").lower()]


def stale_starts(held: list[str], found: dict[str, str]) -> list[str]:
    wanted = {job_id.lower() for job_id in found.values() if job_id}
    return [scope for scope in held if scope.lower() not in wanted]


def start_plan_lines(who: str, found: dict[str, str], stale: list[str]) -> list:
    return ([console.Markup(f"allow {console.value(who)} to start Container Apps Job "
                            f"{console.value(job_id.rsplit('/', 1)[-1])} "
                            f"({console.value(START_ROLE)})")
             for job_id in found.values() if job_id]
            + [console.Markup(f"remove {console.value(who)} access to start Container Apps Job "
                              f"{console.value(scope.rsplit('/', 1)[-1])}") for scope in stale])


def grant_starts(principal: str, found: dict[str, str], stale: list[str]) -> None:
    for job_id in found.values():
        if job_id:
            assign_role(job_id, principal, START_ROLE)
    for scope in stale:
        revoke_role(scope, principal, START_ROLE)


def find_job(settings: dict[str, str], app_name: str) -> tuple[str, dict | None]:
    """The app's job under its current name, else under the name pdt used before `job_name`."""
    job = job_name(settings, app_name)
    current = job_resource_or_none(settings, job)
    if current is None:
        legacy = legacy_job_name(app_name)
        old = arm_get(settings["token"], job_url(settings, legacy),
                      ("containerapp", "job", "show", "--name", legacy))
        if owned_by(old, app_name):
            return legacy, old
    return job, current


def without_target(tags: dict[str, str]) -> dict[str, str]:
    return {key: tag for key, tag in tags.items() if key not in (DEPLOY_TAG, SECRET_TAG)}


def place_values(settings: dict) -> dict[str, str]:
    """Each value of `settings` that changes what a deploy writes, for `target_labels`."""
    return {"environment": repr(settings["environment"]),
            **{key: settings[key] for key in (
                "subscription", "region", "resource_group", "identity", "workspace", "registry",
                "vault")}}


def write_tags(settings: dict, job: str, tags: dict[str, str]) -> bool:
    """Replace the job's tags with `tags`. A PATCH of the tags alone starts no update of the
    job. The tags API is not used: right after a job update it wrote back the tags the job
    had before the update. False when the write failed."""
    return az_json("rest", "--method", "patch", "--url", job_url(settings, job),
                   "--body", json.dumps({"tags": tags})) is not None


def job_tags(app_name: str, fingerprint: str) -> dict[str, str]:
    return {"managed-by": "pdt", "pdt-app": app_name, BUILD_TAG: fingerprint}


@dataclasses.dataclass(frozen=True)
class JobReads:
    current: dict | None
    legacy: dict | None
    executions: list


def job_resource_or_none(settings: dict, job: str) -> dict | None:
    return arm_get(settings["token"], job_url(settings, job),
                   ("containerapp", "job", "show", "--name", job))


def job_reads(settings: dict, job: str, legacy: str, current: dict | None) -> JobReads:
    """The reads that follow `current`, the job as `job_resource_or_none` read it."""
    token = settings["token"]
    if current is None:
        old = arm_get(token, job_url(settings, legacy), (
            "containerapp", "job", "show", "--name", legacy)) if legacy != job else None
        return JobReads(None, old, [])
    executions = arm_get(token, job_url(settings, job, "/executions"),
                         ("containerapp", "job", "execution", "list", "--name", job)) or {}
    return JobReads(current, None, executions.get("value") or [])


def store_state(token: str, store: dict, deployer) -> tuple[tuple, tuple[int, int] | None]:
    if deployer is None:
        return store_reads(token, store), None
    with ThreadPoolExecutor(2) as pool:
        reads_fut = pool.submit(store_reads, token, store)
        usage_fut = pool.submit(store_usage, deployer)
        reads = reads_fut.result()
        if not reads[2]:
            return reads, None
        return reads, usage_fut.result()


READ_THREADS = 16


def read_state(settings: dict, name: str, wanted_secret: bool, vault_token: str,
               locks: list[Lock], store: dict | None, deployer, currency: str,
               job: tuple[str, str, dict | None] | None = None) -> dict:
    """The reads a deploy plans from, at the same time. `vault_token` reads the app's Key Vault
    secret; the caller gets it on the main thread, because `az` runs in this process. `job` is
    (job name, legacy name, the job as read) for a job, and None for a web app."""
    token = settings["token"]
    rg = settings["resource_group"]
    environment = settings["environment"]
    group_id = f"/subscriptions/{settings['subscription']}/resourceGroups/{rg}"
    with console.waiting("reading: resources and prices"), \
            ThreadPoolExecutor(READ_THREADS) as pool:
        price_read = pool.submit(price_list, settings["region"], currency, wanted_secret, bool(store))
        reads = {
            "resources": pool.submit(arm_list, token, arm_url(f"{group_id}/resources"),
                                     ("resource", "list", "--resource-group", rg)),
            "group": pool.submit(arm_get, token, arm_url(group_id), ("group", "show", "--name", rg)),
            "registry": pool.submit(registry_resource, settings),
            "environment": pool.submit(environment_resource, settings),
            "identity": pool.submit(arm_get, token, arm_url(resource_id(
                settings, "Microsoft.ManagedIdentity", "userAssignedIdentities",
                settings["identity"])), ("identity", "show", "--name", settings["identity"])),
        }
        if environment.managed:
            reads["shared_group"] = pool.submit(arm_get, token, arm_url(shared_group_id(settings)), (
                "group", "show", "--name", environment.resource_group))
            reads["workspace"] = pool.submit(workspace_resource, settings)
        if job:
            reads["job"] = pool.submit(job_reads, settings, *job)
        lock_reads = [(lock, pool.submit(lock.exists, token)) for lock in locks]
        reads["secret"] = pool.submit(secret_reads, settings, vault_token, name, wanted_secret)
        if store:
            reads["store"] = pool.submit(store_state, token, store, deployer)
        missing_locks = [lock for lock, fut in lock_reads if not fut.result()]
    return {**{key: read.result() for key, read in reads.items()},
            "missing_locks": missing_locks, "price_read": price_read}


def read_held_roles(settings: dict, sid: str, values: dict, store: dict | None,
                    store_present: bool, vault_exists: bool, identity: dict | None,
                    job: dict | None, extra: list[tuple[str, str, str]] = ()) -> None:
    """Read at the same time each role assignment that the deploy checks and whose scope and
    principal exist before it writes (`read_roles`), so each check reads nothing."""
    vault_id = resource_id(settings, "Microsoft.KeyVault", "vaults", settings["vault"])
    deployer = settings["deployer_object_id"]
    runner = ((identity or {}).get("properties") or {}).get("principalId")
    principal = ((job or {}).get("identity") or {}).get("principalId")
    held = [(vault_id, deployer, SECRET_ROLE)] if vault_exists else []
    if runner:
        held += [(resource_id(settings, "Microsoft.ContainerRegistry", "registries",
                              settings["registry"]), runner, "AcrPull"),
                 (vault_id, runner, "Key Vault Secrets User")]
    if store and store_present:
        held.append((store["container_id"], deployer, STORE_ROLE))
    if principal and values:
        held.append((secret_scope(settings, sid), principal, SECRET_ROLE))
    if principal and store and store_present:
        held.append((store["container_id"], principal, STORE_ROLE))
    read_roles(settings["token"], held + list(extra))


def retire_job(settings: dict[str, str], job: str, current: dict, store: dict | None,
               sid: str) -> None:
    """Delete a job that is about to be recreated under a new name."""
    principal = (current.get("identity") or {}).get("principalId")
    if principal:
        if store:
            revoke_role(store["container_id"], principal, STORE_ROLE)
        revoke_role(secret_scope(settings, sid), principal, SECRET_ROLE)
    console.step(f"deleting Container Apps Job {console.value(job)}")
    run_quiet("containerapp", "job", "delete", "--name", job,
              "--resource-group", settings["resource_group"], "--yes",
              slow=f"deleting: Container Apps Job {console.value(job)}")


def secrets(app: dict, action: str, assume_yes: bool, name: str | None = None) -> int:
    console.status("Checking your Azure sign-in...")
    settings = preflight(app, azure_settings(app))
    app_name = app["name"]
    sid = secret_name(app_name)
    with console.waiting("reading: resources"), ThreadPoolExecutor(READ_THREADS) as pool:
        job_read = pool.submit(find_job, settings, app_name)
        secret_read = pool.submit(secret_reads, settings, access_token(VAULT_RESOURCE), app_name, True)
    job, _current = job_read.result()
    secret_result = secret_read.result()
    previous_secret_id = (secret_result[1] or {}).get("id") if secret_result else None
    _vault_exists, current = secret_state(settings, sid, app_name, secret_result)

    def write(values: dict[str, str]) -> None:
        payload = json.dumps(values, sort_keys=True)
        secret_uri = ensure_secret(settings, sid, values, payload, current, app_name)
        identity_id = az_tsv("identity", "show", "--name", settings["identity"],
                             "--resource-group", settings["resource_group"], "--query", "id")
        set_job_secret(job, settings["resource_group"], secret_uri, identity_id)
        if current != payload:
            disable_secret_version(previous_secret_id)

    return run_secrets(action, app, current, write, assume_yes, name)


def deploy_secret(settings: dict, name: str, job: str, values: dict[str, str],
                  tags: dict[str, str], assume_yes: bool, plan_only: bool) -> int:
    """The deploy of a job whose env values are its one change: a new version of its Key Vault
    secret, which the job reads at the start of each run. `tags` are the job's tags with the
    new DEPLOY_TAG and SECRET_TAG."""
    sid = secret_name(name)
    actions = [console.Markup(f"update Key Vault secret {console.value(sid)} "
                              f"({secret_contents(values)})")]
    if plan_only:
        return show_plan(actions)
    if not confirm(actions, assume_yes):
        console.warn("Aborted; nothing was changed.")
        return DECLINED
    previous = az_json("keyvault", "secret", "show", "--vault-name", settings["vault"],
                       "--name", sid)
    console.step(f"writing Key Vault secret {console.value(sid)}")
    set_key_vault_secret(settings["vault"], sid, json.dumps(values, sort_keys=True), name)
    disable_secret_version((previous or {}).get("id"))
    if not write_tags(settings, job, tags):
        console.warn(f"Writing tag {console.value(DEPLOY_TAG)} on Container Apps Job "
                     f"{console.value(job)} failed, so the next deploy deploys every resource "
                     "again.")
    console.done(f"Deployed {console.value(name)}.")
    return 0


def deploy(app: dict, assume_yes: bool, plan_only: bool = False) -> int:
    console.status("Checking your Azure sign-in...")
    settings = preflight(app, azure_settings(app))
    name = app["name"]
    job = job_name(settings, name)
    words = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    reason = "" if job == f"pdt-{words}-{job[-7:]}" else " (Azure allows at most 32 characters)"
    report_cloud_name(f"Azure job {console.value(name)} -> {console.value(job)}{reason}")
    report_job_page(portal_url(settings, "resource" + resource_id(settings, "Microsoft.App", "jobs", job)
                               + "/overview"))
    values = gather_secrets(app)
    with console.waiting(f"reading: Container Apps Job {console.value(job)}"):
        current_job = job_resource_or_none(settings, job)
    held_tags = (current_job or {}).get("tags") or {}
    place = place_values(settings)
    target = job_target(app, "linux/amd64", values, place, held_tags)
    if skip_unchanged(app, held_tags, target, plan_only):
        return 0
    if only_secrets_changed(held_tags, target) and not reads_registration():
        return deploy_secret(settings, name, job, values, without_target(held_tags) | target,
                             assume_yes, plan_only)
    cloud = build_in_cloud(app, "ACR Tasks", "linux/amd64")
    cron = config.cron_expression(app["schedule"])
    size = sizes.size(app, "azure")
    sid = secret_name(name)
    rg = settings["resource_group"]

    console.status("Checking current state in Azure subscription "
                   f"{console.value(settings['subscription'])} "
                   f"({console.value(settings['region'])})...")
    locks = shared_locks(settings, lock_owner(name))
    legacy = legacy_job_name(name)
    read_apps = config.storage_read(app)
    has_own_store = bool(app["storage"])
    store = store_settings(settings) if (has_own_store or read_apps) else None
    wanted_secret = bool(values) or reads_registration()
    state = read_state(settings, name, wanted_secret,
                       access_token(VAULT_RESOURCE) if wanted_secret else "", locks, store,
                       held_token_store(settings, name, access_token(STORAGE_RESOURCE))
                       if has_own_store else None, regions.local_currency(),
                       (job, legacy, current_job))
    check_shared_names(settings, state["resources"])
    refuse_profile_change(state["resources"], name, "job")
    group = state["group"]
    require_managed(group, f"resource group {console.value(rg)}")
    group_exists = group is not None
    registry = state["registry"]
    require_managed(registry, f"ACR {console.value(settings['registry'])}")
    registry_exists = registry is not None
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
    jobs = state["job"]
    current_job, legacy_job, executions = jobs.current, jobs.legacy, jobs.executions
    if current_job and not owned_by(current_job, name):
        fail(f"Container Apps Job {console.value(job)} already exists but is not owned by "
             f"PDT app {console.value(name)}; choose another resource group")
    missing_locks = state["missing_locks"]
    if not owned_by(legacy_job, name):
        legacy_job = None
    keep_paused(app, bool(current_job), lambda: (current_job.get("properties") or {}).get(
        "runningState") == "Suspended")
    vault_exists, current_secret = secret_state(settings, sid, name, state["secret"])
    kept_secret = keeps_secret() and bool(state["secret"][2])
    values.update(registration_secrets(current_secret))
    payload = json.dumps(values, sort_keys=True)
    store_present = False
    usage = None
    if store:
        store_found, store_used = state["store"]
        store_present = store_exists(store, store_found)
        if has_own_store:
            usage = store_used if store_present else (0, 0)
            note_if_unreadable(usage)

    image = f"{settings['registry']}.azurecr.io/{name}:latest"
    deployed = ((current_job or {}).get("tags") or {}).get(BUILD_TAG)
    starts = start_jobs(settings, app.get("permissions_start", []))
    require_start_jobs(app, [other for other, job_id in starts.items() if not job_id],
                       "Container Apps Job", plan_only)
    held_principal = ((current_job or {}).get("identity") or {}).get("principalId") or ""
    actions = ["register required Azure resource providers"]
    actions += environment_actions(settings, environment_exists, logs_exist,
                                   shared_group_exists)
    actions.append(console.Markup(("use existing" if group_exists else "create")
                                  + f" resource group {console.value(rg)}"))
    actions.append(console.Markup(("use existing" if registry_exists else "create")
                                  + f" ACR {console.value(settings['registry'])} (Basic)"))
    actions.append(console.Markup(
        ("keep" if arm_auth_enabled else "enable")
        + f" ACR authentication-as-arm on {console.value(settings['registry'])} "
        "(required for managed-identity image pulls)"))
    for lock in locks:
        actions.append(console.Markup(
            f"hold lock {console.value(lock.name)} on {lock.label} during the deploy"))
    actions.append(console.Markup(("use existing" if identity else "create")
                                  + f" managed identity {console.value(settings['identity'])}"))
    actions.append(console.Markup(("use existing" if vault_exists else "create")
                                  + f" Key Vault {console.value(settings['vault'])} (RBAC)"))
    actions.append("ensure scoped Key Vault secret permissions for the deployer "
                   "and managed identity")
    if store:
        check_condition_size(name, read_apps, write=has_own_store)
        actions += store_plan(store, store_present, name, job, read_apps, write=has_own_store)
    actions.append(image_action(
        app, console.Markup(f"build and push image {console.value(image)}"),
        "ACR Tasks" if cloud else ""))
    actions += secret_actions(sid, values, current_secret, payload)
    if kept_secret:
        actions.append(console.Markup(f"keep Key Vault secret {console.value(sid)} as it is"))
    if legacy_job:
        actions.append(console.Markup(f"delete Container Apps Job {console.value(legacy)} "
                                      f"(its name is now {console.value(job)})"))
    if values:
        actions.append(console.Markup(f"allow {console.value(job)} to update its own Key Vault "
                                      f"secret {console.value(sid)}"))
    actions += start_plan_lines(job, starts,
                                stale_starts(held_starts(settings, held_principal), starts))
    actions.append(console.Markup(("update, if it changed," if current_job else "create")
                                  + f' Container Apps Job {console.value(job)} '
                                  f'({console.value(size.describe())}): '
                                  f'"{console.value(cron)}" (UTC)'
                                  + (" (paused)" if app["pause"] else "")))
    cost = cost_estimate_for(settings["region"], cron, average_run_seconds(executions),
                             1 if values else 0, usage, state["price_read"], size)
    if plan_only:
        return show_plan(actions, cost)
    if not confirm(actions, assume_yes, cost):
        console.warn("Aborted; nothing was changed.")
        return DECLINED

    if without_target(held_tags) != held_tags and not write_tags(settings, job,
                                                                 without_target(held_tags)):
        fail(f"removing tag {console.value(DEPLOY_TAG)} from Container Apps Job "
             f"{console.value(job)} failed; nothing was changed. Run the deploy again.")
    read_held_roles(settings, sid, values, store, store_present, vault_exists, identity,
                    current_job)
    found = {"Microsoft.App": environment_exists or current_job is not None,
             "Microsoft.ContainerRegistry": registry_exists,
             "Microsoft.OperationalInsights": logs_exist,
             "Microsoft.KeyVault": vault_exists,
             "Microsoft.ManagedIdentity": identity is not None}
    ensure_environment(settings, environment_exists, logs_exist, shared_group)
    vault_id = ensure_group_and_vault(
        settings, tuple(name for name in (*COMMON_PROVIDERS, *PROVIDERS) if not found[name]),
        vault_exists, group)
    if vault_exists and current_secret is None and reads_registration() and not keeps_secret():
        current_secret = granted_secret_value(settings, sid)
        values.update(registration_secrets(current_secret))
    if not registry_exists:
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

    containers = (((current_job or {}).get("properties") or {}).get("template") or {}).get(
        "containers") or [{}]
    pinned = containers[0].get("image") or ""

    def current() -> bool:
        repository, _, digest = pinned.rpartition("/")[2].partition("@")
        return registry_reader(settings, repository)(
            f"/v2/{repository}/manifests/{digest}") is not None

    def build(stage: Path) -> None:
        nonlocal pinned
        build_image(stage, settings, name, cloud)
        pinned = pushed_image(settings, name)

    fingerprint = ensure_image(app, image, "linux/amd64", "ACR Tasks" if cloud else "",
                               deployed, current, build)
    values = make_registration(values, {"provider": "azure",
                                        "subscription": settings["subscription"],
                                        "region": settings["region"]})
    payload = json.dumps(values, sort_keys=True)
    secret_uri = ensure_secret(settings, sid, values, payload, current_secret, name)
    if kept_secret:
        secret_uri = f"https://{settings['vault']}.vault.azure.net/secrets/{sid}"
    if legacy_job:
        retire_job(settings, legacy, legacy_job, store, sid)
    console.step(f"reconciling Container Apps Job {console.value(job)}")
    try:
        resource = reconcile_job(settings, job, pinned, cron, identity_id, secret_uri,
                                 store_url(store, name) if has_own_store else None, current_job,
                                 name, fingerprint, size,
                                 {other: store_url(store, other) for other in read_apps},
                                 start_targets(starts))
    except SystemExit:
        report_job_failure(settings, job)
        raise
    set_job_paused(settings, job, app["pause"], resource)
    principal = ((resource or {}).get("identity") or {}).get("principalId") or job_principal_id(
        job, rg)
    if secret_uri:
        if current_secret != payload and not kept_secret:
            previous_secret = state["secret"][1] if state["secret"] else None
            disable_secret_version((previous_secret or {}).get("id"))
        assign_role(secret_scope(settings, sid), principal, SECRET_ROLE)
    if store:
        assign_role(store["container_id"], principal, STORE_ROLE,
                    condition=store_condition(name, read_apps, write=has_own_store))
    grant_starts(principal, starts, stale_starts(held_starts(settings, principal), starts))
    for lock in locks:
        lock.remove()
    delete_old_images(settings, name, pinned)
    target = target_labels(app, "linux/amd64", values, place)
    if not write_tags(settings, job, job_tags(name, fingerprint) | target):
        console.warn(f"Writing tag {console.value(DEPLOY_TAG)} on Container Apps Job "
                     f"{console.value(job)} failed, so the next deploy deploys every resource "
                     "again.")
    console.done(f"Deployed {console.value(name)}.")
    return 0


def environment_users(settings: dict, token: str) -> dict[str, int]:
    """Jobs and web apps outside this project's group that run in the environment, by group."""
    wanted = settings["environment"].resource_id(settings["subscription"]).lower()
    users: dict[str, int] = {}
    for kind, az_command in (("jobs", ("containerapp", "job", "list")),
                             ("containerApps", ("containerapp", "list"))):
        for item in arm_list(token, arm_url(
                f"/subscriptions/{settings['subscription']}/providers/Microsoft.App/{kind}"),
                az_command) or []:
            match = re.search(r"/resourceGroups/([^/]+)/", str(item.get("id") or ""),
                              re.IGNORECASE)
            group = match.group(1) if match else ""
            if group.lower() == settings["resource_group"].lower():
                continue
            if str((item.get("properties") or {}).get("environmentId") or "").lower() == wanted:
                users[group] = users.get(group, 0) + 1
    return users


def other_environments(settings: dict) -> list[str]:
    environment = settings["environment"]
    return sorted(
        str(item.get("name")) for item in arm_list(
            settings["token"], arm_url(f"{shared_group_id(settings)}/resources"),
            ("resource", "list", "--resource-group", environment.resource_group)) or []
        if str(item.get("type")).lower() == ENVIRONMENT_TYPE.lower()
        and str(item.get("name")) != environment.name)


@dataclasses.dataclass
class Release:
    """What destroy may let go of after the last app in the project is gone."""

    environment: bool = False
    group: bool = False
    note: str = ""


def environment_release(settings: dict) -> Release:
    environment = settings["environment"]
    if not environment.managed:
        return Release(note=f"Container Apps environment {console.value(environment)} is your "
                            "own; pdt leaves it as it is")
    resource = environment_resource(settings)
    group = arm_get(settings["token"], arm_url(shared_group_id(settings)),
                    ("group", "show", "--name", environment.resource_group))
    if resource is None:
        return Release(group=managed_by_pdt(group) and not retained(group)
                       and not other_environments(settings))
    if not managed_by_pdt(resource):
        return Release()
    users = environment_users(settings, settings["token"])
    if users:
        return Release(note=users_note(settings, users))
    return Release(environment=True, group=not retained(group) and not other_environments(settings))


def users_note(settings: dict, users: dict[str, int]) -> str:
    count = sum(users.values())
    return (f"Container Apps environment {console.value(settings['environment'])} still runs "
            f"{count} app{'s' if count != 1 else ''} in resource group"
            f"{'s' if len(users) != 1 else ''} "
            f"{', '.join(console.value(group) for group in sorted(users))}; keeping it")


def release_actions(settings: dict, release: Release) -> list[console.Markup]:
    environment = settings["environment"]
    actions = []
    if release.environment:
        actions.append(console.Markup(f"delete Container Apps environment "
                                      f"{console.value(environment)} (no other app uses it)"))
    if release.group:
        actions.append(console.Markup(
            f"delete resource group {console.value(environment.resource_group)} and the Log "
            f"Analytics workspace {console.value(settings['workspace'])} in it"))
    return actions


def release_environment(settings: dict, release: Release) -> None:
    environment = settings["environment"]
    if release.environment:
        # A new token: the user can wait at the confirm question for any length of time,
        # and the token that preflight got can expire meanwhile.
        users = environment_users(settings, access_token())
        if users:
            console.note(users_note(settings, users))
            return
        console.step(f"deleting Container Apps environment {console.value(environment)}")
        locked = delete_unless_locked(
            "containerapp", "env", "delete", "--name", environment.name,
            "--resource-group", environment.resource_group, "--yes",
            slow=f"deleting: Container Apps environment {console.value(environment)}")
        if locked:
            console.note(f"kept: Container Apps environment {console.value(environment)} "
                         f"(locked by {console.value(locked)})")
            return
    if release.group:
        console.step(f"deleting resource group {console.value(environment.resource_group)}")
        locked = delete_unless_locked(
            "group", "delete", "--name", environment.resource_group, "--yes",
            slow=f"deleting: resource group {console.value(environment.resource_group)}")
        if locked:
            console.note(f"kept: resource group {console.value(environment.resource_group)} "
                         f"(locked by {console.value(locked)})")


def kept_line(store: dict[str, str], deployer, name: str) -> console.Markup:
    usage = store_usage(deployer)
    if note_if_unreadable(usage):
        return console.Markup(f"kept: {store_description(store)} "
                              f"(data under {console.value(f'{name}/')})")
    return store_kept_line(store_description(store), usage[0], name)


def destroy(app: dict, assume_yes: bool) -> int:
    console.status("Checking your Azure sign-in...")
    settings = preflight(app, azure_settings(app))
    name = app["name"]
    sid = secret_name(name)
    rg = settings["resource_group"]
    token = settings["token"]
    group_id = f"/subscriptions/{settings['subscription']}/resourceGroups/{rg}"
    locks = shared_locks(settings, lock_owner(name))
    store = store_settings(settings) if app["storage"] else None
    console.status("Checking current state in Azure subscription "
                   f"{console.value(settings['subscription'])} "
                   f"({console.value(settings['region'])})...")
    release_read = vault_read = None
    image_exists = False
    vault_token = access_token(VAULT_RESOURCE)
    with console.waiting("reading: resources"), ThreadPoolExecutor(READ_THREADS) as pool:
        job_read = pool.submit(find_job, settings, name)
        group_read = pool.submit(arm_get, token, arm_url(group_id), ("group", "show", "--name", rg))
        resources_read = pool.submit(arm_list, token, arm_url(f"{group_id}/resources"),
                                     ("resource", "list", "--resource-group", rg))
        registry_read = pool.submit(registry_resource, settings)
        held_read = pool.submit(lambda: [lock for lock in locks if lock.exists(token)])
        store_read = pool.submit(store_reads, token, store) if store else None
        secret_owned_read = pool.submit(secret_owned, settings, vault_token, sid, name)
        group_exists = group_read.result() is not None
        refuse_profile_change(resources_read.result(), name, "job")
        others = other_pdt_apps(resources_read.result() or [], name)
        # A run that stopped after the project group went may still owe the
        # environment, so a missing group takes the same path as a deletable one.
        deletable = not group_exists or group_can_be_deleted(
            group_read.result(), resources_read.result(), others)
        if deletable:
            release_read = pool.submit(environment_release, settings)
            if not group_exists or retained(group_read.result()):
                vault_read = pool.submit(deleted_vault, settings)
        else:
            # The Azure CLI runs in this process, so its one read here stays on this thread.
            image_exists = has_image(settings, name, registry_read.result())
        job, current_job = job_read.result()
        managed_job = owned_by(current_job, name)
        owned_secret = secret_owned_read.result()
        if current_job and not managed_job:
            console.note(f"Container Apps Job {console.value(job)} is not owned by this app; "
                         "keeping it")
        store_present = store_exists(store, store_read.result()) if store else False
        deployer = cli_credential_store(settings, name) if store_present else None
        principal_id = ((current_job or {}).get("identity") or {}).get("principalId")
        grant = ""
        if deployer and managed_job and principal_id:
            grant = console.Markup(f"revoke {console.value(job)}'s write access to "
                                   f"{console.value(f'{name}/')} in {store_description(store)}")
            warn_if_locked(deployer, name)

    def secret_read() -> str | None:
        current = secret_reads(settings, access_token(VAULT_RESOURCE), name, True)[1]
        return current.get("value") if current else None

    held = held_read.result()
    unlock = [console.Markup(f"remove lock {console.value(lock.name)} from {lock.label}")
              for lock in held]
    # A run stopped between the vault delete and the purge leaves the vault
    # soft-deleted, still holding its global name.
    orphan_vault = vault_read is not None and managed_by_pdt(
        (vault_read.result() or {}).get("properties"))
    if deletable:
        release = release_read.result()
        actions = unlock[:]
        if grant:
            actions.append(grant)
        if group_exists and retained(group_read.result()):
            actions += [console.Markup(
                f"delete{' and purge' if resource.get('name') == settings['vault'] else ''} "
                f"{console.value(resource.get('name'))} "
                f"({console.escape(str(resource.get('type')))})")
                for resource in kept_group_deletes(resources_read.result())]
            console.note(f"resource group {console.value(rg)} and managed identity "
                         f"{console.value(GRANT_NAME)} stay, because the AutoIDM grant uses them")
        elif group_exists:
            actions += [
                console.Markup(f"delete resource group {console.value(rg)} and everything in "
                               "it: the job and the shared ACR (with images), managed identity, "
                               "and Key Vault"),
                console.Markup(f"purge the soft-deleted Key Vault "
                               f"{console.value(settings['vault'])}"),
            ]
        if orphan_vault:
            actions.append(console.Markup(f"purge the soft-deleted Key Vault "
                                          f"{console.value(settings['vault'])}"))
        actions += release_actions(settings, release)
        if release.note:
            console.note(release.note)
        if not actions:
            console.done(f"Nothing owned by {console.value(name)} to remove.")
            return 0
        if not confirm(actions, assume_yes):
            console.warn("Aborted; nothing was changed.")
            return DECLINED
        registration = held_registration(secret_read) if owned_secret else {}
        for lock in held:
            lock.remove()
        if grant:
            revoke_role(store["container_id"], principal_id, STORE_ROLE)
        if orphan_vault:
            purge_vault(settings)
        if group_exists and not destroy_group(settings, name):
            # Another app joined the group meanwhile, so this one leaves the
            # way it would have with a sibling: its own job, image, and secret.
            # The token preflight read can expire while the user reads the question.
            settings["token"] = access_token()
            remove_app(settings, name, job, sid, managed_job, owned_secret, principal_id,
                       has_image(settings, name, registry_resource(settings)))
            list_remaining(rg)
            cancel_registration(name, "azure", registration)
        else:
            cancel_registration(name, "azure", registration)
            release_environment(settings, release)
        if deployer:
            console.say(kept_line(store, deployer, name))
        return 0
    actions = unlock[:]
    if grant:
        actions.append(grant)
    # The jobs this one may start (permissions.start) lose its identity's role, which would
    # outlive the identity.
    revoke_starts = held_starts(settings, principal_id) if managed_job and principal_id else []
    actions += start_plan_lines(job, {}, revoke_starts)
    if managed_job:
        actions.append(console.Markup(f"delete Container Apps Job {console.value(job)}"))
    if image_exists:
        actions.append(console.Markup(f"delete image repository {console.value(name)} from ACR "
                                      f"{console.value(settings['registry'])}"))
    if owned_secret:
        actions.append(console.Markup(f"delete and purge Key Vault secret {console.value(sid)}"))
    if not actions:
        console.done(f"Nothing owned by {console.value(name)} to remove in resource group "
                     f"{console.value(rg)}.")
        return 0
    if not confirm(actions, assume_yes):
        console.warn("Aborted; nothing was changed.")
        return DECLINED
    registration = held_registration(secret_read) if owned_secret else {}
    for lock in held:
        lock.remove()
    if grant:
        revoke_role(store["container_id"], principal_id, STORE_ROLE)
    for scope in revoke_starts:
        revoke_role(scope, principal_id, START_ROLE)
    remove_app(settings, name, job, sid, managed_job, owned_secret, principal_id, image_exists)
    cancel_registration(name, "azure", registration)
    report_shared_kept(rg, others)
    if deployer:
        console.say(kept_line(store, deployer, name))
    return 0


def has_image(settings: dict, name: str, registry: dict | None) -> bool:
    registry_owned = managed_by_pdt(registry)
    if registry is not None and not registry_owned:
        console.note(f"ACR {console.value(settings['registry'])} is not managed by PDT; "
                     "keeping its images")
    return registry_owned and az_json(
        "acr", "repository", "show", "--name", settings["registry"],
        "--repository", name) is not None


def remove_app(settings: dict, name: str, job: str, sid: str, managed_job: bool,
               secret_owned: bool, principal_id: str | None, image_exists: bool) -> None:
    rg = settings["resource_group"]
    if secret_owned and managed_job and principal_id:
        revoke_role(secret_scope(settings, sid), principal_id, SECRET_ROLE)
    if managed_job:
        run_quiet("containerapp", "job", "delete", "--name", job,
                  "--resource-group", rg, "--yes",
                  slow=f"deleting: Container Apps Job {console.value(job)}")
    if image_exists:
        run_quiet("acr", "repository", "delete", "--name", settings["registry"],
                  "--repository", name, "--yes",
                  slow=f"deleting: ACR repository {console.value(name)}")
    if secret_owned:
        purge_secret(settings, sid)
