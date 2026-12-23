# Projects and apps

## Set up a project

A project is a folder holding `pdt.yml`. Each app is a folder inside it that contains its own `pdt.yml` plus a `run.py`, the `.ps1` scripts of a PowerShell job, or a `Dockerfile` (for a web app). Every command except `init` finds the project by looking in the current folder, then each folder above it; a folder that holds an app's `pdt.yml` is skipped so the walk reaches the project root.

`config.yml` is the deprecated name of an app's `pdt.yml`. pdt still reads an app's `config.yml` when its folder has no `pdt.yml`. Rename the file to `pdt.yml`.

```
pdt init my-jobs
```

`pdt init` asks where the project should live, which cloud you want, and which region. It warns you if you are about to create a project somewhere unwise, such as your home folder. The folder name is optional: `pdt init` with no name uses the current folder, and `pdt init DIR` uses `DIR`, creating it if it is not there yet. Add `--yes` to take the defaults and answer nothing.

Region is the only place setting it asks for. Your AWS account, Azure subscription, and Google Cloud project all come from your credentials the first time you deploy, and pdt writes the answer into `pdt.yml` so every later deploy checks against it.

To move a project to another provider, run `pdt init` in the project and pick the new provider. If apps are deployed, `pdt init` lists them and asks which to move: all, some, or none. For each app you move, it runs `pdt destroy` where the app is deployed, then updates `pdt.yml` to deploy to the new provider. Stored data will not be deleted. Each app that stays gets its current place written into its own `pdt.yml`. An app whose own `pdt.yml` sets its provider does not move; edit that file to move it. Then run `pdt deploy <app>` for each app you moved.

pdt suggests the region nearest to you from your computer's time zone. If `pdt.yml` has no region when you first deploy, the deploy suggests one the same way, asks you to choose a region or type another, and saves your answer. With `--yes` it takes the suggestion and tells you which region it used.

Starting in an empty folder also gives you a working app called `hello-world`. Run it straight away:

```
cd my-jobs
pdt run hello-world
```

It writes one log line and nothing else. Edit `hello-world/run.py` to make it do real work, or delete the folder if you would rather start from one of the [bundled examples](../README.md#the-bundled-examples). A folder that already holds your own files gets no starter app.

## Add an app

```
pdt examples
pdt new my-report --from impossible-travel-report
```

`pdt new` copies one of the examples bundled with pdt into your project. Open `my-report/env.template`, copy the names you need into `.env`, then:

```
pdt validate
pdt run my-report
```

A project ends up looking like this:

```
my-jobs/
  pdt.yml           settings shared by every app
  .env              secrets, never committed
  my-report/
    run.py          the job
    pdt.yml         schedule, settings, and the env vars it needs
    env.template
```

## Where things live

| Item | Where |
| --- | --- |
| the `pdt` command and its code | the tool's own environment, from `uv tool install` |
| the example apps | inside the pdt package, copied out by `pdt new` |
| your apps, `pdt.yml`, `.env` | your project folder, under version control |
| the Google Cloud CLI pdt downloads | `~/.local/share/pdt/gcloud`, or `%LOCALAPPDATA%\pdt\gcloud` |
| the PowerShell 7 pdt downloads | `~/.local/share/pdt/pwsh`, or `%ProgramData%\pdt\pwsh` |
| the DuckDB files of the `pdt gui` SQL workbench | `~/.local/share/pdt/duckdb-wasm`, or `%LOCALAPPDATA%\pdt\duckdb-wasm` |
| the PowerShell modules `pdt run` downloads, and pdt's list of module names | `powershell-modules` and `psgallery.json` in `~/.local/share/pdt`, or in `%LOCALAPPDATA%\pdt` |
| the prices and exchange rates of a cost estimate, for 72 hours | `~/.local/share/pdt/prices`, or `%LOCALAPPDATA%\pdt\prices` |
| what `pdt completion` installs | a script in `~/.local/share/pdt` or `%LOCALAPPDATA%\pdt` and a line in your shell's startup file, or for fish `~/.config/fish/completions/pdt.fish` |
| the pdt that the Windows installer sets up | `%LOCALAPPDATA%\AutoIDM\pdt` |
| where this computer deployed each app | `.pdt/state` in your project folder |
| the files of a local `pdt run` | `.pdt/storage/<app>` in your project folder, and `.pdt/runs` in the folder of an app that calls `storage.sync()` |
| the app names that tab completion offers | `.pdt/apps` in your project folder |
| what `pdt gui` fetched, and the files that run it | `.pdt/gui.sqlite3` and the other `.pdt/gui.*` files in your project folder |
| a Windows scheduled task's run logs and files | `%ProgramData%\pdt\<app>\logs` and `%ProgramData%\pdt\<app>\storage` |
| the log of each local `pdt run`, for 30 days | `~/.local/state/pdt/logs/<project>-<code>/<app>`, or `%LOCALAPPDATA%\pdt\logs\<project>-<code>\<app>` |
| cloud sign-in state | `~/.aws`, `~/.azure`, and `~/.config/gcloud`, as usual |

If someone deletes one of these files, pdt works with what is left:

| What is missing | What happens |
| --- | --- |
| a local run log | `pdt runs APP --include-local` no longer lists that run |
| part of a local run log | the run stays in the list; with no exit line at its end it shows as `failed` |
| a cloud log | the run stays in the list, and `pdt logs` has no lines for it |
| `.pdt/state` | pdt asks the cloud whether each app is deployed. It no longer knows about an app deployed to a place other than the one in `pdt.yml`, so it does not warn you about that one or remove it |
| a download or a price file | pdt gets it again when it needs it. If only part of a download is gone, delete its whole folder |
| `.pdt/storage/<app>` | the files and saved state of the local runs are gone; the deployed app keeps its own |

Set `PDT_PROJECT` to name the project folder directly, instead of letting pdt search upward. Deployed jobs get it set for them.
