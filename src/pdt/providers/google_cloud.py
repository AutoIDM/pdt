"""Google Cloud: jobs run as Cloud Run jobs and web apps as Cloud Run services.

Imports only the standard library; see pdt.providers.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from pdt.providers.cloud import Cloud, Web

# vCPU count -> the memory sizes, in MiB, a Cloud Run job or service with that many vCPU may
# have: any MiB from the least to the most
# (https://docs.cloud.google.com/run/docs/configuring/services/memory-limits, the same for jobs:
# https://docs.cloud.google.com/run/docs/configuring/jobs/memory-limits).
MEMORY_MIB_BY_VCPU = {
    Decimal(1): range(512, 4096 + 1),
    Decimal(2): range(512, 8192 + 1),
    Decimal(4): range(2048, 16384 + 1),
    Decimal(6): range(4096, 24576 + 1),
    Decimal(8): range(4096, 32768 + 1),
}
# A request may take up to an hour, and a service may have 1000 instances
# (https://docs.cloud.google.com/run/docs/configuring/request-timeout).
# A web app that sets no size gets 1 vCPU, Cloud Run's own default, as a job does. web.domain
# becomes a Cloud Run domain mapping
# (https://docs.cloud.google.com/run/docs/mapping-custom-domains).
WEB = Web(cpu=Decimal(1), timeout=range(1, 3601), default_timeout=300, max_instances=1000,
          custom_domain=True)


def platform_problems(platform: Mapping[str, object]) -> list[str]:
    """Google Cloud takes any project and region name; the deploy checks them."""
    return []


CLOUD = Cloud(memory_mib_by_vcpu=MEMORY_MIB_BY_VCPU, job_cpu=Decimal(1), web=WEB,
              platform_problems=platform_problems)
