"""The size of a scheduled job: `job.resources` in the app's pdt.yml.

`job.resources.cpu` is the vCPU count of the job's container and `job.resources.memory` its
memory, written as a size such as `512MiB` or `2GiB`, the same way as `web.resources`. pdt
holds both as whole numbers, vCPU in millicores (thousandths of a vCPU, as Cloud Run writes
it) and memory in MiB, so a size compares and prints exactly.

Each cloud provider takes only some pairs of vCPU and memory (MEMORY). A job that sets one key
gets the other filled in: memory alone gets the fewest vCPU that can have it, and a vCPU count
alone gets the least memory that count takes. A job that sets neither gets DEFAULT_CPU with its
least memory, which is the size pdt deployed before the key existed. `pdt validate` refuses a
pair the provider does not take, and names the sizes it does take.

The `windows` provider runs the job on this PC, which has no size to set, so the key is refused
there.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import NamedTuple

from pdt import config, web_app

KEYS = {"cpu", "memory"}


class Size(NamedTuple):
    cpu_millicores: int
    memory_mib: int

    def cpu_text(self) -> str:
        """The vCPU count as the clouds take it: "0.25" for 250 millicores, "1" for 1000."""
        return _cpu_text(self.cpu_millicores)

    def describe(self) -> str:
        """'1 vCPU / 512 MiB' or '0.5 vCPU / 2 GiB'."""
        return f"{self.cpu_text()} vCPU / {_mib_text(self.memory_mib, ' ')}"


def _gib_steps(low: int, high: int, step: int = 1024) -> range:
    return range(low, high + 1, step)


# The memory sizes, in MiB, that each vCPU count, in millicores, may have, fewest vCPU first.
# Cloud Run jobs take any MiB in the range of web_app.CPU_MEMORY
# (https://docs.cloud.google.com/run/docs/configuring/jobs/memory-limits).
# AWS Batch runs jobs on Fargate
# (https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html).
# Container Apps gives 2 GiB to each vCPU, in steps of 0.25 vCPU, and at most 2 vCPU in an
# environment with no workload profiles
# (https://learn.microsoft.com/en-us/azure/container-apps/containers).
MEMORY: dict[str, dict[int, Sequence[int]]] = {
    "google-cloud": {cpu * 1000: range(low, high + 1)
                     for cpu, (low, high) in web_app.CPU_MEMORY.items()},
    "aws": {250: (512, 1024, 2048), 500: _gib_steps(1024, 4096), 1000: _gib_steps(2048, 8192),
            2000: _gib_steps(4096, 16384), 4000: _gib_steps(8192, 30720),
            8000: _gib_steps(16384, 61440, 4096), 16000: _gib_steps(32768, 122880, 8192)},
    "azure": {quarter * 250: (quarter * 512,) for quarter in range(1, 9)},
}
# The vCPU, in millicores, of a job that sets no job.resources: Cloud Run's own default, the
# smallest Fargate task, and the Container Apps size pdt has always used.
DEFAULT_CPU: dict[str, int] = {"google-cloud": 1000, "aws": 250, "azure": 500}


def size(app: dict, provider: str) -> Size:
    """The vCPU and memory of the app's job on `provider`."""
    return fill((app.get("job") or {}).get("resources") or {}, provider)


def fill(value: dict, provider: str) -> Size:
    """The size that the job.resources mapping `value` asks for on `provider`, with a key it
    leaves out filled in. Raises ConfigError when the provider does not take that size."""
    table = MEMORY[provider]
    cpu = _millicores(value["cpu"]) if "cpu" in value else DEFAULT_CPU[provider]
    if cpu not in table:
        raise config.ConfigError("job.resources.cpu must be one of "
                                 + _join([_cpu_text(count) for count in table]))
    if "memory" not in value:
        return Size(cpu, table[cpu][0])
    memory = web_app.memory_mib(value["memory"])
    if memory is None:
        raise config.ConfigError("job.resources.memory must be a size such as 512MiB or 2GiB")
    name = config.STORE_NAMES[provider]
    if "cpu" not in value:
        fits = [count for count, sizes in table.items() if memory in sizes]
        if not fits:
            raise config.ConfigError(f"job.resources.memory: no {name} job has "
                                     f"{_mib_text(memory)}; " + _takes(table))
        return Size(fits[0], memory)
    if memory not in table[cpu]:
        raise config.ConfigError(f"job.resources: a {name} job with {_cpu_text(cpu)} vCPU "
                                 f"cannot have {_mib_text(memory)}; " + _takes({cpu: table[cpu]}))
    return Size(cpu, memory)


DEFAULTS: dict[str, Size] = {provider: fill({}, provider) for provider in MEMORY}


def problems(app: dict, provider: str, where: str) -> list[str]:
    """The problems of the job's `job.resources` on `provider`."""
    value = app["job"].get("resources")
    if value is None:
        return []
    if not isinstance(value, dict):
        return [f"{where}: job.resources must be a mapping with cpu and memory"]
    found = config.key_problems(f"{where}: job.resources", value, KEYS)
    if provider == "windows":
        found.append(f"{where}: job.resources sizes a job in the cloud, and the windows "
                     "provider runs it on this PC; remove the key")
    elif provider in MEMORY:
        try:
            fill(value, provider)
        except config.ConfigError as e:
            found.append(f"{where}: {e}")
    return found


def _millicores(cpu: object) -> int | None:
    """250 for the `cpu: 0.25` YAML gives as a float, read exactly; None for a value that is no
    whole number of millicores."""
    if isinstance(cpu, bool) or not isinstance(cpu, (int, float)):
        return None
    millicores = Decimal(str(cpu)) * 1000
    return int(millicores) if millicores == millicores.to_integral_value() else None


def _cpu_text(millicores: int) -> str:
    return str(Decimal(millicores) / 1000)


def _mib_text(mib: int, gap: str = "") -> str:
    return f"{mib // 1024}{gap}GiB" if mib % 1024 == 0 else f"{mib}{gap}MiB"


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f", or {items[-1]}"


def _sizes_text(sizes: Sequence[int]) -> str:
    if isinstance(sizes, range):
        steps = f" in steps of {_mib_text(sizes.step)}" if sizes.step > 1 else ""
        return f"{_mib_text(sizes[0])} to {_mib_text(sizes[-1])}{steps}"
    return _join([_mib_text(mib) for mib in sizes])


def _takes(table: dict[int, Sequence[int]]) -> str:
    return "it takes " + "; ".join(f"{_cpu_text(cpu)} vCPU with {_sizes_text(sizes)}"
                                   for cpu, sizes in table.items())
