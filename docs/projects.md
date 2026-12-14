# Projects and apps

## Set up a project

A project is a folder holding a root `pdt.yml`. Each app is a folder inside it that holds its own `pdt.yml` plus a `run.py`, the `.ps1` scripts of a PowerShell job, or a `Dockerfile` (for a custom container or web app). Every command except `pdt init` finds the project by walking up from the current folder, skipping any app folder's `pdt.yml` until it reaches the project root.

`config.yml` is the deprecated name of an app's `pdt.yml`. pdt still reads `config.yml` when an app folder has no `pdt.yml`, so rename old files to `pdt.yml`.

```bash
pdt init my-jobs
```

`pdt init` asks where to create the project, which cloud provider to use, and which region to deploy to. It warns you if you point it at an unsuitable location such as your home folder. The folder argument is optional: `pdt init` with no name uses the current folder, and `pdt init DIR` creates `DIR` if it does not exist yet. Add `--yes` to accept all defaults without prompts.

Region is the only location setting `pdt init` asks for. Your AWS account, Azure subscription, and Google Cloud project come from your cloud sign-in on the first deploy, and pdt saves them into `pdt.yml` so future deploys verify they are targeting the same account.

pdt suggests the nearest cloud region from your computer's time zone. If `pdt.yml` has no region when you first deploy, `pdt deploy` suggests one the same way, lets you confirm or enter another, and saves your answer. With `--yes`, it uses the suggestion and prints which region it chose.

Starting in an empty folder also creates a working `hello-world` app so you can verify your setup right away:

```bash
cd my-jobs
pdt run hello-world
```

`hello-world` logs one line and exits. Edit `hello-world/run.py` to build your own job, or delete the folder and copy one of the [bundled examples](../README.md#the-bundled-examples). Initializing a folder that already holds files skips the starter app.

## Move a project to another provider

To switch a project to a different cloud provider, run `pdt init` inside the project folder and pick the new provider.

If any apps are currently deployed, `pdt init` lists them and asks whether to move all, some, or none:

- For each app you move, pdt runs `pdt destroy` at its old cloud location (stored data stays intact), then updates the project's `pdt.yml` to the new provider. Run `pdt deploy <app>` afterwards to deploy each moved app to the new provider.
- Each app you leave behind gets its current provider written into its own `pdt.yml` so it stays put.
- An app whose own `pdt.yml` already sets `platform.provider` is not moved by `pdt init`. Edit that app's `pdt.yml` directly to move it.

## Add an app

```bash
pdt examples
pdt new my-report --from impossible-travel-report
```

`pdt new` copies one of the bundled examples into a new folder inside your project. Open `my-report/env.template`, copy the secret names you need into `.env`, then validate and run locally:

```bash
pdt validate
pdt run my-report
```

A typical project looks like this:

```text
my-jobs/
  pdt.yml           settings shared by every app
  .env              secrets, never committed
  .pdt/state        record of deployed apps (managed by pdt)
  my-report/
    run.py          the job
    pdt.yml         schedule, settings, and env vars for this app
    env.template    list of env vars to copy into .env
```

## Where things live

| Item | Location |
| --- | --- |
| The `pdt` command and its code | The tool's own environment (from `uv tool install`, MSI, or winget) |
| Bundled example apps | Inside the pdt package, copied into your project by `pdt new` |
| Your apps, `pdt.yml`, and `.env` | Your project folder (`.env` is gitignored) |
| Google Cloud CLI downloaded by pdt | `~/.local/share/pdt/gcloud`, or `%LOCALAPPDATA%\pdt\gcloud` |
| PowerShell 7 downloaded by pdt | `~/.local/share/pdt/pwsh`, or `%ProgramData%\pdt\pwsh` |
| PowerShell modules for local `pdt run` | `~/.local/share/pdt/powershell-modules`, or `%LOCALAPPDATA%\pdt\powershell-modules` |
| DuckDB-WASM files for `pdt gui` | `~/.local/share/pdt/duckdb-wasm`, or `%LOCALAPPDATA%\pdt\duckdb-wasm` |
| Dashboard cache fetched by `pdt gui` | `.pdt/gui.sqlite3` inside your project folder |
| Windows Task Scheduler logs and storage | `%ProgramData%\pdt\<app>\logs` and `%ProgramData%\pdt\<app>\storage` |
| Cloud sign-in credentials | `~/.aws`, `~/.azure`, and `~/.config/gcloud`, as usual |

Set `PDT_PROJECT` to point pdt at a specific project folder instead of searching upward. Deployed jobs set `PDT_PROJECT` automatically.
