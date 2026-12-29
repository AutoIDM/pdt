"""`pdt run <job> --deployed` inside a running app that may start that job.

A running app gets PDT_START_TARGETS, the jobs its `permissions: start:` names
(see `pdt.utils.jobs`). There `pdt run <job> --deployed` starts a run of that job
as the app itself, so a PowerShell app, or any program in the app's container,
starts one the way a Python app does with `jobs.start`.
"""

from __future__ import annotations

from pdt import console
from pdt.utils import jobs


def start_from_app(other: str | None) -> int:
    if not other:
        console.error("name the job to start: pdt run <app> --deployed")
        return 1
    try:
        run_id = jobs.start(other)
    except jobs.StartError as e:
        console.error(console.escape(str(e)))
        return 1
    except ModuleNotFoundError as e:
        console.error(f"missing {console.value(e.name or str(e))}; install "
                      f"{console.value('pdt-cli[apps]')} in this container to start a run")
        return 1
    console.done(f"Started {console.value(other)}: run {console.value(run_id)}.")
    return 0


def local_targets(app: dict) -> dict[str, dict]:
    """What `pdt run` gives an app: each job it may start, as a run on this computer."""
    return {other: {"provider": "local"} for other in app.get("permissions_start", [])}
