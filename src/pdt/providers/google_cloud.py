"""Google Cloud: jobs run as Cloud Run jobs and web apps as Cloud Run services.

Imports only the standard library; see pdt.providers.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from pdt.providers.cloud import Cloud, Sizes, WebLimits

# The vCPU counts a Cloud Run job or service can have, and any MiB from the least to the most
# memory each allows (https://docs.cloud.google.com/run/docs/configuring/services/memory-limits,
# the same for jobs: https://docs.cloud.google.com/run/docs/configuring/jobs/memory-limits).
# A container that sets no size gets 1 vCPU, Cloud Run's own default.
SIZES = Sizes(
    memory={Decimal(cpu): range(low, high + 1)
            for cpu, (low, high) in ((1, (512, 4096)), (2, (512, 8192)), (4, (2048, 16384)),
                                     (6, (4096, 24576)), (8, (4096, 32768)))},
    default_cpu=Decimal(1),
)
# A request may take up to an hour, and a service may have 1000 instances
# (https://docs.cloud.google.com/run/docs/configuring/request-timeout).
WEB = WebLimits(sizes=SIZES, timeout=range(1, 3601), default_timeout=300, max_instances=1000)


def platform_problems(platform: Mapping[str, object]) -> list[str]:
    """Google Cloud takes any project and region name; the deploy checks them."""
    return []


CLOUD = Cloud(job=SIZES, web=WEB, platform_problems=platform_problems)
