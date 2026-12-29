"""The shape of what pdt knows about one cloud provider: every module in pdt.providers fills
in one `Cloud`, so each cloud answers the same questions and pdt never branches on its name.

A vCPU count is a Decimal, in vCPU as the user writes it (`cpu: 0.25`), so a size compares
exactly. Memory is a whole number of MiB, the smallest step any of the clouds takes.

Imports only the standard library; see pdt.providers.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

# vCPU count -> the memory sizes, in MiB, a container with that many vCPU may have; fewest vCPU
# first. A range stands for any size in it; a tuple for the only sizes there are.
MemoryMibByVcpu = Mapping[Decimal, Sequence[int]]


@dataclass(frozen=True)
class Web:
    """What only a web app has: its default size, how long a request may take, and how many
    instances may run. A job serves no requests and runs one container."""

    # The vCPU of a web app whose `resources:` names none; it gets its least memory.
    cpu: Decimal
    # The seconds a request may take, and what it gets when web.timeout is not set.
    timeout: range
    default_timeout: int
    max_instances: int
    # Whether pdt can serve the app at a domain of the user's own (web.domain) on this cloud.
    custom_domain: bool = False


@dataclass(frozen=True)
class Cloud:
    # The sizes of every container on this cloud, a job's and a web app's alike.
    memory_mib_by_vcpu: MemoryMibByVcpu
    # The vCPU of a job whose `resources:` names none; it gets its least memory.
    job_cpu: Decimal
    # None when pdt cannot run a web app on this cloud yet.
    web: Web | None
    # The problems of the merged `platform:` values only this cloud takes, each starting with
    # the key, for example "platform.account: ...".
    platform_problems: Callable[[Mapping[str, object]], list[str]]
