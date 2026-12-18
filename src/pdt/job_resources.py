"""The size of a scheduled job: `job.resources` in the app's pdt.yml.

`job.resources.cpu` is the vCPU count of the job's container and `job.resources.memory` its
memory, written as a size such as `512MiB` or `2GiB`, the same way as `web.resources`. A job
that sets neither gets the provider's DEFAULTS, the size pdt deployed before the key existed.

Each cloud provider takes only some pairs of vCPU and memory. A job that sets one key gets the
other filled in, so `memory: 2GiB` alone works on every provider: memory alone gets the fewest
vCPU that can hold it, and vCPU alone gets the least memory that vCPU allows, never below the
provider's default memory. `pdt validate` refuses a pair the provider does not take, and names
the sizes it does take.

The `windows` provider runs the job on this PC, which has no size to set, so the key is refused
there.
"""

from __future__ import annotations

from typing import NamedTuple

from pdt import web_app

KEYS = {"cpu", "memory"}


class Size(NamedTuple):
    cpu: float
    memory_mib: int

    @property
    def memory_gib(self) -> float:
        return self.memory_mib / 1024

    def describe(self) -> str:
        """'1 vCPU / 512 MiB' or '0.5 vCPU / 2 GiB'."""
        memory = (f"{self.memory_mib} MiB" if self.memory_mib < 1024
                  else f"{self.memory_gib:g} GiB")
        return f"{self.cpu:g} vCPU / {memory}"


# What each provider ran every job with before job.resources existed: Cloud Run's own default,
# the smallest Fargate task, and the Container Apps size pdt chose.
DEFAULTS = {"google-cloud": Size(1, 512), "aws": Size(0.25, 512), "azure": Size(0.5, 1024)}


def _steps(low: int, high: int, step: int) -> tuple[int, ...]:
    return tuple(range(low, high + 1, step))


# The memory, in MiB, each vCPU count may have.
# Cloud Run jobs: https://docs.cloud.google.com/run/docs/configuring/jobs/memory-limits, the
# same table as web_app.CPU_MEMORY; any whole MiB in the range.
# Fargate, which AWS Batch runs jobs on:
# https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html
# Container Apps (consumption): 2 GiB for each vCPU, in steps of 0.25 vCPU, at most 2 vCPU in
# an environment with no workload profiles:
# https://learn.microsoft.com/en-us/azure/container-apps/containers
MEMORY_RANGES = {
    "google-cloud": {cpu: (low, high) for cpu, (low, high) in web_app.CPU_MEMORY.items()},
}
MEMORY_CHOICES = {
    "aws": {0.25: (512, 1024, 2048), 0.5: _steps(1024, 4096, 1024),
            1: _steps(2048, 8192, 1024), 2: _steps(4096, 16384, 1024),
            4: _steps(8192, 30720, 1024), 8: _steps(16384, 61440, 4096),
            16: _steps(32768, 122880, 8192)},
    "azure": {quarter / 4: (quarter * 512,) for quarter in range(1, 9)},
}
PROVIDERS = (*MEMORY_RANGES, *MEMORY_CHOICES)


def cpus(provider: str) -> list[float]:
    return sorted(MEMORY_RANGES.get(provider) or MEMORY_CHOICES[provider])


def allows(provider: str, cpu: float, memory_mib: int) -> bool:
    if provider in MEMORY_RANGES:
        low, high = MEMORY_RANGES[provider].get(cpu, (1, 0))
        return low <= memory_mib <= high
    return memory_mib in MEMORY_CHOICES[provider].get(cpu, ())


def least_memory(provider: str, cpu: float) -> int:
    if provider in MEMORY_RANGES:
        return MEMORY_RANGES[provider][cpu][0]
    return MEMORY_CHOICES[provider][cpu][0]


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def size(app: dict, provider: str) -> Size:
    """The vCPU and memory this job runs with on `provider`. Assumes `problems` found none."""
    from pdt import config

    found = fill((app.get("job") or {}).get("resources") or {}, provider)
    if isinstance(found, str):
        raise config.ConfigError(f"{app['name']}: {found}")
    return found


def fill(value: dict, provider: str) -> Size | str:
    """The size `value` (a job.resources mapping) asks for on `provider`, with a key it leaves
    out filled in; or why the provider cannot run that size."""
    default = DEFAULTS[provider]
    cpu = _number(value.get("cpu", default.cpu))
    if cpu is None or cpu not in cpus(provider):
        return "job.resources.cpu must be one of " + _join(f"{count:g}" for count in cpus(provider))
    if "memory" not in value:
        if "cpu" not in value:
            return default
        memory = max(least_memory(provider, cpu), default.memory_mib)
        if not allows(provider, cpu, memory):
            memory = least_memory(provider, cpu)
        return Size(cpu, memory)
    memory = web_app.memory_mib(value["memory"])
    if memory is None:
        return "job.resources.memory must be a size such as 512MiB or 2GiB"
    if "cpu" not in value:
        fits = [count for count in cpus(provider) if allows(provider, count, memory)]
        if not fits:
            return (f"job.resources.memory: no {_NAMES[provider]} job has {_size(memory)}; "
                    + _choices(provider))
        return Size(fits[0], memory)
    if not allows(provider, cpu, memory):
        return (f"job.resources: a {_NAMES[provider]} job with {cpu:g} vCPU cannot have "
                f"{_size(memory)}; " + _choices(provider, cpu))
    return Size(cpu, memory)


_NAMES = {"google-cloud": "Google Cloud", "aws": "AWS", "azure": "Azure"}


def _size(mib: int) -> str:
    return f"{mib // 1024}GiB" if mib % 1024 == 0 else f"{mib}MiB"


def _join(items) -> str:
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f", or {items[-1]}"


def _memory_text(provider: str, cpu: float) -> str:
    if provider in MEMORY_RANGES:
        low, high = MEMORY_RANGES[provider][cpu]
        return f"{_size(low)} to {_size(high)}"
    choices = MEMORY_CHOICES[provider][cpu]
    if len(choices) > 3:
        step = choices[1] - choices[0]
        return f"{_size(choices[0])} to {_size(choices[-1])} in steps of {_size(step)}"
    return _join(_size(choice) for choice in choices)


def _choices(provider: str, cpu: float | None = None) -> str:
    counts = [cpu] if cpu is not None else cpus(provider)
    return "it takes " + "; ".join(f"{count:g} vCPU with {_memory_text(provider, count)}"
                                   for count in counts)


def problems(app: dict, provider: str, where: str) -> list[str]:
    """The problems of the job's `job.resources` on `provider`."""
    from pdt import config

    value = app["job"].get("resources")
    if value is None:
        return []
    if not isinstance(value, dict):
        return [f"{where}: job.resources must be a mapping with cpu and memory"]
    found = config.key_problems(f"{where}: job.resources", value, KEYS)
    if provider == "windows":
        return found + [f"{where}: job.resources sizes a job in the cloud, and the windows "
                        "provider runs it on this PC; remove the key"]
    if provider not in PROVIDERS:
        return found
    size_or_problem = fill(value, provider)
    if isinstance(size_or_problem, str):
        found.append(f"{where}: {size_or_problem}")
    return found
