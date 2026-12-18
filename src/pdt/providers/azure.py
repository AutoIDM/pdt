"""Azure facts: the sizes and limits of Container Apps jobs and apps, and the environment check.

Imports only the standard library; see pdt.providers.
"""

from __future__ import annotations

from collections.abc import Sequence

# Container Apps gives 2 GiB to each vCPU, and at most 2 vCPU in an environment with no
# workload profiles (https://learn.microsoft.com/en-us/azure/container-apps/containers).
MIB_A_CPU = 2048
# The memory, in MiB, that each vCPU count, in millicores, has in a job: steps of 0.25 vCPU.
JOB_MEMORY: dict[int, Sequence[int]] = {
    quarter * 250: (quarter * MIB_A_CPU // 4,) for quarter in range(1, 9)}
# The vCPU, in millicores, of a job that sets no job.resources: the size pdt has always used.
JOB_DEFAULT_CPU = 500
# The vCPU counts a web app may have.
WEB_CPUS = (1, 2)
# HTTP ingress stops a request after 240 seconds
# (https://learn.microsoft.com/en-us/azure/container-apps/ingress-overview).
WEB_TIMEOUT = 240
# An app has at most 300 replicas, and Azure removes the last one 300 seconds after the last
# request, and bills it until then (https://learn.microsoft.com/en-us/azure/container-apps/scale-app).
WEB_INSTANCES_MAX = 300
WEB_COOL_DOWN = 300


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
