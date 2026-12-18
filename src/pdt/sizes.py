"""The size of a container, its vCPU and memory, and the one rule that reads it from config.

`job.resources` and `web.resources` both take `cpu` and `memory`, and `pick` reads them the
same way against the sizes the cloud takes (pdt.providers.cloud.Sizes): a key left out is
filled in, memory alone getting the fewest vCPU that can have it and a vCPU count alone the
least memory that count takes, and a pair the cloud does not take is refused with the sizes it
does take.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import NamedTuple

from pdt import config
from pdt.providers.cloud import Sizes


class Size(NamedTuple):
    cpu: Decimal
    memory_mib: int

    def cpu_text(self) -> str:
        """The vCPU count as every cloud takes it as text: "0.25", "1", "16"."""
        return cpu_text(self.cpu)

    def memory_text(self) -> str:
        """"512MiB" or "2GiB", as pdt.yml writes it."""
        return mib_text(self.memory_mib)

    def describe(self) -> str:
        """'1 vCPU / 512 MiB' or '0.5 vCPU / 2 GiB'."""
        return f"{self.cpu_text()} vCPU / {mib_text(self.memory_mib, ' ')}"


def pick(sizes: Sizes, value: Mapping[str, object], key: str, cloud: str) -> Size:
    """The size that the `cpu` and `memory` of `value`, the mapping at `key` (job.resources or
    web.resources), ask for on `cloud` (its name, for messages), with a key left out filled in.
    Raises ConfigError when the cloud does not take that size."""
    table = sizes.memory
    cpu = read_cpu(value["cpu"]) if "cpu" in value else sizes.default_cpu
    if cpu is None or cpu not in table:
        raise config.ConfigError(f"{key}.cpu must be one of "
                                 + _join([cpu_text(count) for count in table]))
    if "memory" not in value:
        return Size(cpu, table[cpu][0])
    memory = memory_mib(value["memory"])
    if memory is None:
        raise config.ConfigError(f"{key}.memory must be a size such as 512MiB or 2GiB")
    if "cpu" not in value:
        fits = [count for count, allowed in table.items() if memory in allowed]
        if not fits:
            raise config.ConfigError(f"{key}.memory: {cloud} has no size with "
                                     f"{mib_text(memory)}; " + _takes(table))
        return Size(fits[0], memory)
    if memory not in table[cpu]:
        raise config.ConfigError(f"{key}: {cpu_text(cpu)} vCPU cannot have {mib_text(memory)} "
                                 f"on {cloud}; " + _takes({cpu: table[cpu]}))
    return Size(cpu, memory)


def read_cpu(value: object) -> Decimal | None:
    """The vCPU count a `cpu:` value names, exactly: YAML gives `cpu: 0.25` as a float, and
    Decimal reads its shortest text, 0.25. None for anything that is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return Decimal(str(value))


def memory_mib(text: object) -> int | None:
    """512 for "512MiB", 2048 for "2GiB"; None for any other value."""
    for unit, size in (("MiB", 1), ("GiB", 1024)):
        number = text[:-len(unit)] if isinstance(text, str) and text.endswith(unit) else ""
        if number.isdigit():
            return int(number) * size
    return None


def cpu_text(cpu: Decimal) -> str:
    # normalize() drops trailing zeros (1.0 to 1); "f" keeps 10 from printing as 1E+1.
    return f"{cpu.normalize():f}"


def mib_text(mib: int, gap: str = "") -> str:
    return f"{mib // 1024}{gap}GiB" if mib % 1024 == 0 else f"{mib}{gap}MiB"


def _join(items: list[str]) -> str:
    return " or ".join(items) if len(items) <= 2 else ", ".join(items[:-1]) + f", or {items[-1]}"


def _sizes_text(sizes: Sequence[int]) -> str:
    if isinstance(sizes, range) and len(sizes) > 1:
        steps = f" in steps of {mib_text(sizes.step)}" if sizes.step > 1 else ""
        return f"{mib_text(sizes[0])} to {mib_text(sizes[-1])}{steps}"
    return _join([mib_text(mib) for mib in sizes])


def _takes(table: Mapping[Decimal, Sequence[int]]) -> str:
    return "it takes " + "; ".join(f"{cpu_text(cpu)} vCPU with {_sizes_text(allowed)}"
                                   for cpu, allowed in table.items())
