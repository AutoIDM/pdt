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


@dataclass(frozen=True)
class Sizes:
    """The vCPU and memory pairs a container may have."""

    # Each vCPU count and the memory sizes, in MiB, it may have, fewest vCPU first. A range
    # stands for any size in it; a tuple for the only sizes there are.
    memory: Mapping[Decimal, Sequence[int]]
    # The vCPU of a container whose settings name none; it gets its least memory.
    default_cpu: Decimal


@dataclass(frozen=True)
class WebLimits:
    """What a web app may have: its sizes, how long a request may take, and how many
    instances may run."""

    sizes: Sizes
    # The seconds a request may take, and what it gets when web.resources.timeout is not set.
    timeout: range
    default_timeout: int
    max_instances: int


@dataclass(frozen=True)
class Cloud:
    job: Sizes
    # None when pdt cannot run a web app on this cloud yet.
    web: WebLimits | None
    # The problems of the merged `platform:` values only this cloud takes, each starting with
    # the key, for example "platform.account: ...".
    platform_problems: Callable[[Mapping[str, object]], list[str]]
