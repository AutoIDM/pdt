# Choosing where apps run

Set `platform:` in the project's `pdt.yml` to apply to every app, or in an app's own `pdt.yml` to override it for one app. An app's own file always wins. You can also set `timezone` under `platform:` as the default schedule time zone for every scheduled job, and override it per job.

Scheduled jobs (`app_profile: job`, the default) run on AWS, Azure, Google Cloud, or Windows Task Scheduler. Web apps (`app_profile: web`) run on Google Cloud Run or Azure Container Apps. See [Web apps](types-of-apps.md#web-apps) and [Who can sign in](settings.md#who-can-sign-in).

## Where container images are built (`docker-build`)

When deploying to AWS, Azure, or Google Cloud, pdt builds each app's container image either with Docker on your machine or with the cloud provider's native builder (ACR Tasks on Azure, Cloud Build on Google Cloud, or CodeBuild on AWS). Cloud builds upload only the app folder and `pdt.yml` (never `.env` or secret files) and use the exact same Dockerfile, base image, and CPU architecture as a local build.

Set `docker-build` at the top level of the project's `pdt.yml` or an app's `pdt.yml` (the app's setting wins):

| Value | Behavior |
| --- | --- |
| `auto` (default) | Uses local Docker when `docker info` responds, otherwise falls back to the cloud builder. |
| `local` | Uses local Docker only. Stops with an error if Docker is not running. |
| `cloud` | Always builds in the cloud, even if Docker is installed locally. |

If a build fails, `pdt deploy` prints the error and stops before changing any deployed service.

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

`subscription` is optional. If it is missing or does not match your sign-in, `pdt deploy` asks you to pick one and saves it.

By default, every pdt project in an Azure subscription shares one Container Apps environment per region (`pdt-<region>` in the resource group `pdt-shared`), because Azure caps how many environments a subscription can hold. Destroying the last job or web app in that environment removes it, and removes `pdt-shared` once no environments remain. Set `platform.environment` to deploy into an existing environment you manage yourself. pdt never creates, modifies, or deletes an environment you name there.

### Azure environment trust boundary

Microsoft treats the [Container Apps environment](https://learn.microsoft.com/en-us/azure/container-apps/environment) as the security boundary, not the individual app. As Microsoft explains in [Considerations for using Azure Container Apps in a multitenant solution](https://learn.microsoft.com/en-us/azure/architecture/guide/multitenant/service/container-apps), every app and job in the same environment shares one virtual network with no network isolation between containers.

In practice, that means any container running inside `pdt-shared` can connect directly to a web app's container port on its pod IP, skipping [built-in authentication](https://learn.microsoft.com/en-us/azure/container-apps/authentication) and sending forged `X-MS-CLIENT-PRINCIPAL` headers. External visitors on the internet cannot reach pod IPs.

Sharing `pdt-shared` is fine when you trust every pdt job and web app in the subscription. If you run untrusted workloads or need hard network isolation for a web app, create a separate Container Apps environment and point the app at it with `platform.environment: <resource-group>/<name>`.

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

`profile` is optional. When omitted, pdt uses `AWS_PROFILE` or the only profile configured on your machine. If multiple profiles exist and none is selected (or the named profile is missing locally), `pdt deploy` lists them, asks you to choose, and saves your choice.

## Google Cloud

```yaml
platform:
  provider: google-cloud
  region: us-central1
  project: my-starter-project
```

`project` is optional. When missing or invalid, `pdt deploy` lists your accessible projects, asks you to choose one, and saves it.

## Bringing your own Dockerfile

Every cloud provider runs your app as a container (see [Types of apps](types-of-apps.md)). By default, `pdt deploy` generates a Dockerfile that installs `run.py`'s script-header dependencies with `uv sync --script`, copies the app folder and `pdt.yml` into `/workspace`, and runs `run.py` as the entrypoint. Because dependencies install from the script header alone, code or config edits reuse the cached dependency layer.

Drop a `Dockerfile` into your app folder when you need system packages, non-Python runtimes, or heavy tools baked into the image at build time. The build context contains the app folder under its own name next to `pdt.yml`. Use the generated Dockerfile as a starting point:

```dockerfile
FROM ghcr.io/astral-sh/uv:python3.13-trixie-slim@sha256:803d2b80b6913e562837d69f037f39bfea80f51ef3f0dd0d8fdffbd95688fd6d
RUN pip uninstall -y --root-user-action=ignore pip
COPY . /workspace
WORKDIR /workspace/my-app
ENV PDT_PROJECT=/workspace NO_COLOR=1 DBT_USE_COLORS=false
RUN uv sync --script run.py && rm -rf "$(uv python dir)"/*/lib/python*/site-packages/pip*
ENTRYPOINT ["sh", "-c", "uv run --script run.py; code=$?; echo \"pdt: exit $code\"; exit $code"]
```

Keep these details in mind when customizing a `Dockerfile`:

- **Keep the exit marker:** The `ENTRYPOINT` prints `pdt: exit N` at the end of every run so `pdt runs` can record the exit code. Keep that line when editing `ENTRYPOINT`.
- **Exclude build clutter with `.dockerignore`:** Write patterns relative to the app folder (such as `.meltano`, `output`, or `*.csv`). pdt rewrites them to the build context root automatically. `.env` and other secret files are always excluded whether or not you have a `.dockerignore`.
- **Private git dependencies require local Docker:** A `RUN --mount=type=ssh` step uses your local SSH agent, which cloud builders do not have. `pdt deploy` stops and names the step if it would otherwise use a cloud build.
- **Not supported on Windows:** The `windows` provider runs scripts directly rather than building containers, so `pdt validate` rejects a `Dockerfile` in a Windows app.

## Meltano apps

A Meltano app is a Python app whose `run.py` invokes [Meltano](https://docs.meltano.com/). Follow these conventions so local runs, cloud builds, and bookmarks work cleanly:

- **Make the app folder a self-contained Meltano project:** Keep `run.py`, `pdt.yml`, `meltano.yml`, and any unpublished taps or targets inside the app folder so `meltano run` works on its own without pdt.
- **Pin every connector:** Use an exact PyPI version (`pip_url: target-jsonl==0.1.4`) or a local editable path (`pip_url: -e ./extract/tap-example`). Local connectors must declare `namespace`, `executable`, and `capabilities` (including `state` if you need bookmarks) in `meltano.yml`. Avoid git URLs in `pip_url` unless your custom `Dockerfile` installs `git`.
- **Keep `run.py` thin:** Pin `pdt-cli` and `meltano` in the script header. Have `run.py` validate env vars, run `meltano run <jobs>` in the app folder, and return Meltano's exit code. Support `--install-only` to run `meltano install` and exit. Keep API calls in taps/targets and business logic in transforms.
- **Pre-install Meltano plugins in a `Dockerfile` for cloud deploys:** Start from the generated Dockerfile in [Bringing your own Dockerfile](#bringing-your-own-dockerfile), copy `run.py` from the app folder instead of `.pdt-script`, and add this line after `COPY . /workspace`:

  ```dockerfile
  RUN uv run --script run.py --install-only
  ```

  Without that line, every cloud run reinstalls every plugin from scratch. Keep the user, `lifecycle.py` lines, and `ENTRYPOINT` from the generated Dockerfile, compare it after `pdt upgrade`, and add `.meltano` to `.dockerignore`. Windows apps do not need a `Dockerfile` because their first run installs plugins on disk.
- **Store bookmarks in `state/`:** Pull `state/` with `pdt.utils.storage` before starting Meltano (see [Keeping files between runs](storage.md)), point `MELTANO_STATE_BACKEND_URI` at a folder inside that local copy, and push it back with `push_state_on_error=True` so bookmarks from completed jobs survive partial failures and the state lock is always released.
- **Make local runs read-only by default with `PDT_STEPS`:** Let `PDT_STEPS` name the Meltano jobs to execute (for example `extract transform load`). When `PDT_STEPS` is unset, run read-only steps (`extract`, `transform`) against a copy of `state/` without pushing state back or running `load`. List `PDT_STEPS` under `env: optional:` in `pdt.yml`, leave it out of `.env`, and set it on the deployed job with `pdt secrets <name> set PDT_STEPS`. Apps that only read external data and write to their own pdt storage do not need `PDT_STEPS`.

## Windows Task Scheduler

```yaml
platform:
  provider: windows

apps:
  - name: my-report
    schedule: daily
```

The Windows provider runs each job under the `SYSTEM` account using the PC's local clock (it ignores any `timezone` setting). Each run logs one event to the Windows Application event log under source `pdt`: event `1000` on success and event `1001` on failure.

Windows Task Scheduler supports these schedule forms and rejects cron expressions that cannot translate cleanly:

- `hourly`, `daily`, `weekly`, `monthly`, and `yearly`
- `*/N * * * *` minute intervals where `N` divides 60
- One fixed time daily
- One fixed time on selected weekdays
- One fixed time on selected days of selected months

Each app stores its runtime data under `%ProgramData%\pdt\<app>\`:

- **`logs\`:** One log file per run named by its UTC start time, read by `pdt runs <app>` and `pdt logs <app>`.
- **`storage\`:** Persistent app files (see [Keeping files between runs](storage.md)). `pdt deploy` grants `SYSTEM` full control and your user modify rights so `pdt storage <app> destroy` works without administrator rights.

`pdt destroy <app>` removes the scheduled task and `logs\`, while keeping `storage\` intact. Just like cloud providers, a run times out after 30 minutes, and if a previous run is still active when the next scheduled time arrives, Task Scheduler skips the overlapping start.
