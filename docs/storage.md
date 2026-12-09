# Keeping files between runs

A scheduled job runs, writes some files, and stops. Then the container it ran in is thrown away, and any local files go with it. So pdt gives every app a persistent folder in your cloud account (or on Windows). Deploy the app, destroy it, deploy it again: the folder and everything in it stay intact.

pdt creates one bucket per cloud account, named `pdt-data-` plus a short code, and gives each app its own folder inside it. When your app runs in the cloud, `PDT_STORAGE_URL` points at that folder. A Windows scheduled task points it at `%ProgramData%\pdt\APP\storage\`. When you run `pdt run APP` on your own computer, it points at `.pdt/storage/APP/` inside your project instead. Your app code is the same in every place.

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

An app can read the folders of the apps listed under `storage: read:` in its `pdt.yml`. It cannot change them.

```yaml
storage:
  read:
    - other-app
```

- **Scheduled jobs (Azure and Google Cloud only):** Read another app's folder with `storage.store(app="other-app")`, or fetch a single file without a lock only when it changed using `storage.read_only("other-app").fetch(...)`:

```python
from pathlib import Path
from pdt.utils import storage

other = storage.store(app="other-app")
storage.read_only("other-app").fetch("state/warehouse.duckdb", Path(".cache/warehouse.duckdb"))
```

- **Web apps (Google Cloud):** Google Cloud mounts each listed app's folder read-only at `/pdt/storage/<app>/`, with `PDT_STORAGE_READ_DIR` pointing to the parent folder both locally and in the cloud. New files appear within about a minute.
- **Web apps (Azure):** Azure Container Apps cannot mount Blob Storage, so the app has no folder at `/pdt/storage/`. Instead, the app fetches files on demand: Python apps call `storage.read_only("<app>").fetch(...)`, and apps in any language run `pdt storage read <app> ls [PATH]` or `pdt storage read <app> get PATH [DEST]` from the app folder. The command uses the deployed app's managed identity and needs no login. An app with its own `Dockerfile` must install `pdt-cli` to use the command.
- **Every provider:** `storage.read_only` and `pdt storage read` also work in jobs, Google Cloud web apps, and local `pdt run`, so an app using them moves between providers without changes.

### How a web app reads another app's files

In both diagrams, a job named `warehouse` writes a file, and a web app that lists `warehouse` under `storage: read:` reads it. On both clouds, `pdt deploy` grants the web app's identity read access to `warehouse/` and no other folder.

**Google Cloud.** Cloud Run mounts the folder. Your server opens a file with a normal file call, and Google's program reads it from the bucket at that moment.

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
    Note over F: The list of file names stays in memory for about 1 minute
```

**Azure.** Azure Container Apps cannot mount Blob Storage, so no folder exists. Your server fetches each file on demand with `pdt storage read` or `pdt.utils.storage.read_only`.

```mermaid
sequenceDiagram
    participant W as warehouse (a job)
    participant C as Blob Storage container
    participant P as pdt storage read (a command in your container)
    participant S as Your server (your container)
    W->>C: Write warehouse/sales.csv
    S->>P: pdt storage read warehouse get sales.csv /tmp/sales.csv
    P->>C: Read warehouse/sales.csv as the managed identity of the web app
    C-->>P: The file
    P-->>S: /tmp/sales.csv is written, exit 0
    Note over S: The copy does not change later. Run the command again for a newer version
```

Run `pdt deploy APP` after you change `storage.read`.
