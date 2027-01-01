# Choosing where apps run

Set `platform:` in the project's `pdt.yml` for every app, or in an app's own `pdt.yml` for one app. An app's own file wins. `timezone` may live under `platform:` as the default for every scheduled job, and a job's own `timezone` overrides it.

Scheduled jobs (`app_profile: job`, the default) run on AWS, Azure, Google Cloud, or Windows Task Scheduler. Web apps (`app_profile: web`) run on Google Cloud Run or Azure Container Apps. See [Web apps](types-of-apps.md#web-apps) and [Who can sign in](settings.md#who-can-sign-in).

A deploy to AWS, Azure, or Google Cloud builds each app's image in one of two places, and it says which place and why:

- When `docker info` answers, Docker on your computer builds the image and uploads it to the cloud's image registry.
- When Docker is not installed or not running, the cloud builds the image: ACR Tasks on Azure, Cloud Build on Google Cloud, and CodeBuild on AWS. The deploy uploads the app folder and `pdt.yml`, without `.env` and the other secret files, and the cloud builder builds them with the same Dockerfile, the same base image, and the same CPU type as a build on your computer.

When a build fails, the deploy shows the error and stops.

Set `docker-build` to choose the place yourself. Put it at the top level of the project's `pdt.yml` for every app, or at the top level of an app's own `pdt.yml` (or its `apps:` entry) for one app. The app's value wins.

```yaml
docker-build: auto   # Docker on this computer when it answers, else the cloud (the default)
# docker-build: local  # Docker on this computer only; the deploy stops when Docker is not running
# docker-build: cloud  # the cloud only
```

## Azure

```yaml
platform:
  provider: azure
  subscription: 00000000-0000-0000-0000-000000000000
  region: eastus
  resource_group: pdt
  # Optional. An environment you already own, as <resource-group>/<name>.
  # environment: my-group/my-environment
```

`subscription` is optional. When it is missing or wrong, the deploy asks you to choose one.

By default, every pdt project in a subscription shares one Container Apps environment per region, `pdt-<region>` in the resource group `pdt-shared`, because Azure caps the number of environments per subscription. Destroying the last job or web app in that environment removes it, and removes `pdt-shared` once no environments remain. Set `platform.environment` to use an environment you already own. pdt never creates, changes, or deletes it.

### Azure environment trust boundary

Microsoft treats the [Container Apps environment](https://learn.microsoft.com/en-us/azure/container-apps/environment) as the security boundary, not the individual app. As Microsoft explains in [Considerations for using Azure Container Apps in a multitenant solution](https://learn.microsoft.com/en-us/azure/architecture/guide/multitenant/service/container-apps), every app and job in the same environment shares one virtual network with no network isolation between containers.

In practice, that means any container running inside `pdt-shared` can connect directly to a web app's container port on its pod IP, skipping [built-in authentication](https://learn.microsoft.com/en-us/azure/container-apps/authentication) and sending forged `X-MS-CLIENT-PRINCIPAL` headers. External visitors on the internet cannot reach pod IPs.

Sharing `pdt-shared` is fine when you trust every pdt job and web app in the subscription. If you run untrusted workloads or need hard network isolation for a web app, create a separate Container Apps environment and point the app at it with `platform.environment: <resource-group>/<name>`.

### The Azure roles you need

The account you sign in with needs three roles on the subscription: **Contributor**, **Role Based Access Control Administrator**, and **Locks Contributor**. Contributor lets deploy create the resource group, Key Vault, container registry, and job. Role Based Access Control Administrator lets deploy grant the job's identity read access to the Key Vault secret and the container registry, and grant you write access to the secret; Locks Contributor lets deploy put a delete lock on the shared Container Apps environment and the container registry, so destroying another app cannot delete them while this app uses them. Contributor alone can neither grant a role nor create a lock. Owner also works, as one role instead of three, but it grants more than pdt needs. To see which roles you hold, print your sign-in address, then list your role assignments with it:

```
pdt az ad signed-in-user show --query userPrincipalName --output tsv
pdt az role assignment list --assignee <address it printed> --scope /subscriptions/<your subscription id> --include-inherited --include-groups --output table
```

An empty list — or the list command itself failing with the AuthorizationFailed error below — means your account holds no role on the subscription at all.

### If Azure says AuthorizationFailed

```
(AuthorizationFailed) The client '...' with object id '...' does not have authorization to perform action '...' over scope '/subscriptions/...' or the scope is invalid.
```

The action named in the error says which role is missing. `Microsoft.Authorization/roleAssignments/write` or `Microsoft.Authorization/roleAssignments/delete` means your account can create resources but cannot grant roles: add Role Based Access Control Administrator. `Microsoft.Authorization/locks/write` or `Microsoft.Authorization/locks/delete` means your account cannot lock resources: add Locks Contributor. Any other action means your account holds no role on the subscription: add Contributor, Role Based Access Control Administrator, and Locks Contributor. Being an admin in Microsoft 365 or Entra ID does not count: Azure resource roles are granted separately, per subscription. Pick the line that matches you:

- **Someone else administers Azure.** Ask them to grant the roles on the subscription: portal.azure.com → Subscriptions → the subscription → Access control (IAM) → Add → Add role assignment → the role (Contributor and Role Based Access Control Administrator are on the *Privileged administrator roles* tab, Locks Contributor on the *Job function roles* tab) → select your account, once per role. If the wizard shows an *Assignment type* step, they must pick **Active** and **Permanent** — the default, Eligible, only lets you borrow the role for a few hours at a time, and deploys start failing again when it lapses. The step only appears on subscriptions that use Privileged Identity Management.
- **You are the tenant's Global Administrator and still get this error.** This happens when someone else created the subscription, so nobody ever granted your account a role on it. Give yourself temporary rights: portal.azure.com → Microsoft Entra ID → Properties → switch "Access management for Azure resources" to **Yes** → Save. Then run `pdt login <app>` to sign in fresh (the elevation is invisible to the session you already had), grant yourself the roles exactly as in the line above, and switch the toggle back to **No**.

After the roles are granted, run `pdt login <app>` once so you sign in fresh, then run your deploy again. A new role can take a minute or two to start working; pdt retries for you during a deploy.

## AWS

```yaml
platform:
  provider: aws
  region: us-east-1
  # Written for you on the first deploy, from your credentials.
  account: "123456789012"
  # Optional. Which profile in ~/.aws to use. Written for you if pdt has to ask.
  profile: work
```

`profile` is optional. When it is missing, pdt uses `AWS_PROFILE`, or the only profile on your computer. When there are several and none is chosen, or the one in the file is not on this computer, the deploy lists them and asks you to choose, then writes your answer here.

## Google Cloud

```yaml
platform:
  provider: google-cloud
  region: us-central1
  project: my-starter-project
```

`project` is optional. When it is missing or wrong, the deploy lists your projects and asks you to choose one, then writes your answer here.

## Bringing your own Dockerfile

Every cloud provider runs an app as a container (see [Types of apps](types-of-apps.md)). The deploy builds an image for each app from a generated Dockerfile. It installs the script-header dependencies of `run.py` with `uv sync --script`, then copies the app folder and `pdt.yml` into `/workspace`, and runs `run.py` as the entrypoint. The install uses only the script header, so a deploy after a code or config change reuses the installed dependencies.

Put a `Dockerfile` in the app folder to build the image your own way, for example to add system packages or to install a heavy tool at build time instead of on every run. The build context is the same as the generated one: the app folder under its own name, next to `pdt.yml`. Start from the generated file:

```dockerfile
FROM ghcr.io/astral-sh/uv:python3.13-trixie-slim@sha256:c6596cb2d83b5631eadfed47fc0e764ff04410627982464a773739d93a8a23a6
RUN pip uninstall -y --root-user-action=ignore pip
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
COPY . /workspace
WORKDIR /workspace/my-app
ENV PDT_PROJECT=/workspace NO_COLOR=1 DBT_USE_COLORS=false
RUN uv sync --script run.py && rm -rf "$(uv python dir)"/*/lib/python*/site-packages/pip*
ENTRYPOINT ["sh", "-c", "uv run --script run.py; code=$?; echo \"pdt: exit $code\"; exit $code"]
```

A `.dockerignore` in the app folder keeps files out of the image. Write its patterns relative to the app folder (`.meltano`, `output`, `*.csv`); pdt moves them to the root of the build context for you. `.env` and the other secret files never reach the context, with or without a `.dockerignore`.

The `ENTRYPOINT` ends each run's output with the line `pdt: exit N`, which `pdt runs` reads for the run's exit code. Keep that line when you change the rest of the file.

A `RUN --mount=type=ssh` step in your own `Dockerfile` can install a private git dependency with your computer's SSH agent. Only a build with Docker on your computer has the agent, so a deploy that would build such an app in the cloud stops and names the step.

The Windows provider never builds an image, so `pdt validate` reports a Dockerfile in an app that uses it.

## Meltano apps

A Meltano app is a pdt job that pulls data from other systems, combines or compares it, and can load the result into another system. [Meltano](https://docs.meltano.com/) runs the steps, and pdt starts it, gives it the env vars, and keeps its files between runs. Start one with `pdt new my-sync --from starter-integration`. The [starter](../src/pdt/examples/starter-integration/) runs as it is, with a CSV file and a local file in place of the two systems, so you replace its connectors and its dbt model and keep the rest. A Meltano project made for another setup needs the same parts before it runs in pdt:

```text
my-sync/
  run.py                 starts Meltano
  pdt.yml                schedule, env vars, and config
  meltano.yml            the connectors, their versions, and the jobs
  extract/tap-example/   reads a system
  load/target-example/   writes to a system, when the app does that
  transform/             the dbt project, with profile/profiles.yml
  Dockerfile             for a cloud provider
```

The data goes from the taps into one [DuckDB](https://duckdb.org/) file, dbt joins and compares it there, and a target writes the result where it has to go. An app that only reports leaves out that last target and reads the result from the DuckDB file.

- **The app folder is a complete Meltano project.** `meltano run` works in the folder without pdt.
- **The source of the taps and targets is in the app folder.** Look for an existing connector in the project, then on [Meltano Hub](https://hub.meltano.com), and check that it covers the records you need. Copy its source into `extract/` or `load/` with its license, or write a small one there with the [Meltano Singer SDK](https://sdk.meltano.com). Then you can read and fix it, and every run installs the same code. A connector you will not change can be a pinned release from PyPI instead (`pip_url: target-jsonl==0.1.4`). A connector needs `namespace`, `executable`, and `capabilities` in `meltano.yml`; without `state` in `capabilities`, Meltano gives it no bookmark.
- **The versions around DuckDB belong together.** `target-duckdb`, `tap-duckdb`, and dbt open the same file, and some other combinations do not install or run. The versions in the starter's `meltano.yml` and `run.py` work together, so use them in an existing project too. Keep the `sqlalchemy` pin of `tap-duckdb`: with SQLAlchemy 2.0.55 or newer it fails with `Type with name REGCLASS does not exist`. Test the whole app again when you change a version.
- **dbt stores what another job reads as a table.** Set `+materialized: table` for those models. `tap-duckdb` skips a view, and the run still succeeds with no rows.
- **`run.py` only starts Meltano.** Its script header pins `pdt-cli` and `meltano`. It checks the env vars, starts `meltano run <jobs>` in the app folder, and gives Meltano's exit code back. With `--install-only` it runs `meltano install` and stops. Keep each API call in a tap or a target, and each rule in the transform, not in `run.py`.
- **A cloud app has a `Dockerfile` that installs the plugins when the image builds.** Start from the generated file in [Bringing your own Dockerfile](#bringing-your-own-dockerfile), copy `run.py` from the app folder in place of `.pdt-script`, and add one line after `COPY . /workspace`:

  ```dockerfile
  RUN uv run --script run.py --install-only
  ```

  Without this line the app still runs, because `meltano run` installs a plugin that is missing, but a cloud run starts from the image, so it installs every plugin again in each run. Keep the user, the `lifecycle.py` lines, and the `ENTRYPOINT` of the generated file, and compare the file with the generated one after `pdt upgrade`. An app on the Windows provider needs no `Dockerfile`; its first run installs the plugins.

  The DuckDB connectors install from GitHub, so the image also needs `git`. Add this line before `USER pdt`:

  ```dockerfile
  RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
  ```

  The starter's `Dockerfile` has both lines.
- **Bookmarks and other files between runs go in `state/`.** Pull `state/` with `pdt.utils.storage` before Meltano starts (see [Keeping files between runs](storage.md)), and push it back after the run. `state/` holds two databases. The DuckDB file has the app's data; give its path to the plugins as `DUCKDB_PATH`. Meltano also has a database of its own, in SQLite, for the bookmarks. It is in `.meltano/` by default, which a cloud run does not keep, so set `MELTANO_DATABASE_URI` to `"sqlite:///" + (state_dir / "meltano.db").as_posix()`. A `file://` folder in `MELTANO_STATE_BACKEND_URI` fails on Windows. Push after a failed run too, so the bookmarks of the jobs that succeeded stay and the state lock is released.
- **A run with no `PDT_STEPS` changes nothing outside pdt.** `PDT_STEPS` names the Meltano jobs to run, for example `extract transform load`. With no `PDT_STEPS`, `run.py` runs each job that only reads (`extract`, `transform`) on a copy of `state/`, does not run a job that writes to another system (`load`), and does not push `state/` back. So `pdt run <name>` on your computer is a test run by default. List `PDT_STEPS` under `env: optional:` in the app's `pdt.yml`, leave it out of `.env`, and give the deployed job its value with `pdt secrets <name> set PDT_STEPS`. An app that only reads, and writes only to its own data store, has no job to leave out and needs no `PDT_STEPS`.

### Testing a Meltano app

A full run calls every system again, so test each part alone first. In the app folder:

```bash
uvx --env-file ../.env --python 3.13 meltano==4.4.1 invoke tap-example
DUCKDB_PATH=<state>/data.duckdb uvx --env-file ../.env --python 3.13 meltano==4.4.1 invoke dbt:build
```

The first command prints the records of one tap. The second one builds the dbt models from the data of an earlier run: `<state>` is the folder that `pdt run` prints as `state=`. To try a rule on cases the real data does not have, build it on a small DuckDB file with rows you wrote.

When each part gives the right result, use `pdt run my-sync` for the whole app. Start one run at a time in an app folder, because on Windows two runs lock each other's files.

## Windows Task Scheduler

```yaml
platform:
  provider: windows

apps:
  - name: my-report
    schedule: daily
```

The Windows provider runs each job on the PC's local time. It needs no `timezone`, and ignores one that is set.

The job runs as the SYSTEM account.

Each run writes one event to the Windows Application log, source `pdt`: event 1000 when it succeeds, event 1001 when it fails.

Windows accepts these schedules:

- `hourly`, `daily`, `weekly`, `monthly`, and `yearly`
- `*/N * * * *` minute intervals where `N` divides 60
- one fixed time daily
- one fixed time on selected weekdays
- one fixed time on selected days of selected months

Other cron forms are rejected, because they do not translate to Windows Task Scheduler.

Each app keeps its run data in `%ProgramData%\pdt\<app>\`. The task writes one log file per run to the `logs\` folder in it, named by the run's UTC start time, and `pdt runs <app>` and `pdt logs <app>` read those files. The app's own files (see [Keeping files between runs](storage.md)) live in the `storage\` folder next to it. Deploy creates the folder and gives the SYSTEM account full control and you modify rights, so `pdt storage <app> destroy` works without an administrator. `pdt destroy <app>` removes the task and the `logs\` folder and keeps `storage\`. A run is stopped after 30 minutes, the same limit as the cloud providers, and a run that is still going when the next one is due is left alone; the new start is skipped.
