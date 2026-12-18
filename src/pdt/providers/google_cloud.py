"""Google Cloud facts: the sizes and limits of Cloud Run jobs and services.

Imports only the standard library; see pdt.providers.
"""

from __future__ import annotations

from collections.abc import Sequence

# The vCPU counts a Cloud Run job or service can have, and the least and the most memory, in
# MiB, each allows (https://docs.cloud.google.com/run/docs/configuring/services/memory-limits,
# the same for jobs: https://docs.cloud.google.com/run/docs/configuring/jobs/memory-limits).
CPU_MEMORY = {1: (512, 4096), 2: (512, 8192), 4: (2048, 16384), 6: (4096, 24576),
              8: (4096, 32768)}
# The memory sizes, in MiB, that each vCPU count, in millicores, may have in a job: any MiB in
# the range of CPU_MEMORY.
JOB_MEMORY: dict[int, Sequence[int]] = {
    cpu * 1000: range(low, high + 1) for cpu, (low, high) in CPU_MEMORY.items()}
# The vCPU, in millicores, of a job that sets no job.resources: Cloud Run's own default.
JOB_DEFAULT_CPU = 1000
# The most seconds a request to a web app may take, and the most instances it may have.
WEB_TIMEOUT_MAX = 3600
WEB_INSTANCES_MAX = 1000
