# Keeping files between runs

A scheduled job runs, writes some files, and stops. Then the container it ran in is thrown away, and any local files go with it. So pdt gives every app a persistent folder in your cloud account (or on Windows). Deploy the app, destroy it, deploy it again: the folder and everything in it stay intact.

pdt creates one bucket per cloud account, named `pdt-data-` plus a short code, and gives each app its own folder inside it. When your app runs in the cloud, `PDT_STORAGE_URL` points at that folder. A Windows scheduled task points it at `%ProgramData%\pdt\APP\storage\`. When you run `pdt run APP` on your own computer, it points at `.pdt/storage/APP/` inside your project instead. Your app code is the same in every place.

Cloud storage permissions granted during a deploy can take a few minutes to take effect (up to 10 minutes on Azure). If an app's first storage call after a deploy gets a permission error, pdt logs a retry notice and backs off from 5 to 30 seconds for up to 10 minutes in scheduled jobs (30 seconds in web apps) before failing.

## Reading and writing files in Python

Write and read files with `pdt.utils.storage`:

```python
from pdt.utils import storage

store = storage.store()
with store.open("report.csv", "wb") as f:
    f.write(b"name,count\n")
```

`store.fs()` gives you the full [fsspec](https://filesystem-spec.readthedocs.io/) filesystem, rooted at your app's folder. Output from one run goes under `store.run_folder()`, which names a new `runs/<time>-<id>/` folder each run.

## Syncing state between runs

Some jobs need files from the last run, such as a Meltano bookmark or a local SQLite/DuckDB database. Keep those in the `state` folder that `storage.sync()` hands you, and put anything a person may want to look at afterwards in its `output` folder:

```python
from pdt.utils import storage

with storage.sync() as run:
    # do the work; keep anything the next run needs inside run.state/
    (run.output / "report.csv").write_text("name,count\n")
```

`sync` copies `state/` down from your app's folder and locks it, so a second copy of your job cannot run at the same time and mix up the files. When the block ends, it uploads `run.output` to this run's `runs/` folder, checks that nobody else changed the state files, saves them, and unlocks. When the block raises, or the run is interrupted, it still uploads `run.output`, unlocks, and leaves `state/` as it was, so the next run starts from the last good state. An app whose state is safe to keep at any point, such as a Meltano bookmark or an OAuth token that rotates on every login, passes `storage.sync(push_state_on_error=True)` so a failed run keeps what it saved. Both local folders live under `.pdt/runs/` in the app folder and stay there for inspection.

The same steps by hand are `store.pull("state/", folder)`, which returns a lease, then `store.push(folder, "state/", lease)` on success or `store.abort(lease)` on failure.

A run that dies without reaching either call leaves the lock behind. The next run takes it over right away when it can tell the holder is gone: the holder ran on the same computer and its process has ended, or it carries the same `PDT_RUN_ID`. Otherwise it waits 30 minutes, or you release the lock yourself with `pdt storage APP unlock`, which asks first.

For PowerShell jobs, pdt manages `$env:PDT_OUTPUT_DIR` and `$env:PDT_STATE_DIR` automatically; see [PowerShell apps](writing-apps.md#powershell-apps).

## Inspecting, downloading, and querying files from the CLI

From your own computer, `pdt storage` reads your app's files using your cloud sign-in:

```
pdt storage my-report ls
pdt storage my-report ls runs/ --recursive
pdt storage my-report get runs/2026-10-21-abc/report.csv
pdt storage my-report --open
```

To query CSV, Parquet, or JSON files directly with DuckDB SQL, put storage-relative paths or glob patterns in single quotes inside the query. pdt downloads the matching files into a temporary folder, rewrites the paths, and prints the result as a table:

```
pdt storage my-report query "SELECT * FROM 'runs/*/report.csv' LIMIT 20"
pdt storage my-report query "SELECT status, count(*) FROM 'report.csv' GROUP BY status"
```

`pdt storage APP destroy` is the only command that deletes stored files, and it asks first. An app that needs no storage sets `storage: false` in its `pdt.yml`.

## Reading another app's files

An app can read files from any app listed under `storage: read:` in its `pdt.yml`. Access is always read-only, so one app cannot overwrite or delete another app's data.

```yaml
storage:
  read:
    - other-app
```

How your code reads those files depends on the app profile and cloud:

| Profile and provider | How your app reads files | Notes |
| --- | --- | --- |
| Google Cloud web app | Normal file reads under `/pdt/storage/<app>/` (or `PDT_STORAGE_READ_DIR`), plus `storage.read_only` or `pdt storage <app> ls\|get` | Cloud Run mounts each folder read-only through Cloud Storage FUSE. New files appear within about a minute. |
| Azure web app | `storage.read_only("<app>")` in Python, or `pdt storage <app> ls\|get` in any language | Azure Container Apps cannot mount Blob Storage, so there is no `/pdt/storage/` folder. Works with `storage.enabled: false` too. Custom `Dockerfile` apps need only `pdt-cli[apps]` (no `pdt.yml` required in the container). |
| Scheduled jobs (AWS, Azure, and Google Cloud) | `storage.store(app="<app>")`, `storage.read_only("<app>")`, or `pdt storage <app> ls\|get` in any language, PowerShell too | Works the same locally under `pdt run` and in the cloud. Works with `storage.enabled: false` too. |

In Python, `storage.read_only` works identically across every provider and during local `pdt run`, so an app using it moves between clouds without code changes:

```python
from pathlib import Path
from pdt.utils import storage

other = storage.store(app="other-app")
storage.read_only("other-app").fetch("state/warehouse.duckdb", Path(".cache/warehouse.duckdb"))
```

In any other language, run the standard `pdt storage` command inside your app. When `PDT_STORAGE_READ_URLS` is set (both during `pdt run` and in deployed containers), `pdt storage <app> ls|get` uses the app's own managed identity and needs no login:

```
pdt storage other-app ls
pdt storage other-app ls runs/ --json
pdt storage other-app get state/warehouse.duckdb /tmp/warehouse.duckdb
```

### How a web app reads another app's files

In both diagrams, a job named `warehouse` writes a file, and a web app listing `warehouse` under `storage: read:` reads it. `pdt deploy` grants the web app's identity read access to `warehouse/` and no other folder.

**Google Cloud.** Cloud Run mounts the folder through Cloud Storage FUSE. Your server opens files normally, and Google fetches them from the bucket on demand.

```mermaid
sequenceDiagram
    participant W as warehouse (a job)
    participant C as Cloud Storage bucket
    participant F as Cloud Storage FUSE (Google's program in the instance)
    participant S as Your server (your container)
    W->>C: Write warehouse/sales.csv
    S->>F: open("/pdt/storage/warehouse/sales.csv")
    F->>C: Read warehouse/sales.csv as the service account of the web app
    C-->>F: The file
    F-->>S: The file content
    Note over F: Directory listings cache for about 1 minute
```

**Azure.** Because Azure Container Apps cannot mount Blob Storage, your server fetches each file on demand with `pdt storage` or `pdt.utils.storage.read_only`.

```mermaid
sequenceDiagram
    participant W as warehouse (a job)
    participant C as Blob Storage container
    participant P as pdt storage (a command in your container)
    participant S as Your server (your container)
    W->>C: Write warehouse/sales.csv
    S->>P: pdt storage warehouse get sales.csv /tmp/sales.csv
    P->>C: Read warehouse/sales.csv as the managed identity of the web app
    C-->>P: The file
    P-->>S: /tmp/sales.csv is written, exit 0
    Note over S: Local copy stays static until you run the command again
```

Run `pdt deploy APP` after changing `storage.read`.
