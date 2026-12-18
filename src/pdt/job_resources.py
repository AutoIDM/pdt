"""The size of a scheduled job: `job.resources` in the app's pdt.yml.

`job.resources.cpu` is the vCPU count of the job's container and `job.resources.memory` its
memory, written as a size such as `512MiB` or `2GiB`, the same way as `web.resources`; see
pdt.sizes for how a key left out is filled in. The sizes each cloud takes are the `job` of its
module in pdt.providers. A job that sets neither key gets that cloud's default, the size pdt
deployed before the key existed.

The `windows` provider runs the job on this PC, which has no size to set, so the key is refused
there.
"""

from __future__ import annotations

from pdt import config, providers, sizes
from pdt.sizes import Size

KEYS = {"cpu", "memory"}


def size(app: dict, provider: str) -> Size:
    """The vCPU and memory of the app's job on `provider`. Raises ConfigError when the cloud
    does not take the size job.resources asks for."""
    return sizes.pick(providers.CLOUDS[provider].job,
                      (app.get("job") or {}).get("resources") or {}, "job.resources",
                      config.STORE_NAMES[provider])


DEFAULTS: dict[str, Size] = {provider: size({}, provider) for provider in providers.CLOUDS}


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
    elif provider in providers.CLOUDS:
        try:
            size(app, provider)
        except config.ConfigError as e:
            found.append(f"{where}: {e}")
    return found
