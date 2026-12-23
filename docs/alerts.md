# Alerts

pdt can send lifecycle notifications for deploys, destroys, secret updates, pauses, and job runs to Slack or Microsoft Teams—either for the whole project or overridden per app.

## Set up alerts interactively

Run the setup wizard from your project folder:

```
pdt alerts setup
```

`pdt alerts setup` asks which alert destinations you want (Slack or Microsoft Teams) and which events each destination should receive, writes the `alerts:` list into `pdt.yml`, stores the secret webhook URLs in `.env` (never in YAML), and offers to send a test message.

To verify your configured alerts at any time:

```
pdt alerts test
```

When you deploy an app with `pdt deploy`, pdt automatically includes the alert webhook env vars in the app's cloud secrets—you do not need to list webhook variables under `env:`.

## Configure alerts in `pdt.yml`

Put `alerts:` at the top level of the project's `pdt.yml` to apply to every app, or in an app's own `pdt.yml` to replace the project list for that app. Set `alerts: false` to disable all alert events.

```yaml
# pdt.yml
alerts:
  - type: slack
    webhook: B0123ABC
    name: "#it-alerts"
    events: [all]
    exclude-events: [job:run-started, job:run-completed]
  - type: teams
    webhook: 0123456789abcdef
    name: IT alerts
    events: ["app:*", job:run-failed]
  - type: console
    events: [unhandled]
```

Keep the matching webhook URLs in `.env` (or your CI variables):

```
SLACK_WEBHOOK_B0123ABC=https://hooks.slack.com/services/T0123ABC/B0123ABC/replace-this-secret
TEAMS_WEBHOOK_0123456789ABCDEF=https://example.api.powerplatform.com/workflows/0123456789abcdef/replace-this-secret
```

## Send your own alert

An app can send an alert of its own, for example when a report finds something that a person must act on. Give the alert a name `<group>:<name>` in lowercase letters, digits, and hyphens, such as `reports:over-limit`. The groups `app` and `job` hold pdt's own events, so an app cannot use them.

From Python:

```python
from pdt.utils import alerts

alerts.send("reports:over-limit", "Two reports are over the limit",
            link="https://example.com/reports", total="$1,250.00", limit="$1,000.00")
```

From PowerShell or any other program, send the same alert with `pdt alert`:

```
pdt alert reports:over-limit "Two reports are over the limit" --link https://example.com/reports --field 'total=$1,250.00' --field 'limit=$1,000.00'
```

The message names the app, shows the text, shows one labelled line for each field, and shows the link as an **Open** button in Slack and Teams. pdt sends it through the same `alerts:` list and webhooks as its own events, in a deployed job and in a local `pdt run`.

The text must hold at least one character other than a space. An empty text stops the alert: `alerts.send` raises `ValueError`, `pdt alert` exits with code 1, and pdt sends nothing. So a run that reads only empty data cannot post a blank message.

When a post to Slack or Teams fails, pdt prints a warning that names the problem, such as an HTTP status, and never the webhook URL. pdt then prints the alert on the console, marked `not delivered to teams` or `not delivered to slack`. A failed post does not raise and does not change the exit code of `pdt alert` or of the run.

`pdt validate` lists the alerts that each app's code sends, when the code names the alert in a string or in a constant. It warns when an app sends an alert that no entry selects, and when an entry's `events` lists a name that no app sends and pdt does not send. `pdt alerts setup` shows each alert that it finds as a checkbox after pdt's own events, unchecked, and keeps each name in an entry that it does not know.

No entry receives your alert until you select it. Add its name, or a pattern such as `"reports:*"`, to `events`. `all` also selects it. When no entry selects it, the alert goes to the entries that list `unhandled`, which is the console when you list none.

```yaml
# pdt.yml
alerts:
  - type: teams
    webhook: 0123456789abcdef
    events: [job:run-failed, "reports:*"]
  - type: teams
    webhook: fedcba9876543210
    events: [reports:over-limit]
```

The second entry gets only the `reports:over-limit` alert and none of pdt's own events.

A job that runs every hour can find the same problem every hour. To send at most one alert a day, keep the date of the last alert in `state/`:

```python
from datetime import datetime, timezone

from pdt.utils import alerts, storage

with storage.sync() as run:
    ...
    today = datetime.now(timezone.utc).date().isoformat()
    last_alert = run.state / "last_alert_date.txt"
    if total > limit and not (last_alert.exists() and last_alert.read_text().strip() == today):
        alerts.send("reports:over-limit", "Two reports are over the limit",
                    total=f"${total:,.2f}")
        last_alert.write_text(today)
```

For the full list of alert keys, wildcard rules (`all`, `job:*`, `app:*`, `unhandled`), and every event name, see [Settings: `alerts:` entries](settings.md#alerts-entries).
