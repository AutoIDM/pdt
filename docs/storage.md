# Keeping files between runs

A scheduled job runs, writes some files, and stops. When its container exits, any files written to the container's local disk disappear. To keep reports and job state across runs, pdt gives every app a persistent folder in your cloud account (or on Windows). You can deploy an app, destroy it, and deploy it again without losing its stored files.

pdt creates one bucket per cloud account, named `pdt-data-` plus a short code, and gives each app its own folder inside it. In the cloud, `PDT_STORAGE_URL` points at that folder. On Windows Task Scheduler, it points at `%ProgramData%\pdt\APP\storage\`. Locally during `pdt run APP`, it points at `.pdt/storage/APP/` inside your project. Your app code stays identical everywhere.

## Reading and writing files in Python

Read and write files with `pdt.utils.storage`:

```python
from pdt.utils import storage

store = storage.store()
with store.open("report.csv", "wb") as f:
    f.write(b"name,count\n")
```

`store.fs()` gives you the full [fsspec](https://filesystem-spec.readthedocs.io/) filesystem rooted at your app's folder. Put per-run outputs under `store.run_folder()`, which creates a new `runs/<time>-<id>/` folder for each run.

## Syncing state between runs

Some jobs carry files from one run to the next, such as a Meltano bookmark or a local SQLite or DuckDB database. Keep those files in the `state` folder provided by `storage.sync()`, and write reports meant for people into its `output` folder:

```python
from pdt.utils import storage

with storage.sync() as run:
    # keep anything the next run needs inside run.state/
    (run.output / "report.csv").write_text("name,count\n")
```

`storage.sync()` downloads `state/` and acquires a lock so two runs of the same job cannot overwrite each other's files. When the block finishes cleanly, it uploads `run.output` to this run's `runs/` folder, verifies nobody else changed `state/`, uploads the updated state, and releases the lock. If the block raises an error or is interrupted, it still uploads `run.output` and releases the lock, leaving `state/` as the last good run left it.

For state that is safe to save even after a partial failure (such as Meltano bookmarks or rotating OAuth refresh tokens), pass `storage.sync(push_state_on_error=True)`. Both local working folders stay under `.pdt/runs/` in the app folder for inspection.

To control the lease manually instead of using a `with` block, call `store.pull("state/", folder)` to get a lease, then `store.push(folder, "state/", lease)` on success or `store.abort(lease)` on failure.

If a run crashes before unlocking, the next run takes over the lock immediately when it can verify the holder is gone (same computer with a dead process, or the same `PDT_RUN_ID`). Otherwise it waits 30 minutes, or you can release the lock yourself with `pdt storage APP unlock` (which asks to confirm first).

For PowerShell jobs, pdt manages `$env:PDT_OUTPUT_DIR` and `$env:PDT_STATE_DIR` automatically. See [PowerShell apps](writing-apps.md#powershell-apps).

## Inspecting, downloading, and querying files from the CLI

From your computer, `pdt storage` reads your app's stored files using your cloud sign-in:

```bash
pdt storage my-report ls
pdt storage my-report ls runs/ --recursive
pdt storage my-report get runs/2026-10-21-abc/report.csv
pdt storage my-report --open
```

To query CSV, Parquet, or JSON files directly with DuckDB SQL, put storage-relative paths or glob patterns in single quotes. pdt downloads the matching files into a temporary folder, rewrites the paths, and prints the results as a table:

```bash
pdt storage my-report query "SELECT * FROM 'runs/*/report.csv' LIMIT 20"
pdt storage my-report query "SELECT status, count(*) FROM 'report.csv' GROUP BY status"
```

`pdt storage APP destroy` is the only command that deletes stored files, and it asks before deleting anything. To opt an app out of having its own storage folder, set `storage: false` in its `pdt.yml`.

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
| Scheduled jobs (Azure and Google Cloud) | `storage.store(app="<app>")`, `storage.read_only("<app>")`, or `pdt storage <app> ls\|get` | Works the same locally under `pdt run` and in the cloud. |

In Python, `storage.read_only` works identically across every provider and during local `pdt run`, so an app using it moves between clouds without code changes:

```python
from pathlib import Path
from pdt.utils import storage

other = storage.store(app="other-app")
storage.read_only("other-app").fetch("state/warehouse.duckdb", Path(".cache/warehouse.duckdb"))
```

In any other language, run the standard `pdt storage` command inside your app. When `PDT_STORAGE_READ_URLS` is set (both during `pdt run` and in deployed containers), `pdt storage <app> ls|get` uses the app's own managed identity and needs no login:

```bash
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
