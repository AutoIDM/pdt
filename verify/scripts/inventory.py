"""List what a real cloud account holds, one function per provider.

Every cloud listing runs through pdt's own CLI passthroughs (`pdt aws`,
`pdt az`, `pdt gcloud`), so verifying a provider needs nothing installed
that deploying it does not already install. The Windows provider deploys
to the runner itself, so it reads Task Scheduler through PowerShell.

A listing covers only the names pdt creates, because the same account may
hold resources that have nothing to do with pdt.
"""

from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

# Each AWS call starts its own CLI process. Eight at a time keeps a 4-CPU CI
# runner busy and no API sees more than eight calls at once; the AWS CLI retries
# a throttled call. The Azure and Google Cloud CLIs do not support parallel
# commands that share one config directory, so each Azure call runs in its own
# copy of it and the Google Cloud listing stays serial.
PARALLEL_CALLS = 8
CALLS = threading.BoundedSemaphore(PARALLEL_CALLS)
MANAGED = {"managed-by": "pdt"}
UNTAGGED = "untagged"
SHARED = "shared"
AWS_LOG_PREFIXES = ("/aws/lambda/pdt-", "/ecs/pdt-", "/pdt/")
# The Container Apps environment every pdt project in a subscription shares.
AZURE_SHARED_GROUP = "pdt-shared"
# The asset search answers from an index that keeps a deleted resource for
# hours, so each asset type names the describe call that confirms it.
GOOGLE_DESCRIBE = {
    "run.googleapis.com/Job":
        lambda name, location: ("run", "jobs", "describe", name, "--region", location),
    "secretmanager.googleapis.com/Secret":
        lambda name, location: ("secrets", "describe", name),
    "artifactregistry.googleapis.com/Repository":
        lambda name, location: ("artifacts", "repositories", "describe", name,
                                "--location", location),
}
WINDOWS_TASKS = (
    "$tasks = @(Get-ScheduledTask -TaskPath '\\' | "
    "Where-Object { $_.TaskName -like 'pdt-*' } | "
    "Select-Object TaskName, TaskPath, Description); "
    "ConvertTo-Json -InputObject $tasks -Compress"
)


class InventoryError(Exception):
    pass


@dataclass
class Resource:
    kind: str
    id: str
    tags: dict[str, str] = field(default_factory=dict)
    name: str = ""
    note: str = ""


Inventory = list[Resource]
Owner = str


def names(resource: Resource, app: str) -> bool:
    # AWS Batch logs to /pdt/<app>, and a Google Cloud job runs as the account pdt-job-<app>;
    # every other per-app name holds pdt-<app>.
    return any(marker in text for marker in (f"pdt-{app}", f"/pdt/{app}", f"pdt-job-{app}")
               for text in (resource.id, resource.name))


def classify(resource: Resource, apps: list[str]) -> Owner:
    if resource.tags.get("managed-by") != "pdt":
        return UNTAGGED
    tagged = resource.tags.get("pdt-app")
    if tagged in apps:
        return tagged
    named = [app for app in apps if names(resource, app)]
    if len(named) == 1:
        return named[0]
    return SHARED


def parallel(function, items) -> list:
    """function(item) for each item, several at a time, in the order of items."""
    with ThreadPoolExecutor(PARALLEL_CALLS) as pool:
        return list(pool.map(function, items))


def run_json(command: list[str], env: dict[str, str] | None = None):
    with CALLS:
        proc = subprocess.run(command, capture_output=True, text=True, check=False, env=env)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise InventoryError(f"{' '.join(command[:4])} failed: {detail}")
    return json.loads(proc.stdout or "null")


def aws(region: str, *args: str):
    return run_json(["pdt", "aws", *args, "--region", region, "--output", "json"])


def az(*args: str):
    # https://learn.microsoft.com/cli/azure/use-azure-cli-successfully-tips
    signed_in = os.environ.get("AZURE_CONFIG_DIR") or os.path.expanduser("~/.azure")
    # A background telemetry upload or log cleanup of an earlier call can
    # remove a file in those folders while it is copied.
    with tempfile.TemporaryDirectory(prefix="pdt-verify-az-") as config:
        shutil.copytree(signed_in, config, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("telemetry*", "commands", "logs"))
        return run_json(["pdt", "az", *args, "--output", "json"],
                        {**os.environ, "AZURE_CONFIG_DIR": config,
                         "AZURE_CORE_COLLECT_TELEMETRY": "no"})


def gcloud(*args: str):
    return run_json(["pdt", "gcloud", *args, "--format", "json"])


def google_not_found(detail: str) -> bool:
    # The same rule as not_found in src/pdt/deploy_google_cloud.py.
    lowered = detail.lower()
    return any(marker in lowered for marker in ("not found", "not_found", "cannot find"))


def gcloud_error(*args: str) -> str:
    """The error gcloud printed, or "" when the call succeeded."""
    proc = subprocess.run(["pdt", "gcloud", *args, "--format", "json"],
                          capture_output=True, text=True, check=False)
    return "" if proc.returncode == 0 else (proc.stderr or proc.stdout).strip() or "failed"


def aws_functions(region: str) -> Inventory:
    def resource(item) -> Resource:
        arn = item["FunctionArn"]
        tags = (aws(region, "lambda", "list-tags", "--resource", arn) or {}).get("Tags") or {}
        return Resource("lambda function", arn, tags, item["FunctionName"])

    listed = (aws(region, "lambda", "list-functions") or {}).get("Functions") or []
    return parallel(resource, [item for item in listed
                               if item["FunctionName"].startswith("pdt-")])


def aws_caller_role(region: str) -> str:
    arn = (aws(region, "sts", "get-caller-identity") or {}).get("Arn") or ""
    marker = ":assumed-role/"
    if marker not in arn:
        return ""
    return arn.split(marker, 1)[1].split("/", 1)[0]


def aws_roles(region: str) -> Inventory:
    # The role this run signs in with may share the pdt- prefix, and it is
    # not something deploy made.
    def resource(item) -> Resource | None:
        try:
            listed = aws(region, "iam", "list-role-tags", "--role-name", item["RoleName"]) or {}
        except InventoryError as error:
            # list-roles can still return a role that a destroy just deleted.
            if "(NoSuchEntity)" not in str(error):
                raise
            return None
        tags = {tag["Key"]: tag["Value"] for tag in listed.get("Tags") or []}
        return Resource("iam role", item["Arn"], tags, item["RoleName"])

    own, roles = parallel(lambda read: read(), [
        lambda: aws_caller_role(region),
        lambda: (aws(region, "iam", "list-roles") or {}).get("Roles") or []])
    found = parallel(resource, [item for item in roles
                                if item["RoleName"].startswith("pdt-")
                                and item["RoleName"] != own])
    return [item for item in found if item is not None]


def aws_log_groups(region: str) -> Inventory:
    def resource(item) -> Resource:
        arn = (item.get("logGroupArn") or item["arn"]).removesuffix(":*")
        tags = (aws(region, "logs", "list-tags-for-resource",
                    "--resource-arn", arn) or {}).get("tags") or {}
        return Resource("log group", arn, tags, item["logGroupName"])

    def groups(prefix: str) -> Inventory:
        listed = aws(region, "logs", "describe-log-groups",
                     "--log-group-name-prefix", prefix) or {}
        return parallel(resource, listed.get("logGroups") or [])

    return [found for listed in parallel(groups, AWS_LOG_PREFIXES) for found in listed]


def aws_secrets(region: str) -> Inventory:
    found = []
    for item in (aws(region, "secretsmanager", "list-secrets") or {}).get("SecretList") or []:
        if not item["Name"].startswith("pdt-"):
            continue
        tags = {tag["Key"]: tag["Value"] for tag in item.get("Tags") or []}
        found.append(Resource("secret", item["ARN"], tags, item["Name"]))
    return found


def aws_schedules(region: str) -> Inventory:
    found = []
    listed = aws(region, "scheduler", "list-schedule-groups") or {}
    for group in listed.get("ScheduleGroups") or []:
        if group["Name"] != "pdt":
            continue
        try:
            tagged, schedules = parallel(lambda read: read() or {}, [
                lambda: aws(region, "scheduler", "list-tags-for-resource",
                            "--resource-arn", group["Arn"]),
                lambda: aws(region, "scheduler", "list-schedules",
                            "--group-name", group["Name"])])
        except InventoryError as error:
            if "(ResourceNotFoundException)" not in str(error):
                raise
            found.append(Resource("schedule group", group["Arn"], {}, group["Name"]))
            continue
        tags = {tag["Key"]: tag["Value"] for tag in tagged.get("Tags") or []}
        found.append(Resource("schedule group", group["Arn"], tags, group["Name"]))
        for item in schedules.get("Schedules") or []:
            # pdt tags the group, not the schedule; membership is the marker.
            found.append(Resource("schedule", item["Arn"], dict(MANAGED), item["Name"]))
    return found


def aws_compute_environments(region: str) -> Inventory:
    listed = aws(region, "batch", "describe-compute-environments",
                 "--compute-environments", "pdt") or {}
    return [Resource("batch compute environment", item["computeEnvironmentArn"],
                     item.get("tags") or {}, item["computeEnvironmentName"])
            for item in listed.get("computeEnvironments") or []
            if item.get("status") != "DELETED"]


def aws_job_queues(region: str) -> Inventory:
    listed = aws(region, "batch", "describe-job-queues", "--job-queues", "pdt") or {}
    return [Resource("batch job queue", item["jobQueueArn"], item.get("tags") or {},
                     item["jobQueueName"])
            for item in listed.get("jobQueues") or [] if item.get("status") != "DELETED"]


def aws_job_definitions(region: str) -> Inventory:
    listed = aws(region, "batch", "describe-job-definitions", "--status", "ACTIVE") or {}
    return [Resource("batch job definition", item["jobDefinitionArn"], item.get("tags") or {},
                     item["jobDefinitionName"])
            for item in listed.get("jobDefinitions") or []
            if item["jobDefinitionName"].startswith("pdt-")]


def aws_ecs_tags(region: str, arn: str) -> dict[str, str]:
    listed = aws(region, "ecs", "list-tags-for-resource", "--resource-arn", arn) or {}
    return {tag["key"]: tag["value"] for tag in listed.get("tags") or []}


def aws_clusters(region: str) -> Inventory:
    arns = (aws(region, "ecs", "list-clusters") or {}).get("clusterArns") or []
    if not arns:
        return []
    described = aws(region, "ecs", "describe-clusters", "--clusters", *arns) or {}
    found = []
    for item in described.get("clusters") or []:
        arn, name = item["clusterArn"], item["clusterName"]
        if name != "pdt" or item.get("status") != "ACTIVE":
            continue
        found.append(Resource("ecs cluster", arn, aws_ecs_tags(region, arn), name))
    return found


def aws_task_definitions(region: str) -> Inventory:
    listed = aws(region, "ecs", "list-task-definitions",
                 "--family-prefix", "pdt-", "--status", "ACTIVE") or {}
    return parallel(lambda arn: Resource("ecs task definition", arn, aws_ecs_tags(region, arn),
                                         arn.rsplit("/", 1)[-1]),
                    listed.get("taskDefinitionArns") or [])


def aws_repositories(region: str) -> Inventory:
    def resource(item) -> Resource:
        arn = item["repositoryArn"]
        listed = aws(region, "ecr", "list-tags-for-resource", "--resource-arn", arn) or {}
        tags = {tag["Key"]: tag["Value"] for tag in listed.get("tags") or []}
        return Resource("ecr repository", arn, tags, item["repositoryName"])

    listed = (aws(region, "ecr", "describe-repositories") or {}).get("repositories") or []
    return parallel(resource, [item for item in listed
                               if item["repositoryName"] == "pdt"
                               or item["repositoryName"].startswith("pdt-")])


def aws_tagged(region: str) -> Inventory:
    listed = aws(region, "resourcegroupstaggingapi", "get-resources",
                 "--tag-filters", "Key=managed-by,Values=pdt") or {}

    def resource(item) -> Resource | None:
        arn = item["ResourceARN"]
        service = arn.split(":")[2]
        # ECS and Batch keep a deleted cluster, task definition, queue, or
        # job definition visible after deletion, and this API still returns
        # it. The ECS and Batch listings above decide those.
        if service in ("ecs", "batch"):
            return None
        # This API returns a deleted secret for up to about 30 seconds, and
        # list-secrets can miss a new one, so describe-secret decides.
        if service == "secretsmanager" and arn.split(":")[6].startswith("pdt-"):
            try:
                aws(region, "secretsmanager", "describe-secret", "--secret-id", arn)
            except InventoryError as error:
                if "(ResourceNotFoundException)" not in str(error):
                    raise
                return None
        tags = {tag["Key"]: tag["Value"] for tag in item.get("Tags") or []}
        return Resource(service, arn, tags, arn.rsplit("/", 1)[-1])

    found = parallel(resource, listed.get("ResourceTagMappingList") or [])
    return [item for item in found if item is not None]


AWS_SOURCES = (
    aws_functions, aws_roles, aws_log_groups, aws_secrets, aws_schedules,
    aws_compute_environments, aws_job_queues, aws_job_definitions,
    aws_clusters, aws_task_definitions, aws_repositories, aws_tagged,
)


def aws_inventory(settings: dict[str, str]) -> Inventory:
    # The tagging API omits an untagged leftover, so the per-kind listings
    # above it decide what exists and it only adds what they do not cover.
    found: dict[str, Resource] = {}
    for listed in parallel(lambda source: source(settings["region"]), AWS_SOURCES):
        for resource in listed:
            found.setdefault(resource.id, resource)
    return sorted(found.values(), key=lambda resource: resource.id)


def azure_deleted_vaults() -> Inventory:
    # A soft-deleted vault still owns its global name and blocks the next
    # deploy, so it counts as a leftover.
    found = []
    for item in az("keyvault", "list-deleted", "--resource-type", "vault") or []:
        if not item["name"].startswith("pdt-"):
            continue
        tags = (item.get("properties") or {}).get("tags") or {}
        found.append(Resource("soft-deleted key vault", item["id"], tags, item["name"]))
    return found


def azure_group(group_name: str) -> Inventory:
    if az("group", "exists", "--name", group_name) is not True:
        return []
    group, items = parallel(lambda read: read(), [
        lambda: az("group", "show", "--name", group_name),
        lambda: az("resource", "list", "--resource-group", group_name) or []])
    return [Resource("resource group", group["id"], group.get("tags") or {}, group["name"])] + [
        Resource(item["type"], item["id"], item.get("tags") or {}, item["name"])
        for item in items]


def azure_inventory(settings: dict[str, str]) -> Inventory:
    # A named environment is the user's own, so its group is not pdt's to empty.
    groups = [settings["resource_group"]]
    if not settings["environment"]:
        groups.append(AZURE_SHARED_GROUP)
    listed = parallel(lambda read: read(), [
        azure_deleted_vaults, *(functools.partial(azure_group, name) for name in groups)])
    return [found for resources in listed for found in resources]


def google_cloud_inventory(settings: dict[str, str]) -> Inventory:
    project, region = settings["project"], settings["region"]
    found = []
    assets = gcloud("asset", "search-all-resources",
                    f"--scope=projects/{project}",
                    "--asset-types=" + ",".join(GOOGLE_DESCRIBE)) or []
    for item in assets:
        name = str(item.get("displayName") or item["name"]).rsplit("/", 1)[-1]
        if not name.startswith("pdt"):
            continue
        describe = GOOGLE_DESCRIBE[item["assetType"]](name, item.get("location") or region)
        error = gcloud_error(*describe, "--project", project)
        if google_not_found(error):
            continue
        note = f"describe failed: {error}" if error else ""
        found.append(Resource(item["assetType"], item["name"],
                              dict(item.get("labels") or {}), name, note))
    jobs = gcloud("scheduler", "jobs", "list",
                  "--location", region, "--project", project) or []
    for item in jobs:
        name = str(item["name"]).rsplit("/", 1)[-1]
        if not name.startswith("pdt"):
            continue
        # A Cloud Scheduler job takes no labels, so pdt marks it by description.
        managed = str(item.get("description") or "").startswith("Managed by PDT")
        found.append(Resource("cloudscheduler.googleapis.com/Job", item["name"],
                              dict(MANAGED) if managed else {}, name))
    # The account this run signs in with may share the pdt prefix, and it is
    # not something deploy made.
    own = gcloud("config", "get-value", "account") or ""
    accounts = gcloud("iam", "service-accounts", "list", "--project", project) or []
    for item in accounts:
        name = str(item["email"]).split("@", 1)[0]
        if not name.startswith("pdt") or item["email"] == own:
            continue
        # A service account takes no labels, so pdt marks it by description.
        managed = item.get("description") == "Managed by PDT"
        found.append(Resource("iam.googleapis.com/ServiceAccount", item["name"],
                              dict(MANAGED) if managed else {}, name))
    return found


def windows_inventory(_settings: dict[str, str]) -> Inventory:
    tasks = run_json([
        "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-Command", WINDOWS_TASKS])
    if isinstance(tasks, dict):
        tasks = [tasks]
    found = []
    for item in tasks or []:
        name = item["TaskName"]
        # deploy_windows.py writes this prefix; a task carries no other marker.
        managed = str(item.get("Description") or "").startswith("Managed by pdt;")
        found.append(Resource("scheduled task", f"{item.get('TaskPath') or ''}{name}",
                              dict(MANAGED) if managed else {}, name))
    return found


INVENTORIES = {
    "aws": aws_inventory,
    "azure": azure_inventory,
    "google-cloud": google_cloud_inventory,
    "windows": windows_inventory,
}

# Each entry reads the same places the matching provider module reads.
SETTINGS = {
    "aws": lambda platform: {
        "region": platform.get("region") or os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION") or "",
    },
    "azure": lambda platform: {
        "resource_group": platform.get("resource_group")
        or os.environ.get("PDT_AZURE_RESOURCE_GROUP") or "pdt",
        "environment": platform.get("environment")
        or os.environ.get("PDT_AZURE_CONTAINER_APPS_ENVIRONMENT") or "",
    },
    "google-cloud": lambda platform: {
        "project": platform.get("project")
        or os.environ.get("PDT_GOOGLE_CLOUD_PROJECT") or "",
        "region": platform.get("region")
        or os.environ.get("PDT_GOOGLE_CLOUD_REGION") or "us-central1",
    },
    "windows": lambda _platform: {},
}
