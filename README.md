# pdt - process deploy tool

**Turn any script into a scheduled job or web app in your cloud.**

pdt builds, runs, and deploys scheduled jobs and web apps to AWS, Azure, Google Cloud, or Windows Task Scheduler. It gives every app the same [primitives](#primitives), chosen from years of deploying apps for businesses on each cloud. There are no servers to manage, nothing extra to install, and everything pdt creates lives in your own account.

![What pdt does: your project folder goes through pdt deploy to a schedule on AWS, GCP, Azure, or Task Scheduler, and pdt runs, logs, health, and gui read the results back.](docs/what-is-pdt.svg)

## Key features

1. **Bring your scripts** - Drop in your PowerShell or Python files, or a web app with its own `Dockerfile`. pdt finds what they need and runs them.
2. **One command to deploy** - No cloud skills needed. `pdt deploy` installs the tools it needs and opens the sign-in page for you.
3. **Any cloud** - Move a job between AWS, Azure, Google Cloud, and Windows by changing one line, or deploy a web app behind Google sign-in on Google Cloud or Microsoft sign-in on Azure.
4. **Know the cost first** - See the exact resource plan and a monthly cost estimate before anything changes.
5. **Know when it breaks** - Health checks, logs, a local browser dashboard, and alerts to Slack, Teams, or email.

## Primitives

Every app gets the same building blocks for its [app profile](docs/types-of-apps.md). pdt picks the service on each cloud for you.

### Scheduled jobs (`app_profile: job`, default)

| | AWS | Azure | Google Cloud | Windows |
| --- | --- | --- | --- | --- |
| **Compute** | AWS Batch (Fargate) | Container Apps Jobs | Cloud Run Jobs | Task Scheduler |
| **Schedule** | EventBridge Scheduler | Container Apps Jobs | Cloud Scheduler | Task Scheduler |
| **Secrets** | Secrets Manager | Key Vault | Secret Manager | `.env` file, read at each run |
| **Storage** (app files and state) | S3 | Blob Storage | Cloud Storage | `%ProgramData%\pdt` |
| **Logs** | CloudWatch Logs | Log Analytics | Cloud Logging | Log files |
| **Alerts** | Slack, Teams, email | Slack, Teams, email | Slack, Teams, email | Slack, Teams, email |

Web apps (`app_profile: web`) run on Google Cloud Run with [Identity-Aware Proxy](https://cloud.google.com/iap/docs/concepts-overview) or on Azure Container Apps with [built-in authentication](https://learn.microsoft.com/en-us/azure/container-apps/authentication). Neither pdt nor your image runs sign-in code. See [Web apps](docs/types-of-apps.md#web-apps) and [Who can sign in](docs/settings.md#who-can-sign-in).

### Practices

1. **One folder per app** - Each app is built, deployed, and destroyed on its own.
2. **Run it locally first** - `pdt run` runs the app the same way the cloud does, with the same config and storage.
3. **You own everything** - Your apps live in your own git repo and run in your own cloud account. There is no pdt server.
4. **Secrets stay secret** - Kept in `.env` on your computer and in the cloud's secret store, never in git or the image.
5. **Nothing left behind** - Everything pdt creates is tagged `managed-by=pdt`, and `pdt destroy` removes all of it.
6. **Cheapest by default** - Jobs run only when scheduled, and web apps scale to zero by default, on the lowest-cost option that works (for example arm64 on AWS).
7. **One run at a time** - A job's saved state is locked during a run, so two runs never overwrite each other.

## Quick start

### Windows

Download and run the [pdt installer](https://github.com/AutoIDM/pdt/releases/latest/download/pdt-windows-x64.msi).

Or install pdt with winget, then open a new terminal:

```powershell
winget install AutoIDM.pdt
```

Or paste this line into PowerShell or Command Prompt. It installs [uv](https://docs.astral.sh/uv/) if you do not have it, then installs pdt:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://github.com/AutoIDM/pdt/releases/latest/download/install.ps1 | iex"
```

### macOS / Linux

Paste this line into a terminal. It installs [uv](https://docs.astral.sh/uv/) if you do not have it, then installs pdt. To update pdt later, run `pdt upgrade`, or paste this line again.

```bash
curl -LsSf https://github.com/AutoIDM/pdt/releases/latest/download/install.sh | sh
```

Without `curl`, use `wget -qO- https://github.com/AutoIDM/pdt/releases/latest/download/install.sh | sh`. To verify a release file before running it, see [Check a download](docs/install.md#check-a-download).

### With uv

If you already have [uv](https://docs.astral.sh/uv/), on any system:

```bash
uv tool install pdt-cli
uv tool update-shell
```

For other install options, updating, and uninstalling, see [More ways to install](docs/install.md).

### Deploy your first app

```bash
pdt init jobs
cd jobs
pdt new hello-powershell --from powershell-hello-world
cd hello-powershell
pdt run
pdt deploy
pdt logs
```

### Deploy your own script

1. Create the app with `pdt new your-powershell-job --from powershell-hello-world`.
2. Replace `hello.ps1` in the `your-powershell-job` folder with your own `.ps1` script.
3. Test the app locally with `pdt run your-powershell-job`.
4. Deploy it with `pdt deploy your-powershell-job`.

See [every command](docs/commands.md).

### Example deployment

A first deploy of the `hello-world-example` app to Azure, followed by `pdt logs`, `pdt health`, and `pdt run --deployed`:

![pdt deploy hello-world-example: the plan, the monthly cost estimate, the build, and the first run's log, followed by pdt logs, pdt health, and pdt run --deployed.](docs/example-deploy.svg)

See [the same output as text](docs/example-deploy.md).

## The bundled examples

Run `pdt examples` to list them, then `pdt new <name> --from <example>` to copy one into your project.

| Example | Runtime | What it does |
| --- | --- | --- |
| `hello-world` | Python job | Logs "Hello world." `pdt init` adds a copy of this to every new empty project. |
| `powershell-hello-world` | PowerShell job | Runs `hello.ps1` to log "Hello, world!". Used in the [Quick start](#quick-start). Replace `hello.ps1` with your own `.ps1` files. |
| `powershell-report` | PowerShell job | Writes a small CSV report with `Export-Csv` and saves it to app storage. |
| `azure-license-waste` | PowerShell job | Finds unused Microsoft 365 licenses (disabled accounts, accounts inactive 90+ days, unassigned seats) and saves a `LicenseWaste-<date>.xlsx` workbook with monthly and annual cost summaries. |
| `intune-export` | PowerShell job | Exports a tenant's Intune configuration weekly with [IntuneManagement](https://github.com/Micke-K/IntuneManagement) v4 and saves `IntuneExport-<date>.zip` to storage. Unzip it and point IntuneManagement at the company folder inside to import. |
| `impossible-travel-report` | Python job | Inspects recent Entra ID sign-ins and emails when one account signs in from two distant locations too quickly (for example Dallas then Paris an hour later). Configure thresholds and recipients in its `pdt.yml` and `env.template`. |
| `monday-orphaned-account-report` | Python job | Reports active Monday users whose email address does not match the `userPrincipalName` of an active Entra ID user. |
| `web-hello` | Python web app | A web app (`app_profile: web`) that greets the signed-in visitor. |

## Support

[AutoIDM](https://www.autoidm.com/service?utm_source=pdt_readme&utm_medium=referral&utm_campaign=pdt) makes pdt. Questions, issues, or ideas? Reach us through:

1. [Discord](https://autoidm.com/discord)
2. [GitHub Issues](https://github.com/AutoIDM/pdt/issues)

## Documentation

### Start here

- [Concepts](docs/concepts.md): how projects, apps, profiles, secrets, and storage fit together
- [Types of apps](docs/types-of-apps.md): scheduled jobs and web apps, and the services pdt picks for each profile on each cloud
- [More ways to install](docs/install.md): other installs, release verification, and how to update or remove pdt
- [Projects and apps](docs/projects.md): set up a project, add an app, move providers, and where pdt keeps its files
- [Example deployment](docs/example-deploy.md): text transcript of a full `pdt deploy`, `pdt logs`, `pdt health`, and `pdt run --deployed`

### Build and operate

- [Writing your own app](docs/writing-apps.md): Python apps, PowerShell apps, web apps, logging, and built-in `pdt.utils` helpers
- [Choosing where apps run](docs/platforms.md): AWS, Azure, Google Cloud, Windows Task Scheduler, cloud builds, and custom Dockerfiles
- [Deploying and operating](docs/deploy.md): plan, deploy, run, pause, secrets, destroy, CI, and troubleshooting
- [Keeping files between runs](docs/storage.md): app storage, locked state sync, querying files with DuckDB, and reading another app's files
- [Alerts](docs/alerts.md): send deploy and run notifications to Slack or Microsoft Teams
- [Sending email](docs/email.md): send mail from an app over SMTP, Microsoft Graph, SES, or Resend
- [The dashboard](docs/dashboard.md): `pdt gui`, the local browser view of every app's runs, logs, files, and SQL workbench

### Reference and AI agents

- [Commands](docs/commands.md): every `pdt` command, its flags, exit codes, and `--json` output
- [Settings](docs/settings.md): every key in the project and app `pdt.yml` files, every env var, precedence rules, and `.pdt/` files
- [Using pdt with AI agents](docs/agents.md): safe non-interactive workflow, JSON schemas, guardrails, and project `AGENTS.md` (see also [llms.txt](llms.txt))
