# Concepts

This page explains how pdt organizes your code, chooses cloud services for each kind of app, and keeps your secrets and files safe.

## Projects, apps, and profiles

A **project** is a directory holding a top-level `pdt.yml` file. It sets shared platform defaults (`platform:`), project-wide alerts (`alerts:`), and contains one or more **apps** in subdirectories.

An **app** is a folder inside the project that pdt validates, builds, runs, and deploys on its own. Each app has its own `pdt.yml` plus either a `run.py`, one or more `.ps1` scripts (for PowerShell), or a `Dockerfile` (for a custom container or web app).

An app's **profile** (`app_profile` in the app's `pdt.yml`) tells pdt what kind of workload it is and which services to create on your cloud:

- **`job` (default):** A scheduled job that runs on a schedule (or on demand with `pdt run APP --deployed`) and exits when finished. Jobs run on AWS, Azure, Google Cloud, or Windows Task Scheduler.
- **`web`:** An HTTP server that sits behind the cloud platform's own sign-in gate: [Identity-Aware Proxy](https://cloud.google.com/iap/docs/concepts-overview) on Google Cloud Run, or [built-in authentication](https://learn.microsoft.com/en-us/azure/container-apps/authentication) on Azure Container Apps. Neither pdt nor your image runs sign-in code. See [Web apps](types-of-apps.md#web-apps) and [Who can sign in](settings.md#who-can-sign-in).

Every profile uses the same project layout, config merging, secret handling, and CLI lifecycle (`pdt validate`, `pdt run`, `pdt deploy`, `pdt logs`, `pdt health`, `pdt pause`, `pdt destroy`). See [Types of apps](types-of-apps.md) for the exact services each profile creates on each cloud.

## No pdt server: you own everything

There is no pdt server, control plane, or vendor-hosted database. Your code stays in your own git repository, your `.env` secrets stay on your computer and in your own cloud secret store, and every deployed resource lives in your own cloud account (or on your own Windows PC) tagged `managed-by=pdt`. `pdt destroy` removes everything pdt created for an app, keeping only its stored files until you run `pdt storage APP destroy`.

## From local run to deployed app

1. **Configure:** Put project-wide defaults in the root `pdt.yml` and app-specific overrides in `<app>/pdt.yml`. Keep secrets in `.env` (never committed).
2. **Validate:** `pdt validate` checks YAML keys, scans Python (`os.environ`) and PowerShell (`$env:`) code for required env vars, and verifies email and alert settings without touching any cloud.
3. **Run locally:** `pdt run APP` runs the app on your machine using the same config, `.env` values, and local storage folder (`.pdt/storage/<app>/`). A job runs once and prints its logs. A web app serves on `http://127.0.0.1:<port>/` and opens your browser.
4. **Plan and deploy:** `pdt deploy APP --plan` previews every cloud resource action and a monthly cost estimate without changing anything. `pdt deploy APP` builds the container image (locally with Docker if running, otherwise with the cloud's native builder), uploads secrets, and reconciles the cloud resources (or registers a Windows Scheduled Task when `platform.provider: windows`).
5. **Operate:** Check status and history with `pdt health`, `pdt runs`, `pdt logs`, `pdt storage`, `pdt secrets`, and `pdt gui`, or send Slack and Teams alerts with `pdt alerts setup`.

## How storage, state, and secrets stay separated

| Concern | Where it lives | Lifecycle |
| --- | --- | --- |
| **Secrets** | `.env` locally (or CI variables), synced to your cloud's secret store on `pdt deploy` or `pdt secrets APP save`. | Never baked into container images or committed to git. Removed by `pdt destroy`. |
| **Storage** | One persistent folder per app (S3, Azure Blob Storage, Google Cloud Storage, `%ProgramData%\pdt\<app>\storage` on Windows, or `.pdt/storage/<app>/` locally). | Survives `pdt destroy` and redeploys. Deleted only by `pdt storage APP destroy`. |
| **State locking** | `state/` inside the app's storage folder, managed by `storage.sync()` in Python or `$env:PDT_STATE_DIR` in PowerShell. | Locked during a run so two runs of the same job never overwrite each other's state. |
| **Cross-app reads** | Declared with `storage: read: [other-app]` in the reading app's `pdt.yml`. | Always read-only, so one app cannot modify or delete another app's files. |

## Next steps

- See which services each profile creates: [Types of apps](types-of-apps.md)
- Create a project and add your first app: [Projects and apps](projects.md)
- Write a Python, PowerShell, or web app: [Writing your own app](writing-apps.md)
