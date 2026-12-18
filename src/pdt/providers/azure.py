"""Azure: jobs run as Container Apps Jobs and web apps as Container Apps.

Imports only the standard library; see pdt.providers.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from pdt.providers.cloud import Cloud, Web

# Container Apps and Container Apps Jobs give 2 GiB to each vCPU, in steps of 0.25 vCPU, and at
# most 2 vCPU in an environment with no workload profiles
# (https://learn.microsoft.com/en-us/azure/container-apps/containers).
SIZES = {Decimal(quarter) / 4: (quarter * 512,) for quarter in range(1, 9)}
# HTTP ingress stops a request after 240 seconds
# (https://learn.microsoft.com/en-us/azure/container-apps/ingress-overview), and an app has at
# most 300 replicas (https://learn.microsoft.com/en-us/azure/container-apps/scale-app). A web
# app that sets no size gets 1 vCPU, the size pdt has always used.
WEB = Web(cpu=Decimal(1), timeout=range(240, 241), default_timeout=240, max_instances=300)


def environment_problem(environment: str) -> str:
    """Why `environment` is no `<resource-group>/<name>` of a Container Apps environment, or ""
    when it is one or is empty."""
    environment = environment.strip()
    if environment == "":
        return ""
    group, _, name = environment.partition("/")
    if group and name and "/" not in name and " " not in environment:
        return ""
    return ("That is not a Container Apps environment. Write it as "
            "<resource-group>/<name>, for example my-group/my-environment.")


def platform_problems(platform: Mapping[str, object]) -> list[str]:
    problem = environment_problem(str(platform.get("environment") or ""))
    return [f"platform.environment: {problem}"] if problem else []


# A job that sets no size gets 0.5 vCPU, the size pdt has always used.
CLOUD = Cloud(sizes=SIZES, job_cpu=Decimal("0.5"), web=WEB, platform_problems=platform_problems)
