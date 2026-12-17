# Deploying and operating

## Preview before changing anything (`--plan`)

Before creating or changing any cloud resources, preview the exact resource plan and monthly cost estimate with `--plan`:

```bash
pdt deploy my-report --plan
```

`pdt deploy APP --plan` asks no questions, creates or changes no cloud resources (except enabling free required Google Cloud APIs needed to read and price the project), and does not edit `pdt.yml` or `.pdt/state`.

## Deploy

```bash
pdt deploy my-report
```

Deploying to AWS, Azure, or Google Cloud builds your image locally when Docker is running and in the cloud when it is not (see [Where container images are built](platforms.md#where-container-images-are-built-docker-build)). pdt prints the resource plan and monthly cost estimate and asks before making any change. Pass `--yes` (or `-y`) to skip confirmation, `--rebuild` to force a fresh image build, or `--force` to redeploy even when nothing changed.

pdt skips unnecessary work on repeat deploys:

- **Image builds:** Rebuilds only when the app folder, `Dockerfile`, or app settings changed. Changing another app's config, a schedule, or upgrading pdt itself does not force a rebuild.
- **Unchanged apps:** On AWS, Azure, and Google Cloud, `pdt deploy` skips apps whose config, image, and secrets match what is deployed. If only `.env` values changed for a job, pdt updates only its cloud secret. Use `--force` to reconcile anyway (for example after manual edits in the cloud console).

The monthly cost estimate displays prices in your computer's local currency (falling back to US dollars when pdt cannot detect your locale). pdt uses the cloud provider's native currency price when available, or converts from USD using the cloud's exchange rate or the European Central Bank's daily reference rate, noting which rate it used.

What happens right after deploy depends on the app profile:

- **Scheduled job:** At an interactive terminal, pdt asks `Start a run now and show its log? [y/N]`. Typing `y` triggers a deployed run and tails its logs, exiting `0` on success or `1` on failure. The default is no because a run can have side effects such as sending email. With `--yes` or in CI, pdt skips the prompt and starts no run. Add `--run` to trigger and follow the run without prompting.
- **Web app (`app_profile: web`):** `pdt deploy` prints the app's URL and restarts the service with the new code instead of asking to start a run.

### Deploying every app at once

```bash
pdt deploy --all
pdt deploy --all --yes --skip-failures --run
```

At an interactive terminal without `--yes`, `pdt deploy --all` deploys apps one at a time so you can review each plan. With `--yes` or in CI, pdt deploys the first app alone so shared project resources exist, then deploys the remaining apps up to 4 in parallel, buffering each app's output into one clean block and printing a status line every minute. Deploy order does not affect when jobs run. A failure stops the batch unless you pass `--skip-failures`, which lets in-flight deploys finish and continues with the rest. Adding `--run` runs and follows each deployed job one at a time after all deploys finish.

## Run, inspect, and manage secrets

Trigger a deployed job (or open a deployed web app in your browser) and inspect its health and logs:

```bash
pdt run my-report --deployed
pdt run my-report --deployed --follow
pdt logs my-report
pdt runs my-report
pdt health
```

Compare or update a deployed app's secrets without running a full deploy:

```bash
pdt secrets my-report diff
pdt secrets my-report save
pdt secrets my-report get
echo "secret" | pdt secrets my-report set API_TOKEN
```

`diff` (the default) shows which `.env` keys differ from the cloud without printing secret values. `save` uploads local `.env` values to the cloud secret store. `get` writes deployed values into `.env.<provider>`. `set` updates one key from stdin.

To send deploy and run notifications to Slack or Microsoft Teams, run `pdt alerts setup` and `pdt alerts test` (see [Alerts](alerts.md)).

To sign in again or switch cloud accounts:

```bash
pdt login my-report
```

To remove everything `pdt deploy` created (leaving stored files intact until you run `pdt storage my-report destroy`):

```bash
pdt destroy my-report
pdt destroy --all
```

## Pausing or turning off an app

| Setting | What it changes | Affects an already-deployed app? |
| --- | --- | --- |
| `pause: true` (via `pdt pause APP` / `pdt unpause APP`) | Pauses a job's schedule (manual `pdt run APP --deployed` still works) or stops a web app's server. | Yes. `pdt pause` writes `pause: true` to the app's `pdt.yml` and applies it immediately. |
| `enabled: false` (in the app's `pdt.yml`) | Hides the app from every command except `pdt list` (and `pdt destroy` while deployed). `uv run run.py` in the app folder still works. | No. A deployed schedule or web server keeps running, so run `pdt pause APP` or `pdt destroy APP` before setting `enabled: false`. |

## Running pdt from CI

Every pdt command reads environment variables directly, so a CI build server needs no `.env` file:

- **Precedence:** An environment variable already set in the CI environment always overrides any value in `.env`.
- **Single-secret CI (`PDT_ENV_JSON`):** If your CI system stores one secret instead of many, set `PDT_ENV_JSON` to a JSON object of key/value pairs, for example `PDT_ENV_JSON={"PDT_TOKEN": "abc", "PDT_SMTP_USER": "reports@example.com"}`.
- **No `.env` created in CI:** When `CI` is set or no terminal is attached, pdt never writes a `.env` file. For OAuth email transports, run `pdt run APP` once on a computer with a browser, then copy `PDT_SMTP_OAUTH_CACHE_B64` (or `PDT_GRAPH_MAIL_CACHE_B64` for Microsoft Graph) from `.env` into your CI variables.
- **Non-interactive flags:** Pass `--yes` (or `-y`) to `pdt deploy` and `pdt destroy` so they do not wait for confirmation. In CI, `pdt deploy` does not start a job run automatically unless you also pass `--run`.

## Troubleshooting common issues

| Scenario | What happens | What to do |
| --- | --- | --- |
| App is already deployed to another provider, region, or account | `.pdt/state` tracks the active deployment. When `platform:` changes, `pdt deploy` asks whether to destroy the old deployment first or cancel (in CI it stops). | Run `pdt destroy APP` first (it always targets the location in `.pdt/state`), or run `pdt init` in the project root to move apps cleanly. |
| State lock left behind by a crashed run | The next run waits up to 30 minutes unless it can confirm the lock holder is gone. | Release the lock manually with `pdt storage APP unlock`. |
| Missing cloud permissions | `pdt deploy` prints the exact role or policy required and stops without leaving partial resources behind. | Grant the printed role or policy to your cloud account and rerun `pdt deploy`. |
| Private git dependency fails during a cloud build | Cloud builders cannot reach your local SSH agent, so `RUN --mount=type=ssh` stops the deploy and names the step. | Start Docker locally and set `docker-build: local` (or `auto`) so the image builds on your machine. |
