#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.15"
# dependencies = [
#     "boto3",
#     "boto3[crt]; sys_platform != 'win32' or platform_machine != 'ARM64'",
#     "pyyaml",
#     "rich",
#     "python-dotenv",
#     "backoff",
#     "fsspec",
#     "s3fs>=2024",
#     "duckdb",
#     "certifi",
# ]
# ///
"""Deploy an app to AWS.

Shared login, IAM, secret, log, and schedule code lives here. The job
itself, a scheduled AWS Batch job on Fargate, is in deploy_aws_batch.py.

The deploy and the SSO sign-in talk to AWS through boto3. Only `pdt aws`
runs AWS CLI v2 through `uvx`. Credentials live in ~/.aws.
"""

from __future__ import annotations

import argparse
import configparser
import functools
import hashlib
import importlib.util
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse

import boto3
import certifi
import botocore.session
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, MissingDependencyException

if "pdt" not in sys.modules:
    _package = Path(__file__).resolve().parent
    _spec = importlib.util.spec_from_file_location("pdt", _package / "__init__.py",
                                                   submodule_search_locations=[str(_package)])
    sys.modules["pdt"] = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(sys.modules["pdt"])
from pdt import config, console, storage_cli
from pdt.deploy_common import (
    AUDIT_NAME, AUDIT_RETENTION_DAYS, STORE_PREFIX, STORE_TAGS, CostEstimate, audit_kept_line,
    cached_price, convert_from_usd, data_store_kept_line, destroy_everything, everything_hint,
    fail, fetch_json, run_main, store_cost_label, store_delete_line, store_kept_line, store_name,
    store_suffix)
from pdt.utils import email_auth
from pdt.utils.env_secret import private_file
from pdt.utils.storage import Store

AWS_CLI_V2 = "awscli @ https://github.com/aws/aws-cli/archive/refs/tags/2.36.49.tar.gz"
MANAGED_TAGS = {"managed-by": "pdt"}
SCHEDULE_GROUP = "pdt"
ASSUMED_RUN_MINUTES = 5.0
RECENT_RUNS = 3
PRICE_LIST_URL = "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/{offer}/current/{region}/index.json"
ROLE_PROPAGATION_DELAYS = (1, 2, 4, 8)
CONFLICT_CODES = {"ConcurrentModification", "ConcurrentModificationException",
                  "OperationAborted"}
CONFLICT_DELAYS = (1, 2, 4, 8)
NEW_BUCKET_DELAYS = (1, 2, 4)
LOG_RETENTION_DAYS = 30
# preflight alone sends one SimulatePrincipalPolicy per policy statement, and IAM
# throttles that burst. The default legacy mode waits at most 15 seconds in all.
RETRIES = Config(retries={"mode": "standard", "total_max_attempts": 8})
PREFLIGHT_PASSES = "aws_preflight_passes"
PREFLIGHT_VALID_SECONDS = 24 * 3600
SSO_OIDC = Config(signature_version=UNSIGNED, connect_timeout=5, read_timeout=10,
                  retries={"mode": "standard", "total_max_attempts": 2})
# boto3.client shares one default session, which is not safe to use from two threads at once.
CLIENT_LOCK = threading.Lock()
PORTAL_ENV = re.compile(r'<script[^>]*\bid="env"[^>]*>(.*?)</script>', re.DOTALL)
COMMON_ACTIONS = [
    "iam:CreateRole",
    "iam:DeleteRole",
    "iam:DeleteRolePolicy",
    "iam:GetRole",
    "iam:GetRolePolicy",
    "iam:ListRolePolicies",
    "iam:ListRoleTags",
    "iam:PassRole",
    "iam:PutRolePolicy",
    "iam:SimulatePrincipalPolicy",
    "iam:TagRole",
    "iam:UpdateAssumeRolePolicy",
    "logs:CreateLogGroup",
    "logs:DeleteLogGroup",
    "logs:DescribeLogGroups",
    "logs:DescribeLogStreams",
    "logs:FilterLogEvents",
    "logs:GetLogEvents",
    "logs:ListTagsForResource",
    "logs:PutRetentionPolicy",
    "logs:StartLiveTail",
    "logs:TagResource",
    "scheduler:CreateSchedule",
    "scheduler:CreateScheduleGroup",
    "scheduler:DeleteSchedule",
    "scheduler:DeleteScheduleGroup",
    "scheduler:GetSchedule",
    "scheduler:GetScheduleGroup",
    "scheduler:ListSchedules",
    "scheduler:TagResource",
    "scheduler:UpdateSchedule",
    "secretsmanager:CreateSecret",
    "secretsmanager:DeleteSecret",
    "secretsmanager:DescribeSecret",
    "secretsmanager:GetSecretValue",
    "secretsmanager:PutSecretValue",
    "secretsmanager:RestoreSecret",
    "secretsmanager:TagResource",
    "s3:CreateBucket",
    "s3:GetBucketTagging",
    "s3:GetObject",
    "s3:ListBucket",
    "s3:PutBucketPublicAccessBlock",
    "s3:PutBucketTagging",
]
# The audit logs (deploy_common.AUDIT_NAME): a CloudTrail trail and the S3 bucket it writes to.
AUDIT_ACTIONS = [
    "cloudtrail:AddTags",
    "cloudtrail:CreateTrail",
    "cloudtrail:DescribeTrails",
    "cloudtrail:GetEventSelectors",
    "cloudtrail:GetTrailStatus",
    "cloudtrail:ListTags",
    "cloudtrail:PutEventSelectors",
    "cloudtrail:StartLogging",
    "cloudtrail:UpdateTrail",
    "s3:CreateBucket",
    "s3:GetBucketPolicy",
    "s3:GetBucketTagging",
    "s3:GetLifecycleConfiguration",
    "s3:ListBucket",
    "s3:PutBucketPolicy",
    "s3:PutBucketPublicAccessBlock",
    "s3:PutBucketTagging",
    "s3:PutEncryptionConfiguration",
    "s3:PutLifecycleConfiguration",
]
# What `pdt destroy --everything` adds (deploy_common.destroy_everything): deleting the data
# store and the audit logs. Their scopes in POLICY_SCOPES are marked "everything", so no other
# command asks for them, and the build bucket's s3:DeleteBucket never reaches these buckets.
EVERYTHING_ACTIONS = [
    "cloudtrail:DeleteTrail",
    "s3:DeleteBucket",
    "s3:DeleteObject",
]

ROLE_ARN = "arn:aws:iam::{account}:role/pdt-*"
# The trail logs every region, and its home is the region of the deploy that created it, so its
# ARN may name any region.
AUDIT_TRAIL_ARN = f"arn:aws:cloudtrail:*:{{account}}:trail/{AUDIT_NAME}"
LOG_GROUP_ARNS = [
    "arn:aws:logs:{region}:{account}:log-group:/pdt/*",
    "arn:aws:logs:{region}:{account}:log-group:/pdt/*:*",
    # The /ecs/pdt-<app> name of a Fargate deployment, which destroy still removes.
    "arn:aws:logs:{region}:{account}:log-group:/ecs/pdt-*",
    "arn:aws:logs:{region}:{account}:log-group:/ecs/pdt-*:*",
]
BATCH_ARNS = {
    "compute_environment": "arn:aws:batch:{region}:{account}:compute-environment/pdt",
    "job_queue": "arn:aws:batch:{region}:{account}:job-queue/pdt",
    "job_definition": "arn:aws:batch:{region}:{account}:job-definition/pdt-*",
    "job_definition_revision": "arn:aws:batch:{region}:{account}:job-definition/pdt-*:*",
}
SECURITY_GROUP_ARN = "arn:aws:ec2:{region}:{account}:security-group/*"
BUILD_BUCKET_PREFIX = "pdt-build"
# Each action pdt calls, grouped with the ARNs of the pdt resources it touches.
# deployer_policy prints these and preflight simulates them, so both agree.
POLICY_SCOPES = [
    {"Action": ["iam:CreateRole", "iam:DeleteRole", "iam:DeleteRolePolicy", "iam:GetRole",
                "iam:GetRolePolicy", "iam:ListRolePolicies", "iam:ListRoleTags",
                "iam:PutRolePolicy", "iam:TagRole", "iam:UpdateAssumeRolePolicy"],
     "Resource": [ROLE_ARN]},
    # The job definition hands the execution and job roles to Batch, which runs them
    # as ECS tasks; the schedule hands its role to the scheduler, and the CodeBuild
    # project its role to CodeBuild.
    {"Action": ["iam:PassRole"], "Resource": [ROLE_ARN],
     "Condition": {"StringEquals": {"iam:PassedToService": [
         "batch.amazonaws.com", "codebuild.amazonaws.com", "ecs-tasks.amazonaws.com",
         "scheduler.amazonaws.com"]}}},
    # Creating the compute environment creates Batch's service-linked role on first use.
    {"Action": ["iam:CreateServiceLinkedRole"],
     "Resource": ["arn:aws:iam::{account}:role/aws-service-role/batch.amazonaws.com/*"],
     "Condition": {"StringEquals": {"iam:AWSServiceName": ["batch.amazonaws.com"]}}},
    # preflight checks the operator's own login, which has no pdt name.
    {"Action": ["iam:SimulatePrincipalPolicy"],
     "Resource": ["arn:aws:iam::{account}:user/*", "arn:aws:iam::{account}:role/*"]},
    {"Action": ["logs:CreateLogGroup", "logs:DeleteLogGroup", "logs:DescribeLogStreams",
                "logs:FilterLogEvents", "logs:ListTagsForResource",
                "logs:PutRetentionPolicy", "logs:StartLiveTail", "logs:TagResource"],
     "Resource": LOG_GROUP_ARNS},
    # GetLogEvents reads a log stream, which only the ":*" group ARNs cover.
    {"Action": ["logs:GetLogEvents"],
     "Resource": [arn for arn in LOG_GROUP_ARNS if arn.endswith(":*")]},
    {"Action": ["scheduler:CreateSchedule", "scheduler:DeleteSchedule",
                "scheduler:GetSchedule", "scheduler:UpdateSchedule"],
     "Resource": [f"arn:aws:scheduler:{{region}}:{{account}}:schedule/{SCHEDULE_GROUP}/*"]},
    {"Action": ["scheduler:CreateScheduleGroup", "scheduler:DeleteScheduleGroup",
                "scheduler:GetScheduleGroup", "scheduler:TagResource"],
     "Resource": [f"arn:aws:scheduler:{{region}}:{{account}}:schedule-group/{SCHEDULE_GROUP}"]},
    {"Action": ["secretsmanager:CreateSecret", "secretsmanager:DeleteSecret",
                "secretsmanager:DescribeSecret", "secretsmanager:GetSecretValue",
                "secretsmanager:PutSecretValue", "secretsmanager:RestoreSecret",
                "secretsmanager:TagResource"],
     "Resource": ["arn:aws:secretsmanager:{region}:{account}:secret:pdt-*"]},
    {"Action": ["s3:CreateBucket", "s3:GetBucketTagging", "s3:ListBucket",
                "s3:PutBucketPublicAccessBlock", "s3:PutBucketTagging"],
     "Resource": [f"arn:aws:s3:::{STORE_PREFIX}-*"]},
    {"Action": ["s3:GetObject"], "Resource": [f"arn:aws:s3:::{STORE_PREFIX}-*/*"]},
    {"Action": ["cloudtrail:AddTags", "cloudtrail:CreateTrail", "cloudtrail:GetEventSelectors",
                "cloudtrail:GetTrailStatus", "cloudtrail:ListTags", "cloudtrail:PutEventSelectors",
                "cloudtrail:StartLogging", "cloudtrail:UpdateTrail"],
     "Resource": [AUDIT_TRAIL_ARN]},
    {"Action": ["s3:CreateBucket", "s3:GetBucketPolicy", "s3:GetBucketTagging",
                "s3:GetLifecycleConfiguration", "s3:ListBucket", "s3:PutBucketPolicy",
                "s3:PutBucketPublicAccessBlock", "s3:PutBucketTagging",
                "s3:PutEncryptionConfiguration", "s3:PutLifecycleConfiguration"],
     "Resource": [f"arn:aws:s3:::{AUDIT_NAME}-*"]},
    {"Action": ["s3:CreateBucket", "s3:DeleteBucket", "s3:GetBucketTagging", "s3:ListBucket",
                "s3:PutBucketPublicAccessBlock", "s3:PutBucketTagging",
                "s3:PutLifecycleConfiguration"],
     "Resource": [f"arn:aws:s3:::{BUILD_BUCKET_PREFIX}-*"]},
    {"Action": ["s3:DeleteObject", "s3:PutObject"],
     "Resource": [f"arn:aws:s3:::{BUILD_BUCKET_PREFIX}-*/*"]},
    {"Action": ["codebuild:BatchGetBuilds", "codebuild:BatchGetProjects",
                "codebuild:CreateProject", "codebuild:DeleteProject", "codebuild:StartBuild",
                "codebuild:UpdateProject"],
     "Resource": ["arn:aws:codebuild:{region}:{account}:project/pdt"]},
    {"Action": ["ecr:BatchCheckLayerAvailability", "ecr:BatchDeleteImage",
                "ecr:CompleteLayerUpload", "ecr:CreateRepository", "ecr:DeleteRepository",
                "ecr:DescribeImages", "ecr:DescribeRepositories", "ecr:GetLifecyclePolicy",
                "ecr:InitiateLayerUpload", "ecr:ListImages", "ecr:PutImage",
                "ecr:PutLifecyclePolicy", "ecr:TagResource", "ecr:UploadLayerPart"],
     "Resource": ["arn:aws:ecr:{region}:{account}:repository/pdt"]},
    {"Action": ["batch:CreateComputeEnvironment", "batch:DeleteComputeEnvironment",
                "batch:UpdateComputeEnvironment"],
     "Resource": [BATCH_ARNS["compute_environment"]]},
    # A job queue names the compute environment it feeds, so its calls touch both.
    {"Action": ["batch:CreateJobQueue", "batch:UpdateJobQueue"],
     "Resource": [BATCH_ARNS["job_queue"], BATCH_ARNS["compute_environment"]]},
    {"Action": ["batch:DeleteJobQueue"], "Resource": [BATCH_ARNS["job_queue"]]},
    {"Action": ["batch:DeregisterJobDefinition", "batch:RegisterJobDefinition"],
     "Resource": [BATCH_ARNS["job_definition"], BATCH_ARNS["job_definition_revision"]]},
    # pdt start submits the job the schedule would submit, so it names both.
    {"Action": ["batch:SubmitJob"],
     "Resource": [BATCH_ARNS["job_definition"], BATCH_ARNS["job_definition_revision"],
                  BATCH_ARNS["job_queue"]]},
    {"Action": ["batch:TagResource", "batch:UntagResource"],
     "Resource": list(BATCH_ARNS.values())},
    # Destroy still clears the cluster a Fargate deployment of the same app left behind.
    {"Action": ["ecs:DeleteCluster", "ecs:DescribeClusters"],
     "Resource": ["arn:aws:ecs:{region}:{account}:cluster/pdt"]},
    {"Action": ["ecs:ListTagsForResource"],
     "Resource": ["arn:aws:ecs:{region}:{account}:cluster/pdt",
                  "arn:aws:ecs:{region}:{account}:task-definition/pdt-*:*"]},
    # A security group's ARN holds its id, not its name, so the managed-by tag scopes it.
    # CreateTags is allowed only inside CreateSecurityGroup, so no other group can gain the tag.
    {"Action": ["ec2:CreateSecurityGroup"], "Resource": ["arn:aws:ec2:{region}:{account}:vpc/*"]},
    {"Action": ["ec2:CreateSecurityGroup"], "Resource": [SECURITY_GROUP_ARN],
     "Condition": {"StringEquals": {"aws:RequestTag/managed-by": ["pdt"]}}},
    {"Action": ["ec2:CreateTags"], "Resource": [SECURITY_GROUP_ARN],
     "Condition": {"StringEquals": {"ec2:CreateAction": ["CreateSecurityGroup"]}}},
    {"Action": ["ec2:DeleteSecurityGroup"], "Resource": [SECURITY_GROUP_ARN],
     "Condition": {"StringEquals": {"aws:ResourceTag/managed-by": ["pdt"]}}},
    {"Action": [
        "batch:DescribeComputeEnvironments",  # Batch Describe and List calls take no resource ARN.
        "batch:DescribeJobDefinitions",
        "batch:DescribeJobQueues",
        "batch:DescribeJobs",
        "batch:ListJobs",
        # It lists the trails of the region it is sent to, and pdt filters them by name.
        "cloudtrail:DescribeTrails",
        "ec2:DescribeSecurityGroups",  # EC2 Describe calls take no resource ARN.
        "ec2:DescribeSubnets",
        "ec2:DescribeVpcs",
        "ecr:GetAuthorizationToken",  # AWS allows only "*".
        "ecs:DeregisterTaskDefinition",  # AWS allows only "*".
        "ecs:ListTaskDefinitionFamilies",  # List calls take no resource ARN.
        "ecs:ListTaskDefinitions",
        "ecs:ListTasks",  # Scoped by container instance, not cluster; kept on "*" to be safe.
        "logs:DescribeLogGroups",  # Unsure it honors a log group ARN; kept on "*" to be safe.
        "scheduler:ListSchedules",  # List calls take no resource ARN.
     ],
     "Resource": ["*"]},
    # pdt destroy --everything deletes the data store, the trail, and the bucket it writes to.
    {"Action": ["cloudtrail:DeleteTrail"], "Resource": [AUDIT_TRAIL_ARN], "everything": True},
    {"Action": ["s3:DeleteBucket"],
     "Resource": [f"arn:aws:s3:::{STORE_PREFIX}-*", f"arn:aws:s3:::{AUDIT_NAME}-*"],
     "everything": True},
    {"Action": ["s3:DeleteObject"],
     "Resource": [f"arn:aws:s3:::{STORE_PREFIX}-*/*", f"arn:aws:s3:::{AUDIT_NAME}-*/*"],
     "everything": True},
]


def error_code(exc: Exception) -> str:
    return getattr(exc, "response", {}).get("Error", {}).get("Code", "")


def not_found(exc: Exception) -> bool:
    if error_code(exc) in {
        "NoSuchEntity", "ResourceNotFoundException", "ResourceNotFound",
        "ClusterNotFoundException", "RepositoryNotFoundException", "ImageNotFoundException",
        "InvalidGroup.NotFound", "LifecyclePolicyNotFoundException",
    }:
        return True
    # ECS and Batch report a missing task definition family or job queue as a
    # generic ClientException.
    message = getattr(exc, "response", {}).get("Error", {}).get("Message", "")
    return error_code(exc) == "ClientException" and (
        "Unable to describe task definition" in message or "does not exist" in message)


def already_exists(exc: Exception) -> bool:
    if error_code(exc) in {
        "EntityAlreadyExists", "RepositoryAlreadyExistsException", "InvalidGroup.Duplicate",
        "ResourceAlreadyExistsException", "ConflictException", "BucketAlreadyOwnedByYou",
    }:
        return True
    # Batch reports an existing job queue or compute environment as a generic ClientException.
    message = getattr(exc, "response", {}).get("Error", {}).get("Message", "")
    return error_code(exc) == "ClientException" and "already exists" in message.lower()


def create_if_absent(call, **kwargs) -> bool:
    """Run a create call; False when AWS answers that the resource already exists.

    A deploy of another app, in another process, can create a shared resource between our
    check and our create.
    """
    try:
        call(**kwargs)
    except Exception as exc:
        if not already_exists(exc):
            raise
        return False
    return True


def with_conflict_retry(operation, name: str, sleep=time.sleep):
    """Run `operation` again while a deploy of another app changes the same shared resource."""
    return retry(operation, lambda exc: error_code(exc) in CONFLICT_CODES, name,
                 "changed by another deploy", "changed", CONFLICT_DELAYS, sleep, result=False)


def delete_if_present(call, **kwargs) -> bool:
    """Run a delete call; False when AWS answers that the resource is already gone.

    A sibling app's destroy can remove a shared resource between our check and our delete.
    """
    try:
        call(**kwargs)
    except Exception as exc:
        if not not_found(exc):
            raise
        return False
    return True


def role_propagation_error(exc: Exception) -> bool:
    code = error_code(exc)
    response_message = getattr(exc, "response", {}).get("Error", {}).get("Message", "")
    message = f"{exc} {response_message}".lower()
    return (
        code in {"InvalidParameterValueException", "ValidationException",
                 "ClientException", "InvalidParameterException", "InvalidInputException"}
        and "role" in message
        and any(fragment in message for fragment in (
            "cannot be assumed", "could not be assumed", "does not exist",
            "not valid", "unable to assume", "assume the role", "pass role",
            "not authorized to perform: sts:assumerole",
        ))
    )


def retry(operation, retryable, name: str, state: str, end: str, delays: tuple[int, ...],
          sleep=time.sleep, result: bool = True):
    with console.wait_on(name, end, result=result) as wait:
        for delay in (*delays, None):
            try:
                return operation()
            except Exception as exc:
                if delay is None or not retryable(exc):
                    raise
                wait.now(state)
                sleep(delay)
    raise AssertionError("unreachable")


def with_role_propagation_retry(operation, sleep=time.sleep):
    return retry(operation, role_propagation_error, "IAM role", "not visible yet",
                 "visible", ROLE_PROPAGATION_DELAYS, sleep, result=False)


def adopt_account(app: dict, session) -> str:
    # AWS gives one account per credential set, so there is nothing to pick.
    identity = session.client("sts", config=RETRIES).get_caller_identity()
    account = identity["Account"]
    console.field("These credentials belong to AWS account", account)
    console.bullet(console.value(identity["Arn"]))
    config.save_platform_key(app, "account", account)
    return account


def aws_settings(app: dict, session) -> tuple[str, str]:
    platform = app["platform"]
    account = str(platform.get("account") or "").strip()
    if not account:
        account = adopt_account(app, session)
    region = str(platform.get("region") or session.region_name or
                 os.environ.get("AWS_DEFAULT_REGION") or "")
    if not region:
        fail(f"AWS region is required; set {console.value('platform.region')}, "
             f"{console.value('AWS_REGION')}, or {console.value('AWS_DEFAULT_REGION')}")
    return account, region


def iam_tags(extra: dict[str, str] | None = None) -> list[dict[str, str]]:
    return [{"Key": key, "Value": value}
            for key, value in {**MANAGED_TAGS, **(extra or {})}.items()]


def has_managed_tag(tags: list[dict], key_name: str, value_name: str) -> bool:
    return any(tag.get(key_name) == "managed-by" and tag.get(value_name) == "pdt"
               for tag in tags)


def deployer_policy(actions: list[str], account: str, region: str) -> dict:
    """The policy that grants `actions` on pdt's resources. A scope marked "everything" counts
    only in `pdt destroy --everything` (deploy_common.destroy_everything)."""
    wanted = set(actions)
    statements = []
    everything = destroy_everything()
    for scope in POLICY_SCOPES:
        if scope.get("everything") and not everything:
            continue
        granted = [action for action in scope["Action"] if action in wanted]
        if not granted:
            continue
        statement = {"Effect": "Allow", "Action": granted, "Resource": [
            arn.format(account=account, region=region) for arn in scope["Resource"]]}
        if "Condition" in scope:
            statement["Condition"] = scope["Condition"]
        statements.append(statement)
    unscoped = wanted - {action for scope in POLICY_SCOPES for action in scope["Action"]}
    if unscoped:
        raise AssertionError(f"POLICY_SCOPES has no resource for {sorted(unscoped)}")
    return {"Version": "2012-10-17", "Statement": statements}


def simulations(policy: dict) -> list[dict]:
    """One SimulatePrincipalPolicy request per statement, with its ARNs and condition,
    so a login holding exactly the printed policy passes."""
    requests = []
    for statement in policy["Statement"]:
        request = {"ActionNames": statement["Action"]}
        if statement["Resource"] != ["*"]:
            request["ResourceArns"] = statement["Resource"]
        passed = statement.get("Condition", {}).get("StringEquals", {})
        requests += [
            {**request, "ContextEntries": [{
                "ContextKeyName": key, "ContextKeyValues": [value], "ContextKeyType": "string"}]}
            for key, values in passed.items() for value in values] or [request]
    return requests


def print_permission_help(identity: str, detail: str, actions: list[str],
                          account: str, region: str) -> None:
    console.warn("AWS blocked this deployment because the current login lacks a permission.")
    if detail:
        console.say(f"AWS said: {console.escape(detail)}")
    console.field("Current AWS login", identity)
    console.say("Send the policy below to the person who manages your AWS account.")
    console.say("Ask them to add it to this login, then run the same command again.")
    console.say(console.escape(json.dumps(deployer_policy(actions, account, region), indent=2)))


def principal_arn(identity_arn: str, account: str) -> str:
    marker = f"arn:aws:sts::{account}:assumed-role/"
    if identity_arn.startswith(marker):
        role_name = identity_arn[len(marker):].split("/", 1)[0]
        return f"arn:aws:iam::{account}:role/{role_name}"
    return identity_arn


def can_ask() -> bool:
    return email_auth.can_prompt(None)


def ask(prompt: str) -> str:
    try:
        return console.read(prompt)
    except EOFError:
        return ""


def choose(labels: list[str], default: int = 0, details: list[str] | None = None) -> str:
    """The number of the label the user chooses in a menu, as the text a typed answer has,
    or "" at the end of input."""
    try:
        return str(console.choose_one(labels, default, details) + 1)
    except EOFError:
        return ""


def choose_profile(app: dict, session) -> str:
    profiles = session.available_profiles
    if not profiles:
        if not can_ask():
            fail(f"no AWS profile is on this computer; create one, then add "
                 f"`{console.value('profile: <name>')}` under {console.value('platform:')} in "
                 f"{console.value('pdt.yml')}, or set {console.value('AWS_ACCESS_KEY_ID')} and "
                 f"{console.value('AWS_SECRET_ACCESS_KEY')}")
        return save_profile(app, create_profile(app))
    if len(profiles) == 1:
        console.field("Using the only AWS profile on this computer", profiles[0])
        return profiles[0]
    if not can_ask():
        fail(f"no AWS profile selected; add `{console.value('profile: <name>')}` under "
             f"{console.value('platform:')} in {console.value('pdt.yml')}, or set "
             f"{console.value('AWS_PROFILE=<name>')} "
             f"(profiles: {', '.join(console.value(profile) for profile in profiles)})")
    console.heading("No AWS profile is selected. Profiles on this computer:")
    numbered = True
    if console.can_menu():
        answer = choose([*profiles, "Another profile"])
        if answer == str(len(profiles) + 1):
            numbered = False
            answer = ask("Type the name of the profile: ")
    else:
        for number, profile in enumerate(profiles, start=1):
            console.choice(number, profile)
        answer = ask(f"Which profile do you want to use? [1-{len(profiles)}] ")
    if numbered and answer.isdigit() and 1 <= int(answer) <= len(profiles):
        profile = profiles[int(answer) - 1]
    elif answer in profiles:
        profile = answer
    else:
        fail(f"no AWS profile selected; add `{console.value('profile: <name>')}` under "
             f"{console.value('platform:')} in {console.value('pdt.yml')}, or set "
             f"{console.value('AWS_PROFILE=<name>')}")
    return save_profile(app, profile)


def save_profile(app: dict, profile: str) -> str:
    config.save_platform_key(app, "profile", profile)
    return profile


def aws_file(variable: str, name: str) -> Path:
    return Path(os.path.expanduser(os.environ.get(variable) or os.path.join("~", ".aws", name)))


def sections(path: Path) -> list[str]:
    parser = configparser.RawConfigParser()
    parser.read(path)
    return parser.sections()


def append_section(path: Path, header: str, values: dict[str, str]) -> None:
    """Add a section at the end of an AWS config file, so its comments and order stay."""
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.read_text() if path.exists() else ""
    gap = ("" if old.endswith("\n") else "\n") + "\n" if old else ""
    lines = [f"[{header}]", *(f"{key} = {setting}" for key, setting in values.items())]
    with path.open("a") as file:
        file.write(gap + "\n".join(lines) + "\n")


def create_profile(app: dict) -> str:
    console.warn("No AWS profile is on this computer yet.")
    console.heading("How do you sign in to AWS?")
    labels = ["AWS IAM Identity Center (single sign-on)", "An access key"]
    details = ["recommended", "an access key ID and secret access key"]
    if console.can_menu():
        answer = choose(labels, details=details)
    else:
        console.choice(1, labels[0], details[0])
        console.choice(2, labels[1], details[1])
        answer = ask("Which one? [1-2] ") or "1"
    if answer == "1":
        return create_sso_profile(app)
    if answer == "2":
        return create_key_profile()
    fail("no AWS profile created; run the same command again and choose 1 or 2")


def pick(options: list[tuple[str, str]], only: str, question: str) -> str:
    """The id of one (id, name) option: the only one, or the one the user picks by number or id."""
    if len(options) == 1:
        key, label = options[0]
        console.field(only, key if key == label else f"{label} ({key})")
        return key
    details = ["" if key == label else key for key, label in options]
    if console.can_menu():
        console.heading(console.escape(question))
        answer = choose([label for _, label in options], details=details)
    else:
        for number, (_, label) in enumerate(options, start=1):
            console.choice(number, label, details[number - 1])
        answer = ask(f"{question} [1-{len(options)}] ")
    if answer.isdigit() and 1 <= int(answer) <= len(options):
        return options[int(answer) - 1][0]
    if answer in {key for key, _ in options}:
        return answer
    fail(f"no choice made; run the same command again and choose 1 to {len(options)}")


def create_sso_profile(app: dict) -> str:
    url = console.ask("Your AWS access portal URL (for example "
                      "https://d-1234567890.awsapps.com/start)")
    url = url.strip("\"' ").split("#", 1)[0].rstrip("/")
    if not url:
        fail("no AWS access portal URL given; run the same command again and paste the URL "
             "your AWS administrator sent you")
    name = (urlparse(url).hostname or "").split(".")[0] or "pdt"
    region, started = find_sso_region(url, app["platform"].get("region") or "")
    console.field("Your IAM Identity Center is in", region)
    token = sso_finish(started, name, url, region)
    sso = boto3.client("sso", region_name=region, config=Config(signature_version=UNSIGNED))
    accounts = [(account["accountId"], account.get("accountName") or account["accountId"])
                for page in sso.get_paginator("list_accounts").paginate(accessToken=token)
                for account in page["accountList"]]
    if not accounts:
        fail("your AWS access portal has no account for you yet; ask your AWS administrator "
             "for access")
    account = pick(accounts, "Using your only AWS account", "Which account should hold your jobs?")
    roles = [(role["roleName"], role["roleName"])
             for page in sso.get_paginator("list_account_roles").paginate(
                 accessToken=token, accountId=account)
             for role in page["roleList"]]
    if not roles:
        fail(f"you have no role in AWS account {console.value(account)} yet; ask your AWS "
             f"administrator for access")
    role = pick(roles, "Using your only role in this account", "Which role should pdt use?")
    profile = f"{role}-{account}"
    path = aws_file("AWS_CONFIG_FILE", "config")
    present = sections(path)
    if f"sso-session {name}" not in present:
        append_section(path, f"sso-session {name}", {
            "sso_start_url": url, "sso_region": region,
            "sso_registration_scopes": "sso:account:access"})
    settings = {"sso_session": name, "sso_account_id": account, "sso_role_name": role}
    if app["platform"].get("region"):
        settings["region"] = app["platform"]["region"]
    if f"profile {profile}" not in present:
        append_section(path, f"profile {profile}", settings)
    console.done(f"Created AWS profile {console.value(profile)} in {console.value(path)}.")
    return profile


def create_key_profile() -> str:
    key_id = console.ask("Access key ID")
    secret = console.secret("Secret access key (hidden): ")
    if not key_id or not secret:
        fail("no access key given; run the same command again and paste the access key ID "
             "and the secret access key")
    path = aws_file("AWS_SHARED_CREDENTIALS_FILE", "credentials")
    if "default" in sections(path):
        fail(f"{console.value(path)} already holds a profile named {console.value('default')}; "
             f"add `{console.value('profile: default')}` under {console.value('platform:')} in "
             f"{console.value('pdt.yml')}")
    path.parent.mkdir(parents=True, exist_ok=True)
    private_file(path)
    append_section(path, "default", {"aws_access_key_id": key_id, "aws_secret_access_key": secret})
    console.done(f"Created AWS profile {console.value('default')} in {console.value(path)}.")
    return "default"


def aws_cli() -> list[str]:
    """Return the command that starts the pinned AWS CLI.

    PyPI has only version 1 of the AWS CLI. pdt uses version 2, so uvx
    installs it from a source archive on GitHub (AWS_CLI_V2).

    Without --offline, uvx sends a request to GitHub each time it starts,
    to check the archive. It does this also when the CLI is already in the
    uv cache. If the request fails, uvx stops, and the pdt command fails.

    To prevent this, the function first runs uvx with --offline and an empty
    Python command. This test passes only if the CLI is in the uv cache.
    - If the test passes, the command uses --offline. uvx starts the cached
      CLI and sends no request to GitHub.
    - If the test fails, the command does not use --offline. uvx downloads
      the archive and installs the CLI.
    """
    cached = subprocess.run(["uvx", "--offline", "--from", AWS_CLI_V2, "python", "-c", ""],
                            capture_output=True).returncode == 0
    if not cached:
        console.status("Installing the AWS CLI. This happens once and can take several minutes...")
    return ["uvx", *(["--offline"] if cached else []), "--from", AWS_CLI_V2, "aws"]


def utc_text(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def portal_html(start_url: str) -> str:
    context = ssl.create_default_context(cafile=certifi.where())
    with urllib.request.urlopen(start_url + "/", timeout=10, context=context) as response:
        return response.read().decode()


def portal_region(start_url: str) -> str:
    """The region the access portal page names in its env script, or "". The page is not a
    documented API, so any surprise counts as no answer."""
    try:
        match = PORTAL_ENV.search(portal_html(start_url))
        return str(json.loads(match.group(1)).get("region") or "") if match else ""
    except (OSError, ValueError, AttributeError):
        return ""


def sso_start(start_url: str, region: str) -> tuple:
    """Register pdt and start a device sign-in; AWS refuses a start URL from another region."""
    with CLIENT_LOCK:
        oidc = boto3.client("sso-oidc", region_name=region, config=SSO_OIDC)
    client = oidc.register_client(clientName="pdt", clientType="public",
                                  scopes=["sso:account:access"])
    device = oidc.start_device_authorization(
        clientId=client["clientId"], clientSecret=client["clientSecret"], startUrl=start_url)
    return oidc, client, device


def sso_region(start_url: str, first: list[str]) -> tuple[str, tuple] | None:
    """The region whose IAM Identity Center accepts the start URL. One region at most accepts
    it, so the first answer wins and a region that does not answer delays nothing."""
    candidates = list(dict.fromkeys([*first, *boto3.Session().get_available_regions("sso-oidc")]))
    pool = ThreadPoolExecutor(max_workers=len(candidates))
    futures = {pool.submit(sso_start, start_url, region): region for region in candidates}
    try:
        for future in as_completed(futures):
            try:
                return futures[future], future.result()
            except (BotoCoreError, ClientError):
                continue
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return None


def checked_start(start_url: str, region: str, section: str = "") -> tuple:
    try:
        return sso_start(start_url, region)
    except (BotoCoreError, ClientError) as exc:
        if error_code(exc) != "InvalidRequestException":
            fail(f"AWS could not start the sign-in at {console.value(start_url)} in "
                 f"{console.value(region)}: {console.escape(str(exc))}")
        if section:
            fail(f"the AWS access portal URL {console.value(start_url)} and the region "
                 f"{console.value(region)} in {console.value(aws_file('AWS_CONFIG_FILE', 'config'))} "
                 f"do not match; set {console.value('sso_region')} in the "
                 f"{console.value(f'[{section}]')} section to the region of your IAM Identity Center")
        fail(f"the AWS access portal URL {console.value(start_url)} and the region "
             f"{console.value(region)} do not match; run the same command again and check both on "
             f"your AWS access portal page")


def find_sso_region(start_url: str, platform_region: str) -> tuple[str, tuple]:
    region = portal_region(start_url)
    if region:
        try:
            return region, sso_start(start_url, region)
        except (BotoCoreError, ClientError):
            pass
    found = sso_region(start_url, [name for name in (platform_region, "us-east-1") if name])
    if found:
        return found
    if not can_ask():
        fail(f"AWS did not accept the access portal URL {console.value(start_url)} in any region; "
             f"check the URL on your AWS access portal page, for example "
             f"{console.value('https://d-1234567890.awsapps.com/start')}")
    region = console.ask("Which AWS Region holds your IAM Identity Center?", "us-east-1") or "us-east-1"
    return region, checked_start(start_url, region)


def sso_sign_in(session_name: str | None, start_url: str, region: str, section: str) -> str:
    return sso_finish(checked_start(start_url, region, section), session_name, start_url, region)


def sso_finish(started: tuple, session_name: str | None, start_url: str, region: str, *,
               sleep=time.sleep) -> str:
    """Open the browser, wait for the sign-in, and cache the token where botocore reads it."""
    oidc, client, device = started
    console.status("Opening your browser to sign in to AWS...")
    webbrowser.open(device["verificationUriComplete"])
    console.bullet(f"If no browser opens, go to {console.value(device['verificationUriComplete'])}")
    console.bullet(f"Check that the browser shows the code {console.value(device['userCode'])}.")
    interval = device.get("interval") or 5
    waited = 0
    with console.waiting("waiting: AWS sign-in in the browser"):
        while waited < device["expiresIn"]:
            try:
                token = oidc.create_token(
                    grantType="urn:ietf:params:oauth:grant-type:device_code",
                    deviceCode=device["deviceCode"], clientId=client["clientId"],
                    clientSecret=client["clientSecret"])
                break
            except ClientError as exc:
                if error_code(exc) == "SlowDownException":
                    interval += 5
                elif error_code(exc) != "AuthorizationPendingException":
                    fail(f"the AWS sign-in failed: {console.escape(str(exc))}")
            sleep(interval)
            waited += interval
        else:
            fail("the AWS sign-in timed out; run the same command again and approve it in the browser")
    cache = {
        "startUrl": start_url,
        "region": region,
        "accessToken": token["accessToken"],
        "expiresAt": utc_text(datetime.now(UTC) + timedelta(seconds=token["expiresIn"])),
        "clientId": client["clientId"],
        "clientSecret": client["clientSecret"],
        "registrationExpiresAt": utc_text(datetime.fromtimestamp(client["clientSecretExpiresAt"], UTC)),
    }
    if token.get("refreshToken"):
        cache["refreshToken"] = token["refreshToken"]
    folder = Path(os.path.expanduser(os.path.join("~", ".aws", "sso", "cache")))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (hashlib.sha1((session_name or start_url).encode(),
                                  usedforsecurity=False).hexdigest() + ".json")
    private_file(path)
    path.write_text(json.dumps(cache))
    return token["accessToken"]


def sso_target(profile: str) -> tuple[str | None, str, str, str] | None:
    """The (session name, start URL, region, config section) a profile signs in with; None for
    an access key."""
    full = botocore.session.Session().full_config
    settings = full["profiles"].get(profile, {})
    name = settings.get("sso_session")
    sso = full["sso_sessions"].get(name, {}) if name else settings
    if not sso.get("sso_start_url") or not sso.get("sso_region"):
        return None
    if name:
        section = f"sso-session {name}"
    else:
        section = "default" if profile == "default" else f"profile {profile}"
    return name, sso["sso_start_url"], sso["sso_region"], section


def sso_login(app: dict, profile: str) -> bool:
    target = sso_target(profile)
    if target is None:
        return False
    console.warn("Your AWS login has expired or is missing.")
    if not can_ask():
        console.say(f"Sign in first: {console.value('pdt login ' + app['name'])}")
        return False
    try:
        if not console.confirm("Sign in to AWS now (opens a browser)?"):
            return False
    except EOFError:
        return False
    sso_sign_in(*target)
    return True


def relogin(app: dict) -> int:
    session = boto3.Session()
    known = session.available_profiles
    name = app["platform"].get("profile") or os.environ.get("AWS_PROFILE") or ""
    if name not in known:
        name = choose_profile(app, session)
    if name in known:
        target = sso_target(name)
        if target:
            console.status(f"Signing in to AWS profile {console.value(name)}...")
            sso_sign_in(*target)
        else:
            console.warn(f"AWS profile {console.value(name)} uses an access key, so there is no "
                         "sign-in to refresh.")
    try:
        identity = boto3.Session(profile_name=name).client("sts", config=RETRIES).get_caller_identity()
    except Exception as exc:  # noqa: BLE001 - credential providers raise several types
        fail(f"AWS did not accept AWS profile {console.value(name)}: {console.escape(str(exc))}")
    console.done(f"Signed in as {console.value(identity['Arn'])}")
    console.field("Account", identity["Account"])
    return 0


def login_error(exc: Exception) -> bool:
    name = type(exc).__name__
    return ("SSO" in name or "Token" in name
            or error_code(exc) in {"ExpiredToken", "ExpiredTokenException",
                                   "InvalidClientTokenId", "UnrecognizedClientException"})


def ensure_session(app: dict):
    region = app["platform"].get("region") or os.environ.get("AWS_REGION") or None
    profile = app["platform"].get("profile") or None
    if profile and profile not in boto3.Session().available_profiles:
        console.warn(f"AWS profile {console.value(repr(profile))} from your config is not on "
                     "this computer.")
        profile = choose_profile(app, boto3.Session())
    session = boto3.Session(region_name=region, profile_name=profile)
    try:
        credentials = session.get_credentials()
    except MissingDependencyException:
        name = session.profile_name
        fail(f"AWS profile {console.value(name)} signs in with {console.value('aws login')}, "
             f"which needs the awscrt package. awscrt is not available on this computer.\n"
             f"Use a profile that signs in another way: "
             f"{console.value('pdt aws configure sso')} or {console.value('pdt aws configure')}.\n"
             f"Or add this profile to your AWS config file:\n"
             f"  {console.value(f'[profile {name}-export]')}\n"
             f"  {console.value(f'credential_process = aws configure export-credentials --profile {name}')}\n"
             f"Then set {console.value(f'profile: {name}-export')} under "
             f"{console.value('platform:')} in {console.value('pdt.yml')}.")
    if credentials is None:
        session = boto3.Session(region_name=region, profile_name=choose_profile(app, session))
    try:
        with console.waiting("checking: AWS sign-in", once=True):
            session.client("sts", config=RETRIES).get_caller_identity()
    except Exception as exc:  # noqa: BLE001 - credential providers raise several types
        if not login_error(exc) or not sso_login(app, session.profile_name):
            fail(f"AWS credentials are unavailable or invalid: {console.escape(str(exc))}\n"
                 f"Sign in first with {console.value('pdt login ' + app['name'])}, "
                 f"then run the same command again.")
        session = boto3.Session(region_name=region, profile_name=session.profile_name)
    return session


def denied_actions(iam, source_arn: str, requests: list[dict]) -> set[str]:
    denied = set()
    for request in requests:
        result = iam.simulate_principal_policy(PolicySourceArn=source_arn, **request)
        denied |= {item["EvalActionName"] for item in result["EvaluationResults"]
                   if item["EvalDecision"] != "allowed"
                   or any(resource["EvalResourceDecision"] != "allowed"
                          for resource in item.get("ResourceSpecificResults", []))}
    return denied


def forget_preflight_passes() -> None:
    with config.state_locked():
        state = config.read_state()
        if state.pop(PREFLIGHT_PASSES, None) is not None:
            config.write_state(state)


def preflight(sts, iam, expected_account: str, region: str,
              actions: list[str]) -> tuple[str, Callable[[], None]]:
    try:
        with console.waiting("checking: AWS sign-in", once=True):
            identity = sts.get_caller_identity()
    except Exception as exc:  # noqa: BLE001 - credential providers raise several types
        fail(f"AWS credentials are unavailable or invalid: {console.escape(str(exc))}")
    account = identity["Account"]
    identity_arn = identity["Arn"]
    if expected_account != account:
        fail(f"configured AWS account {console.value(expected_account)} does not match "
             f"credentials ({console.value(account)})")
    source_arn = principal_arn(identity_arn, account)
    if source_arn.endswith(":root"):
        return account, lambda: None
    policy = deployer_policy(actions, account, region)
    key = hashlib.sha256(json.dumps([source_arn, account, region, policy],
                                    sort_keys=True).encode()).hexdigest()
    passed = config.read_state().get(PREFLIGHT_PASSES, {}).get(key, 0)
    if time.time() - passed < PREFLIGHT_VALID_SECONDS:
        console.status("AWS permissions verified.")
        return account, lambda: None
    requests = simulations(policy)
    console.status("Verifying AWS permissions...")
    result: Future[set[str]] = Future()

    def check() -> None:
        try:
            result.set_result(denied_actions(iam, source_arn, requests))
        except Exception as exc:
            result.set_exception(exc)

    threading.Thread(target=check, daemon=True).start()

    def wait_for_permissions() -> None:
        if not result.done():
            with console.waiting("verifying: AWS permissions"):
                result.exception()
        try:
            denied = result.result()
        except ClientError as exc:
            if error_code(exc) in {"AccessDenied", "AccessDeniedException"}:
                print_permission_help(identity_arn, str(exc), actions, account, region)
                raise SystemExit(1) from exc
            raise
        if denied:
            print_permission_help(identity_arn, "These required actions are not allowed: "
                                  + ", ".join(sorted(denied)), actions, account, region)
            raise SystemExit(1)
        with config.state_locked():
            state = config.read_state()
            now = time.time()
            state[PREFLIGHT_PASSES] = {
                **{other: at for other, at in state.get(PREFLIGHT_PASSES, {}).items()
                   if now - at < PREFLIGHT_VALID_SECONDS},
                key: now}
            config.write_state(state)

    return account, wait_for_permissions


def trust_policy(service: str) -> str:
    return json.dumps({
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Principal": {"Service": service},
                       "Action": "sts:AssumeRole"}],
    }, sort_keys=True)


def ensure_role(iam, name: str, service: str, policy_name: str,
                statements: list[dict]) -> str:
    """Create or update the role, and write no trust policy or inline policy that the role
    already holds. boto3 returns both policies as mappings.

    The CodeBuild role is shared, so a deploy of another app can create or change it at the
    same time: a create it made first, or a change it is making, is no error."""
    label = f"IAM role {console.value(name)}"
    try:
        role = iam.get_role(RoleName=name)["Role"]
    except Exception as exc:
        if not not_found(exc):
            raise
        try:
            role = iam.create_role(
                RoleName=name,
                AssumeRolePolicyDocument=trust_policy(service),
                Description="Managed by PDT",
                Tags=iam_tags(),
            )["Role"]
            created = True
        except Exception as create_exc:
            if not already_exists(create_exc):
                raise
            role = iam.get_role(RoleName=name)["Role"]
            created = False
    else:
        created = False
    if not created:
        if not has_managed_tag(role.get("Tags", []), "Key", "Value"):
            fail(f"IAM role {console.value(name)} exists but is not managed by PDT")
        if role.get("AssumeRolePolicyDocument") != json.loads(trust_policy(service)):
            with_conflict_retry(lambda: iam.update_assume_role_policy(
                RoleName=name, PolicyDocument=trust_policy(service)), label)
    document = {"Version": "2012-10-17", "Statement": statements}
    current = None
    for existing in iam.list_role_policies(RoleName=name).get("PolicyNames", []):
        if existing != policy_name or not statements:
            with_conflict_retry(lambda existing=existing: iam.delete_role_policy(
                RoleName=name, PolicyName=existing), label)
        else:
            current = iam.get_role_policy(RoleName=name, PolicyName=existing)["PolicyDocument"]
    if not statements or current == document:
        return role["Arn"]
    with_conflict_retry(lambda: iam.put_role_policy(
        RoleName=name, PolicyName=policy_name,
        PolicyDocument=json.dumps(document, sort_keys=True)), label)
    return role["Arn"]


def store_url(bucket: str, app_name: str) -> str:
    return f"s3://{bucket}/{app_name}/"


def secret_statements(secret_arn: str) -> list[dict]:
    """The task may read and update its own env secret, and nothing else."""
    return [{"Effect": "Allow",
             "Action": ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue"],
             "Resource": secret_arn}]


def store_statements(bucket: str, app_name: str) -> list[dict]:
    return [
        {"Effect": "Allow",
         "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
         "Resource": f"arn:aws:s3:::{bucket}/{app_name}/*"},
        {"Effect": "Allow", "Action": ["s3:ListBucket"],
         "Resource": f"arn:aws:s3:::{bucket}",
         "Condition": {"StringLike": {"s3:prefix": [f"{app_name}/*"]}}},
    ]


def store_read_statements(bucket: str, app_names: list[str]) -> list[dict]:
    return [
        {"Effect": "Allow", "Action": ["s3:GetObject"],
         "Resource": [f"arn:aws:s3:::{bucket}/{name}/*" for name in app_names]},
        {"Effect": "Allow", "Action": ["s3:ListBucket"],
         "Resource": f"arn:aws:s3:::{bucket}",
         "Condition": {"StringLike": {"s3:prefix": [f"{name}/*" for name in app_names]}}},
    ]


def store_exists(s3, name: str) -> bool:
    try:
        s3.head_bucket(Bucket=name)
        return True
    except ClientError as exc:
        if error_code(exc) == "404":
            return False
        raise


def bucket_tags(s3, name: str) -> list[dict]:
    try:
        return s3.get_bucket_tagging(Bucket=name).get("TagSet", [])
    except ClientError as exc:
        if error_code(exc) == "NoSuchTagSet":
            return []
        raise


def ensure_store(s3, name: str, region: str, tags: dict[str, str] = STORE_TAGS) -> None:
    """Create the shared bucket, or check that pdt manages it. A deploy of another app that
    created it a moment ago tags it right after, so the check waits a few seconds for the tag."""
    location = {} if region == "us-east-1" else {
        "CreateBucketConfiguration": {"LocationConstraint": region}}
    if store_exists(s3, name) or not create_if_absent(s3.create_bucket, Bucket=name, **location):
        for delay in (*NEW_BUCKET_DELAYS, None):
            if has_managed_tag(bucket_tags(s3, name), "Key", "Value"):
                return
            if delay is None:
                fail(f"S3 bucket {console.value(name)} exists but is not managed by PDT")
            time.sleep(delay)
    s3.put_public_access_block(Bucket=name, PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True,
        "BlockPublicPolicy": True, "RestrictPublicBuckets": True,
    })
    s3.put_bucket_tagging(Bucket=name, Tagging={
        "TagSet": [{"Key": key, "Value": value} for key, value in tags.items()]})


def store_cost(usage: tuple[int, int], region: str) -> tuple[str, float]:
    count, size = usage
    price = list_price("AmazonS3", region, "TimedStorage-ByteHrs", volumeType="Standard")
    return store_cost_label(count, size), size / 1024 ** 3 * price


# Audit logs (deploy_common.AUDIT_NAME). The CloudTrail trail pdt-audit logs every region, so
# one trail serves each pdt app in the account wherever it runs, as the one data store does. It
# records each management event, the read of a Secrets Manager secret among them, and each read
# and write of an object in the data store, and writes them to the bucket pdt-audit-<suffix>,
# which deletes each after AUDIT_RETENTION_DAYS. Destroy keeps both.
AUDIT_EXPIRY_RULE = "pdt-audit-expiry"
CLOUDTRAIL = "cloudtrail.amazonaws.com"


def audit_bucket(account: str) -> str:
    return f"{AUDIT_NAME}-{store_suffix(account)}"


def audit_selectors(store: str) -> list[dict]:
    """The events the trail records: every management event, and the object reads and writes
    of the data store `store` only."""
    return [
        {"Name": "Management events",
         "FieldSelectors": [{"Field": "eventCategory", "Equals": ["Management"]}]},
        {"Name": f"Object reads and writes in {store}",
         "FieldSelectors": [
             {"Field": "eventCategory", "Equals": ["Data"]},
             {"Field": "resources.type", "Equals": ["AWS::S3::Object"]},
             {"Field": "resources.ARN", "StartsWith": [f"arn:aws:s3:::{store}/"]}]},
    ]


def selector_key(selectors: list[dict]) -> set:
    """`selectors` without their names and with every list sorted, so two that select the same
    events compare equal however AWS orders them."""
    return {frozenset((field["Field"], key, tuple(sorted(values)))
                      for field in selector.get("FieldSelectors") or []
                      for key, values in field.items() if key != "Field" and values)
            for selector in selectors}


def audit_bucket_policy(bucket: str, account: str) -> dict:
    """What CloudTrail needs to write to `bucket`, granted only to the account's trail pdt-audit."""
    trail = {"aws:SourceArn": AUDIT_TRAIL_ARN.format(account=account)}
    return {"Version": "2012-10-17", "Statement": [
        {"Sid": "CloudTrailAclCheck", "Effect": "Allow", "Principal": {"Service": CLOUDTRAIL},
         "Action": "s3:GetBucketAcl", "Resource": f"arn:aws:s3:::{bucket}",
         "Condition": {"ArnLike": trail}},
        {"Sid": "CloudTrailWrite", "Effect": "Allow", "Principal": {"Service": CLOUDTRAIL},
         "Action": "s3:PutObject", "Resource": f"arn:aws:s3:::{bucket}/AWSLogs/{account}/*",
         "Condition": {"StringEquals": {"s3:x-amz-acl": "bucket-owner-full-control"},
                       "ArnLike": trail}},
    ]}


AUDIT_LIFECYCLE = {"Rules": [{"ID": AUDIT_EXPIRY_RULE, "Status": "Enabled",
                              "Filter": {"Prefix": ""},
                              "Expiration": {"Days": AUDIT_RETENTION_DAYS}}]}


def bucket_policy(s3, name: str) -> dict | None:
    try:
        return json.loads(s3.get_bucket_policy(Bucket=name)["Policy"])
    except ClientError as exc:
        if error_code(exc) == "NoSuchBucketPolicy":
            return None
        raise


def expiry_days(s3, name: str) -> int | None:
    """The days after which the bucket's pdt-audit-expiry rule deletes an object, or None."""
    try:
        rules = s3.get_bucket_lifecycle_configuration(Bucket=name).get("Rules", [])
    except ClientError as exc:
        if error_code(exc) == "NoSuchLifecycleConfiguration":
            return None
        raise
    rule = next((rule for rule in rules
                 if rule.get("ID") == AUDIT_EXPIRY_RULE and rule.get("Status") == "Enabled"), {})
    return (rule.get("Expiration") or {}).get("Days")


class Audit:
    """What the account holds of pdt's audit logs, read by `audit_state`, and the changes that
    make it hold all of them."""

    def __init__(self, session, account: str, region: str, store: str):
        self.session = session
        self.account = account
        self.region = region
        self.store = store
        self.bucket = audit_bucket(account)
        self.trail: dict | None = None
        self.trail_tags: list[dict] = []
        self.logging = False
        self.selectors: list[dict] = []
        self.bucket_present = False
        self.bucket_tags: list[dict] = []
        self.policy: dict | None = None
        self.expiry: int | None = None

    def client(self, region: str):
        with CLIENT_LOCK:
            return self.session.client("cloudtrail", region_name=region, config=RETRIES)

    @property
    def home(self) -> str:
        """The region the trail was created in, which takes each change to it."""
        return (self.trail or {}).get("HomeRegion") or self.region

    @property
    def set_policy(self) -> bool:
        return self.policy != audit_bucket_policy(self.bucket, self.account)

    @property
    def set_expiry(self) -> bool:
        return self.expiry != AUDIT_RETENTION_DAYS

    @property
    def update_trail(self) -> bool:
        return self.trail is not None and (self.trail.get("S3BucketName") != self.bucket
                                           or not self.trail.get("IsMultiRegionTrail"))

    @property
    def set_selectors(self) -> bool:
        return selector_key(self.selectors) != selector_key(audit_selectors(self.store))

    def check_owned(self) -> None:
        """Stops the deploy when the trail or the bucket by pdt's name is not pdt's."""
        if self.trail is not None and not has_managed_tag(self.trail_tags, "Key", "Value"):
            fail(f"CloudTrail trail {console.value(AUDIT_NAME)} exists but is not managed by "
                 f"PDT; rename it, or set {console.value('audit-logs: false')} in pdt.yml")
        if self.bucket_present and not has_managed_tag(self.bucket_tags, "Key", "Value"):
            fail(f"S3 bucket {console.value(self.bucket)} exists but is not managed by PDT; "
                 f"rename it, or set {console.value('audit-logs: false')} in pdt.yml")

    def actions(self) -> list[console.Markup]:
        lines = []
        if not self.bucket_present:
            lines.append(console.Markup(
                f"create private S3 bucket {console.value(self.bucket)} for the audit logs "
                f"(each is deleted after {console.value(f'{AUDIT_RETENTION_DAYS} days')})"))
        elif self.set_expiry:
            lines.append(console.Markup(
                f"delete each audit log in S3 bucket {console.value(self.bucket)} after "
                f"{console.value(f'{AUDIT_RETENTION_DAYS} days')}"))
        if self.set_policy:
            lines.append(console.Markup(
                f"let CloudTrail trail {console.value(AUDIT_NAME)} write to S3 bucket "
                f"{console.value(self.bucket)}"))
        if self.trail is None or self.update_trail or self.set_selectors:
            lines.append(console.Markup(
                ("create" if self.trail is None else "update")
                + f" CloudTrail trail {console.value(AUDIT_NAME)} (all regions) to S3 bucket "
                f"{console.value(self.bucket)}: each change in account "
                f"{console.value(self.account)}, each read of a secret, and each read and write "
                f"in bucket {console.value(self.store)}"))
        if self.trail is not None and not self.logging:
            lines.append(console.Markup(
                f"start logging of CloudTrail trail {console.value(AUDIT_NAME)}"))
        return lines

    def apply(self) -> None:
        if not self.actions():
            return
        s3 = self.session.client("s3", config=RETRIES)
        if not self.bucket_present:
            console.step(f"creating S3 bucket {console.value(self.bucket)}")
            ensure_store(s3, self.bucket, self.region)
            s3.put_bucket_encryption(Bucket=self.bucket, ServerSideEncryptionConfiguration={
                "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})
        if self.set_expiry:
            s3.put_bucket_lifecycle_configuration(Bucket=self.bucket,
                                                  LifecycleConfiguration=AUDIT_LIFECYCLE)
        if self.set_policy:
            s3.put_bucket_policy(Bucket=self.bucket, Policy=json.dumps(
                audit_bucket_policy(self.bucket, self.account)))
        trail_done = not (self.trail is None or self.update_trail or self.set_selectors
                          or not self.logging)
        if trail_done:
            return
        cloudtrail = self.client(self.home)
        settings = {"S3BucketName": self.bucket, "IsMultiRegionTrail": True,
                    "IncludeGlobalServiceEvents": True, "EnableLogFileValidation": True}
        if self.trail is None:
            console.step(f"creating CloudTrail trail {console.value(AUDIT_NAME)}")
            try:
                # The retain tag says the trail outlives the apps, as the data store does.
                trail = cloudtrail.create_trail(Name=AUDIT_NAME, TagsList=iam_tags(STORE_TAGS),
                                                **settings)
            except ClientError as exc:
                if error_code(exc) != "MaximumNumberOfTrailsExceededException":
                    raise
                fail(f"AWS allows no more trails in {console.value(self.region)}, so pdt cannot "
                     f"create {console.value(AUDIT_NAME)}; delete a trail you no longer use, or "
                     f"set {console.value('audit-logs: false')} in pdt.yml")
            arn = trail["TrailARN"]
        else:
            arn = self.trail["TrailARN"]
            if self.update_trail:
                console.step(f"updating CloudTrail trail {console.value(AUDIT_NAME)}")
                cloudtrail.update_trail(Name=arn, **settings)
        if self.trail is None or self.set_selectors:
            cloudtrail.put_event_selectors(TrailName=arn,
                                           AdvancedEventSelectors=audit_selectors(self.store))
        if not self.logging:
            cloudtrail.start_logging(Name=arn)


def audit_state(session, account: str, region: str, store: str) -> Audit:
    """What the account holds of pdt's audit logs. Reads only; check_owned judges them."""
    audit = Audit(session, account, region, store)
    found = audit.client(region).describe_trails(trailNameList=[AUDIT_NAME],
                                                 includeShadowTrails=True).get("trailList", [])
    audit.trail = next((trail for trail in found if trail.get("Name") == AUDIT_NAME), None)
    if audit.trail is not None:
        cloudtrail = audit.client(audit.home)
        arn = audit.trail["TrailARN"]
        tagged = cloudtrail.list_tags(ResourceIdList=[arn]).get("ResourceTagList") or [{}]
        audit.trail_tags = tagged[0].get("TagsList") or []
        audit.logging = bool(cloudtrail.get_trail_status(Name=arn).get("IsLogging"))
        audit.selectors = (cloudtrail.get_event_selectors(TrailName=arn)
                           .get("AdvancedEventSelectors") or [])
    with CLIENT_LOCK:
        s3 = session.client("s3", config=RETRIES)
    audit.bucket_present = store_exists(s3, audit.bucket)
    if audit.bucket_present:
        audit.bucket_tags = bucket_tags(s3, audit.bucket)
        audit.policy = bucket_policy(s3, audit.bucket)
        audit.expiry = expiry_days(s3, audit.bucket)
    return audit


def count_objects(s3, bucket: str, prefix: str = "") -> int:
    count, token = 0, {}
    while True:
        page = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, **token)
        count += len(page.get("Contents") or [])
        if not page.get("IsTruncated"):
            return count
        token = {"ContinuationToken": page["NextContinuationToken"]}


def other_folders(s3, bucket: str, app_name: str) -> list[str]:
    """The top folders of `bucket` other than the app's, the stored data of other apps; the
    first page that holds one ends the read."""
    token = {}
    while True:
        page = s3.list_objects_v2(Bucket=bucket, Delimiter="/", **token)
        found = [item["Prefix"] for item in page.get("CommonPrefixes") or []
                 if item.get("Prefix") != f"{app_name}/"]
        if found or not page.get("IsTruncated"):
            return found
        token = {"ContinuationToken": page["NextContinuationToken"]}


def empty_bucket(s3, bucket: str, prefix: str = "") -> None:
    """Deletes each object under `prefix`. pdt's buckets keep no object versions."""
    while True:
        objects = s3.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents") or []
        if not objects:
            return
        s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": item["Key"]}
                                                             for item in objects]})


# A trail can still write a file a moment after it is deleted, so emptying its bucket again.
BUCKET_DELETE_WAITS = (5, 10)


def delete_bucket(s3, bucket: str) -> None:
    for seconds in (*BUCKET_DELETE_WAITS, None):
        empty_bucket(s3, bucket)
        try:
            s3.delete_bucket(Bucket=bucket)
            return
        except ClientError as exc:
            if error_code(exc) != "BucketNotEmpty" or seconds is None:
                raise
        time.sleep(seconds)


class Retained:
    """What destroy keeps by design in the account: the app's stored data and, after the last
    app, the data store and the audit logs. `pdt destroy --everything` deletes them instead.
    Read by `retained_state`. The data store and the trail serve every region, so the last app
    is the last one in the region whose data store holds no other app's folder."""

    def __init__(self, session, s3, account: str, name: str, store_present: bool, objects: int,
                 last_app: bool, trail: dict | None = None, audit_present: bool = False):
        self.session = session
        self.s3 = s3
        self.account = account
        self.name = name
        self.store = store_name(account)
        self.store_present = store_present
        self.objects = objects
        self.last_app = last_app
        self.trail = trail
        self.audit_bucket = audit_bucket(account)
        self.audit_present = audit_present

    @property
    def audit_held(self) -> bool:
        return self.trail is not None or self.audit_present

    def audit_label(self) -> str:
        parts = []
        if self.trail is not None:
            parts.append(f"CloudTrail trail {console.value(AUDIT_NAME)}")
        if self.audit_present:
            parts.append(f"S3 bucket {console.value(self.audit_bucket)}")
        return " and ".join(parts)

    def kept(self, everything: bool) -> list[console.Markup]:
        if everything:
            return []
        label = console.Markup(f"S3 bucket {console.value(self.store)}")
        lines = []
        if self.objects:
            lines.append(store_kept_line(label, self.objects, self.name))
        if self.last_app and self.store_present:
            lines.append(data_store_kept_line(label))
        if self.last_app and self.audit_held:
            lines.append(audit_kept_line(self.audit_label()))
        return lines

    def hint(self, everything: bool) -> tuple[str, str] | None:
        return None if everything or not self.kept(False) else everything_hint(self.name,
                                                                                self.last_app)

    def plan(self, everything: bool) -> list[tuple[console.Markup, Callable[[], None]]]:
        """The plan lines and actions of `--everything`; none without it."""
        if not everything:
            return []
        label = console.Markup(f"S3 bucket {console.value(self.store)}")
        plan = []
        if self.last_app and self.store_present:
            plan.append((console.Markup(
                f"delete S3 bucket {console.value(self.store)}, the data store, and everything "
                "in it"
                + (f" ({console.value(self.objects)} objects of the app's stored data among "
                   "them)" if self.objects else "")),
                lambda: delete_bucket(self.s3, self.store)))
        elif self.objects:
            plan.append((store_delete_line(label, self.objects, self.name),
                         lambda: empty_bucket(self.s3, self.store, f"{self.name}/")))
        if not self.last_app:
            return plan
        if self.trail is not None:
            plan.append((console.Markup(f"delete CloudTrail trail {console.value(AUDIT_NAME)}, "
                                        "which stops the audit logs"), self.delete_trail))
        if self.audit_present:
            plan.append((console.Markup(f"delete S3 bucket {console.value(self.audit_bucket)} "
                                        "and the audit logs in it"),
                         lambda: delete_bucket(self.s3, self.audit_bucket)))
        return plan

    def delete_trail(self) -> None:
        home = self.trail.get("HomeRegion") or self.session.region_name
        with CLIENT_LOCK:
            cloudtrail = self.session.client("cloudtrail", region_name=home, config=RETRIES)
        cloudtrail.delete_trail(Name=self.trail["TrailARN"])


def retained_state(session, s3, account: str, name: str, last_in_region: bool,
                   audit: bool) -> Retained:
    """What destroy keeps by design (Retained). Reads only. Only pdt's data store and audit logs
    count; `audit` reads the trail, which needs the audit-log permissions."""
    store = store_name(account)
    store_present = store_exists(s3, store) and has_managed_tag(bucket_tags(s3, store),
                                                                "Key", "Value")
    objects = count_objects(s3, store, f"{name}/") if store_present else 0
    last_app = last_in_region and not (store_present and other_folders(s3, store, name))
    if not (last_app and audit):
        return Retained(session, s3, account, name, store_present, objects, last_app)
    with CLIENT_LOCK:
        cloudtrail = session.client("cloudtrail", config=RETRIES)
    found = cloudtrail.describe_trails(trailNameList=[AUDIT_NAME],
                                       includeShadowTrails=True).get("trailList", [])
    trail = next((item for item in found if item.get("Name") == AUDIT_NAME), None)
    if trail is not None:
        with CLIENT_LOCK:
            home = session.client("cloudtrail", region_name=trail.get("HomeRegion")
                                  or session.region_name, config=RETRIES)
        tagged = home.list_tags(ResourceIdList=[trail["TrailARN"]]).get("ResourceTagList") or [{}]
        if not has_managed_tag(tagged[0].get("TagsList") or [], "Key", "Value"):
            trail = None
    bucket = audit_bucket(account)
    audit_present = store_exists(s3, bucket) and has_managed_tag(bucket_tags(s3, bucket),
                                                                 "Key", "Value")
    return Retained(session, s3, account, name, store_present, objects, True, trail,
                    audit_present)


def deployer_store(app: dict, session, account: str) -> Store:
    return Store(store_url(store_name(account), app["name"]), session)


def storage(app: dict, session, account: str, rest: list[str], assume_yes: bool) -> int:
    return storage_cli.run(deployer_store(app, session, account), app, rest, assume_yes,
                           console_url(session,
                                       f"https://s3.console.aws.amazon.com/s3/buckets/"
                                       f"{store_name(account)}?region={session.region_name}"
                                       f"&prefix={app['name']}/"),
                           console_note(app, session))


def sso_role(profile: str) -> tuple[str, str, str] | None:
    target = sso_target(profile)
    settings = botocore.session.Session().full_config["profiles"].get(profile, {})
    if target is None or not settings.get("sso_account_id") or not settings.get("sso_role_name"):
        return None
    return target[1], settings["sso_account_id"], settings["sso_role_name"]


def console_url(session, url: str) -> str:
    """`url`, behind an IAM Identity Center shortcut link when the profile is an SSO profile,
    so the browser signs in to the profile's account and role before it opens the page."""
    role = sso_role(session.profile_name)
    if role is None:
        return url
    start, account, name = role
    query = urlencode({"account_id": account, "role_name": name, "destination": url},
                      quote_via=quote)
    return f"{start.rstrip('/')}/#/console?{query}"


def console_note(app: dict, session) -> str:
    account = str(app["platform"].get("account") or "").strip()
    if not account or sso_role(session.profile_name) is not None:
        return ""
    return f"Sign in to AWS account {console.value(account)} to see this page."


def log_group_url(region: str, log_group: str, stream: str = "") -> str:
    # The CloudWatch console double-encodes names in its URLs: "/" -> "%2F" -> "$252F".
    url = (f"https://{region}.console.aws.amazon.com/cloudwatch/home?region={region}"
           f"#logsV2:log-groups/log-group/{log_group.replace('/', '$252F')}")
    return f"{url}/log-events/{stream.replace('/', '$252F')}" if stream else url


def find_log_group(logs, name: str) -> dict | None:
    # describe_log_groups matches a prefix, so the exact name is filtered here.
    groups = logs.describe_log_groups(logGroupNamePrefix=name).get("logGroups", [])
    return next((group for group in groups if group["logGroupName"] == name), None)


def ensure_log_group(logs, name: str) -> None:
    group = find_log_group(logs, name)
    if group is not None:
        arn = group.get("logGroupArn") or group["arn"].removesuffix(":*")
        tags = logs.list_tags_for_resource(resourceArn=arn).get("tags", {})
        if tags.get("managed-by") != "pdt":
            fail(f"CloudWatch log group {console.value(name)} exists but is not managed by PDT")
        if group.get("retentionInDays") == LOG_RETENTION_DAYS:
            return
    else:
        create_if_absent(logs.create_log_group, logGroupName=name, tags=MANAGED_TAGS)
    logs.put_retention_policy(logGroupName=name, retentionInDays=LOG_RETENTION_DAYS)


def ensure_secret(secrets, name: str, payload: str) -> str:
    try:
        current = secrets.describe_secret(SecretId=name)
        arn = current["ARN"]
        if not has_managed_tag(current.get("Tags", []), "Key", "Value"):
            fail(f"Secrets Manager secret {console.value(name)} exists but is not managed by PDT")
        if current.get("DeletedDate"):
            secrets.restore_secret(SecretId=name)
        try:
            value = secrets.get_secret_value(SecretId=name).get("SecretString", "")
        except Exception:  # noqa: BLE001 - a missing or inaccessible value is replaced
            value = None
        if value != payload:
            secrets.put_secret_value(SecretId=name, SecretString=payload)
        return arn
    except Exception as exc:
        if not not_found(exc):
            raise
    return secrets.create_secret(
        Name=name,
        SecretString=payload,
        Tags=iam_tags(),
        Description="PDT_ENV_JSON for a pdt job",
    )["ARN"]


@functools.cache
def price_list(offer: str, region: str) -> dict:
    return fetch_json(PRICE_LIST_URL.format(offer=offer, region=region), timeout=60)


def list_price(offer: str, region: str, usagetype_suffix: str, **attributes: str) -> float:
    def read() -> float:
        data = price_list(offer, region)
        for sku, product in data["products"].items():
            if not product["attributes"].get("usagetype", "").endswith(usagetype_suffix):
                continue
            if any(product["attributes"].get(key) != value for key, value in attributes.items()):
                continue
            for term in data["terms"]["OnDemand"].get(sku, {}).values():
                for dimension in term["priceDimensions"].values():
                    if dimension.get("beginRange", "0") == "0":
                        return float(dimension["pricePerUnit"]["USD"])
        raise LookupError(f"no {usagetype_suffix!r} price for {offer} in region {region}")

    query = " ".join([offer, usagetype_suffix, *(f"{k}={v}" for k, v in sorted(attributes.items()))])
    return cached_price("aws", region, "USD", query, read,
                        "reading: prices from the AWS price list")


def recent_stream_seconds(logs, log_group: str) -> float | None:
    # One log stream per run (Batch job); its first and last event bound the run.
    try:
        streams = logs.describe_log_streams(
            logGroupName=log_group, orderBy="LastEventTime", descending=True,
            limit=RECENT_RUNS).get("logStreams", [])
    except ClientError as exc:
        if not_found(exc):
            return None
        raise
    durations = [(s["lastEventTimestamp"] - s["firstEventTimestamp"]) / 1000
                 for s in streams if "firstEventTimestamp" in s and "lastEventTimestamp" in s]
    if not durations:
        return None
    return sum(durations) / len(durations)


def cost_estimate(region: str, items: list[tuple[str, float]],
                  excludes: str, local_currency: str) -> CostEstimate:
    # The AWS price list holds USD only and AWS publishes no exchange rate.
    items, currency, converted = convert_from_usd(items, local_currency)
    return CostEstimate(items, f"{region} list prices{converted}, before free tiers", excludes,
                        currency)


def run_basis(seconds: float | None) -> tuple[float, str]:
    if seconds is None:
        return ASSUMED_RUN_MINUTES * 60, f"{ASSUMED_RUN_MINUTES:g} min assumed"
    return seconds, f"{seconds / 60:.1f} min avg of recent runs"


def aws_schedule_expression(cron: str) -> str:
    minute, hour, dom, month, dow = cron.split()
    if dom != "*" and dow != "*":
        raise config.ConfigError(
            "AWS schedules cannot restrict both day-of-month and day-of-week")
    if dow != "*":
        names = ["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
        parts: list[str] = []
        for part in dow.split(","):
            span, slash, step = part.partition("/")
            if "-" in span:
                start, end = span.split("-", 1)
                if start.isdigit() and end.isdigit():
                    if not (0 <= int(start) <= 7 and 0 <= int(end) <= 7):
                        raise config.ConfigError(
                            f"AWS day-of-week values must be between 0 and 7: {dow}")
                    span = f"{names[int(start)]}-{names[int(end)]}"
            elif span.isdigit():
                if not 0 <= int(span) <= 7:
                    raise config.ConfigError(
                        f"AWS day-of-week values must be between 0 and 7: {dow}")
                span = names[int(span)]
            parts.append(span + (slash + step if slash else ""))
        dow = ",".join(parts)
    if dom == "*":
        dom = "?"
    else:
        dow = "?"
    return f"cron({minute} {hour} {dom} {month} {dow} *)"


def ensure_schedule_group(scheduler) -> None:
    try:
        scheduler.get_schedule_group(Name=SCHEDULE_GROUP)
    except Exception as exc:
        if not not_found(exc):
            raise
        create_if_absent(scheduler.create_schedule_group, Name=SCHEDULE_GROUP, Tags=iam_tags())


def holds(current, wanted) -> bool:
    """Whether `current`, as AWS describes a resource, holds each value of `wanted`. AWS adds
    defaults that pdt does not set, so a key that `wanted` does not name does not count."""
    if isinstance(wanted, dict):
        return isinstance(current, dict) and all(holds(current.get(key), value)
                                                 for key, value in wanted.items())
    return current == wanted


def ensure_schedule(scheduler, name: str, expression: str, timezone: str,
                    role_arn: str, target: dict, paused: bool = False) -> None:
    # Scheduler tags live on groups, not schedules: membership in the
    # tagged pdt group is the ownership marker.
    ensure_schedule_group(scheduler)
    request = {
        "Name": name,
        "GroupName": SCHEDULE_GROUP,
        "ScheduleExpression": expression,
        "ScheduleExpressionTimezone": timezone,
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "State": "DISABLED" if paused else "ENABLED",
        "Target": {
            **target,
            "RoleArn": role_arn,
            "RetryPolicy": {"MaximumRetryAttempts": 1},
        },
    }
    try:
        current = scheduler.get_schedule(Name=name, GroupName=SCHEDULE_GROUP)
        if not holds(current, request):
            with_role_propagation_retry(lambda: scheduler.update_schedule(**request))
    except Exception as exc:
        if not not_found(exc):
            raise
        with_role_propagation_retry(lambda: scheduler.create_schedule(
            **request, Description="Managed by PDT", ActionAfterCompletion="NONE"))


def resource_exists(client, operation: str, **kwargs) -> bool:
    try:
        getattr(client, operation)(**kwargs)
        return True
    except Exception as exc:
        if not not_found(exc):
            raise
        return False


def clients_for(session, *extra: str) -> dict:
    return {name: session.client(name, config=RETRIES) for name in
            ("sts", "logs", "secretsmanager", "iam", "scheduler", "s3", *extra)}


def delete_secret(secrets, name: str) -> None:
    try:
        current = secrets.describe_secret(SecretId=name)
    except Exception as exc:
        if not not_found(exc):
            raise
        return
    if has_managed_tag(current.get("Tags", []), "Key", "Value"):
        secrets.delete_secret(SecretId=name, ForceDeleteWithoutRecovery=True)


def delete_log_group(logs, name: str) -> None:
    group = find_log_group(logs, name)
    if group is None:
        return
    arn = group.get("logGroupArn") or group["arn"].removesuffix(":*")
    tags = logs.list_tags_for_resource(resourceArn=arn).get("tags", {})
    if tags.get("managed-by") == "pdt":
        delete_if_present(logs.delete_log_group, logGroupName=name)


def other_schedules(scheduler, name: str) -> list[str] | None:
    """Names of other schedules in the pdt group; None when the group is absent."""
    try:
        schedules = scheduler.list_schedules(GroupName=SCHEDULE_GROUP).get("Schedules", [])
    except Exception as exc:
        if not not_found(exc):
            raise
        return None
    return [item["Name"] for item in schedules if item["Name"] != name]


def delete_schedule_group(scheduler) -> bool:
    return delete_if_present(scheduler.delete_schedule_group, Name=SCHEDULE_GROUP)


def delete_role(iam, name: str) -> None:
    try:
        role = iam.get_role(RoleName=name)["Role"]
        if not has_managed_tag(role.get("Tags", []), "Key", "Value"):
            return
        for policy in iam.list_role_policies(RoleName=name).get("PolicyNames", []):
            iam.delete_role_policy(RoleName=name, PolicyName=policy)
        iam.delete_role(RoleName=name)
    except Exception as exc:
        if not not_found(exc):
            raise


def load_app(app_name: str) -> dict:
    try:
        app = config.merged_app(app_name)
    except config.ConfigError as exc:
        fail(console.escape(str(exc)))
    config.load_env(app["dir"])
    return app


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "aws":
        return subprocess.run([*aws_cli(), *sys.argv[2:]]).returncode
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=(
        "deploy", "destroy", "login", "storage", "secrets", "runs", "logs",
        "pause", "unpause", "start", "deployed"))
    parser.add_argument("app")
    parser.add_argument("rest", nargs="*")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--plan", action="store_true")
    args = parser.parse_intermixed_args()
    app = load_app(args.app)
    if args.command == "login":
        return relogin(app)
    if args.command == "storage":
        session = ensure_session(app)
        account, _region = aws_settings(app, session)
        return storage(app, session, account, args.rest, args.yes)
    from pdt import deploy_aws_batch as batch
    try:
        if args.command == "secrets":
            return batch.secrets(app, args.rest[0], args.yes, *args.rest[1:])
        if args.command == "deploy":
            return batch.deploy(app, args.yes, args.plan)
        if args.command == "runs":
            return batch.runs(app, ensure_session(app), args.rest)
        if args.command == "logs":
            return batch.logs(app, ensure_session(app), args.rest)
        if args.command in ("pause", "unpause"):
            return batch.pause(app, ensure_session(app), args.command == "pause")
        if args.command == "start":
            return batch.start(app, ensure_session(app), "--follow" in args.rest)
        if args.command == "deployed":
            return batch.deployed(app, ensure_session(app))
        return batch.destroy(app, args.yes)
    except ClientError as exc:
        if error_code(exc) in {"AccessDenied", "AccessDeniedException",
                               "UnauthorizedOperation"}:
            forget_preflight_passes()
            session = boto3.Session(profile_name=app["platform"].get("profile") or None)
            account, region = aws_settings(app, session)
            identity = "the current AWS login"
            try:
                identity = session.client("sts", config=RETRIES).get_caller_identity()["Arn"]
            except Exception:  # noqa: BLE001,S110 - retain the original permission error
                pass
            print_permission_help(identity, str(exc), batch.deployer_actions(app), account,
                                  region)
            return 1
        fail(f"AWS returned {console.escape(error_code(exc) or 'an error')}: "
             f"{console.escape(str(exc))}")


if __name__ == "__main__":
    console.json_output()
    run_main(main)
