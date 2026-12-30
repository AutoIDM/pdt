# Using pdt with AI agents

This guide is for AI coding agents and LLM workflows interacting with a pdt project. (When you run `pdt init`, pdt also writes a compact `AGENTS.md` and `CLAUDE.md` directly into your project folder, and a newer pdt [keeps that `AGENTS.md` up to date](migrations.md#agentsmd). Note that the `AGENTS.md` at the root of the `AutoIDM/pdt` source repository is for contributors developing `pdt-cli`, not for user projects.)

## Safe agent workflow

Follow this loop whenever creating, modifying, or deploying an app:

1. **Discover the project:** Run `pdt list --json` to see every app, its `profile` (`job` or `web`), `schedule`, `platform`, `enabled`, `paused`, and any config `error`.
2. **Decide what to build from the user's goal:** Work out what data the goal needs and what has to happen to it, then choose the design for the user. It is best to organize data pulls and loads as a [Meltano app](platforms.md#meltano-apps); a script suits a job with nothing to match, compare, or remember. The project's `AGENTS.md` explains how to weigh this.
3. **Scaffold instead of copying folders by hand:** Run `pdt examples`, then `pdt new APP --from EXAMPLE` (or `pdt new APP --from-scripts` to generate `requirements.psd1` and `run.py` for an existing PowerShell app).
4. **Validate before running:** Run `pdt validate --json` to catch YAML key mistakes, missing env vars, PowerShell module problems, and email config issues with zero cloud calls.
5. **Test locally first:** Run `pdt run APP` to verify behavior on the local machine with local storage (`.pdt/storage/APP/`).
6. **Always preview deploys before applying:** Run `pdt deploy APP --plan` and present the resource plan and monthly cost estimate to the human before deploying. Only pass `pdt deploy APP --yes` (or `--yes --run` for a job) after explicit user approval. Add `--json` to read the plan as data, and `--max-monthly-cost N` with the amount the user agreed to, so the deploy stops with exit code `11` when the estimate is above it.
7. **Verify after deploy:** Check `pdt health --json`, `pdt runs APP --json`, and `pdt logs APP --failed --json` (or `pdt logs APP --json`).

## Machine-readable output (`--json`) and exit codes

Pass `--json` to keep stdout strictly valid JSON (all prompts, status lines, and errors move to stderr). Commands that fail to produce JSON exit non-zero with empty stdout.

| Command | JSON shape on stdout |
| --- | --- |
| `pdt list --json` | `[{"name", "profile", "schedule", "platform", "enabled", "paused", "error", "url", "owner"}]` (`url` is `null` for a job; `owner` is the email address of the person who answers for the app, or `null`) |
| `pdt validate [APP] [--all] --json` | `{"ok": bool, "problems": [{"app": str \| null, "message": str}]}` |
| `pdt deploy APP --plan --json` | `{"app", "provider", "place": {...}, "actions": [str], "unchanged": bool, "cost": {"amount", "currency", "prices", "excludes", "items": [{"label", "amount"}]} \| null}` |
| `pdt deploy APP --yes --json` | `{"app", "ok": bool, "url", "unchanged": bool, "cost"}` (`ok` is `false` and the exit code is not `0` when the deploy failed) |
| `pdt health [APP] [--all] --json` | `[{"app", "deployed", "status", "last_run", "succeeded", "runs", "url"}]` (exits `1` when any checked app failed or pdt could not read it; `deployed` is `null` when pdt could not read the app; `status` is `null` for an app that is not deployed; `url` is `null` for a job) |
| `pdt runs APP [--include-local] [--count N] [--since ...] [--span ...] --json` | List of run records (newest first; `[]` if project has no enabled apps). With `--include-local`, each record has `"local": bool` |
| `pdt logs APP [N] [--include-local] [--failed] [--id ID] [--errors] [--full] --json` | Log payload for the selected run (or object keyed by run ID when `--id` is repeated) |
| `pdt storage APP ls [PATH] [--recursive] [--local] --json` | `[{"name", "files", "size", "type"}]` |

Exit codes: `0` success, `1` operational/validation/health error, `2` CLI usage error, `10` declined deploy or destroy, `11` deploy stopped by `--max-monthly-cost`, `130` interrupted.

## Key rules and common pitfalls

- **Never read or print secret values from `.env`:** Check which keys are missing using `pdt validate --json` or `pdt secrets APP diff`. To update a single deployed secret without exposing it in command history, pipe its value on stdin to `pdt secrets APP set NAME`.
- **Know how env var auto-scanning works:**
  - In Python, `os.environ["NAME"]` automatically marks `NAME` as **required**; `os.environ.get("NAME")` and `os.getenv("NAME")` mark it **optional**.
  - In PowerShell, any `$env:NAME` read (unless written in the scripts) is automatically **required**; list it under `env: optional:` in the app's `pdt.yml` if the scripts work without it.
  - Names starting with `PDT_` are **skipped** by the scanner—always list any `PDT_*` env vars your app needs under `env:` in `pdt.yml`, or `pdt deploy` will not upload them.
- **Respect app profiles:**
  - `app_profile: job` (default) runs on a `schedule:` (under `job:`) and exits. Supports `aws`, `azure`, `google-cloud`, and `windows`.
  - `app_profile: web` runs an HTTP server on `0.0.0.0` at `PDT_PORT`. Omit `schedule:`, deploy only to `google-cloud` or `azure`, and configure `web.auth` (`provider: google` on Google Cloud or `provider: microsoft` on Azure, plus `allowed_domains`, `allowed_groups`, or `allowed_users`). The cloud platform handles sign-in. Neither pdt nor your image runs sign-in code once deployed; `pdt run` signs you in with Google the same way when the project has its own OAuth client, and then sets `PDT_HOST=127.0.0.1`, which the app listens on instead of `0.0.0.0`. On Google Cloud, `web.domain: <host name>` also serves the app at a domain of the user's own; the deploy prints the DNS record to add, and Azure does not support it yet (see [Custom domains](types-of-apps.md#custom-domains)). On Google Cloud, accounts from outside the project's organization (another company's group) require `web.auth.external_accounts: true` with `platform.oauth_client_id` in `pdt.yml` and `PDT_GOOGLE_OAUTH_CLIENT_SECRET` in `.env`; see [Your own OAuth client on Google Cloud](settings.md#your-own-oauth-client-on-google-cloud). See [Web apps](types-of-apps.md#web-apps) and [Who can sign in](settings.md#who-can-sign-in).
- **Never edit `.pdt/state`:** pdt manages `.pdt/state` to know where each app is deployed. To move an app to another provider or region, destroy it first (`pdt destroy APP`) or run `pdt init` in the project root.
- **Keep `pdt.yml` clean:** App-level settings go in `<app>/pdt.yml` (the deprecated `config.yml` name should be renamed to `pdt.yml`). Never set `name:` inside an example or unless it matches the app folder name.
- **Build a Meltano app the standard way:** Follow [Meltano apps](platforms.md#meltano-apps) for the connectors, `run.py`, the `Dockerfile`, bookmarks, and `PDT_STEPS`.
- **No pdt server:** Standalone pdt needs no external server—everything runs locally or inside the user's own cloud account.
