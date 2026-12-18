"""The size of an app's container: `resources:` in its pdt.yml, with `cpu` and `memory`.

`resources.cpu` is the vCPU count of the container and `resources.memory` its memory, written as
a size such as `512MiB` or `2GiB`. A job and a web app read them the same way, against the one
size table of their cloud (pdt.providers): a key left out is filled in, memory alone getting the
fewest vCPU that can have it and a vCPU count alone the least memory that count takes, and a pair
the cloud does not take is refused with the sizes it does take. An app that sets neither key gets
its cloud's default for a job or a web app, the size pdt deployed before the key existed.

The `windows` provider runs a job on this PC, which has no size to set, so the key is refused
there.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import NamedTuple

from pdt import config, providers
from pdt.providers.cloud import MemoryMibByVcpu

KEYS = {"cpu", "memory"}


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


def size(app: dict, provider: str) -> Size:
    """The vCPU and memory of the app's container on `provider`, a cloud. Raises ConfigError
    when the cloud does not take the size `resources:` asks for."""
    return pick(providers.CLOUDS[provider].memory_mib_by_vcpu, default_cpu(provider, app.get("app_profile")),
                app.get("resources") or {}, config.STORE_NAMES[provider])


def default(provider: str, app_profile: str = "job") -> Size:
    """The size an app that sets no `resources:` gets on `provider`."""
    return size({"app_profile": app_profile}, provider)


def default_cpu(provider: str, app_profile: str | None) -> Decimal:
    cloud = providers.CLOUDS[provider]
    return cloud.web.cpu if app_profile == "web" and cloud.web else cloud.job_cpu


def problems(app: dict, provider: str, where: str) -> list[str]:
    """The problems of the app's `resources:` on `provider`."""
    value = app.get("resources")
    if not value:
        return []
    found = config.key_problems(f"{where}: resources", value, KEYS)
    if provider == "windows":
        found.append(f"{where}: resources sizes a container in the cloud, and the windows "
                     "provider runs the app on this PC; remove the key")
    elif provider in providers.CLOUDS:
        try:
            size(app, provider)
        except config.ConfigError as e:
            found.append(f"{where}: {e}")
    return found


def pick(memory_mib_by_vcpu: MemoryMibByVcpu, cpu_default: Decimal,
         value: Mapping[str, object], cloud: str) -> Size:
    """The size that the `cpu` and `memory` of the `resources:` mapping `value` ask for on
    `cloud` (its name, for messages), with a key left out filled in. Raises ConfigError when the
    cloud does not take that size."""
    cpu = read_cpu(value["cpu"]) if "cpu" in value else cpu_default
    if cpu is None or cpu not in memory_mib_by_vcpu:
        raise config.ConfigError("resources.cpu must be one of "
                                 + _join([cpu_text(count) for count in memory_mib_by_vcpu]))
    if "memory" not in value:
        return Size(cpu, memory_mib_by_vcpu[cpu][0])
    memory = memory_mib(value["memory"])
    if memory is None:
        raise config.ConfigError("resources.memory must be a size such as 512MiB or 2GiB")
    if "cpu" not in value:
        fits = [count for count, allowed in memory_mib_by_vcpu.items() if memory in allowed]
        if not fits:
            raise config.ConfigError(f"resources.memory: {cloud} has no size with "
                                     f"{mib_text(memory)}; " + _takes(memory_mib_by_vcpu))
        return Size(fits[0], memory)
    if memory not in memory_mib_by_vcpu[cpu]:
        raise config.ConfigError(f"resources: {cpu_text(cpu)} vCPU cannot have {mib_text(memory)} "
                                 f"on {cloud}; " + _takes({cpu: memory_mib_by_vcpu[cpu]}))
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


def _takes(memory_mib_by_vcpu: MemoryMibByVcpu) -> str:
    return "it takes " + "; ".join(f"{cpu_text(cpu)} vCPU with {_sizes_text(allowed)}"
                                   for cpu, allowed in memory_mib_by_vcpu.items())
