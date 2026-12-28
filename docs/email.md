# Sending email

Email is one of the places pdt sends alerts, next to Slack and Microsoft Teams. This includes the alerts for deploys and runs, and the alerts that your apps send.

## Set it up

```
pdt alerts setup
```

Choose Email. pdt asks who gets the email, how to send it (Azure Communication Services, Microsoft 365, or an SMTP server), and which address it comes from. For Azure Communication Services and Microsoft 365 you sign in one time and pdt does the rest. For the other methods pdt asks for the values of the method. It writes the values to the `.env` file of the project and the entry to `pdt.yml`, then offers a test message.

```
pdt alerts test
```

sends the test message to every Slack, Teams, and email entry again.

## The entry in pdt.yml

```yaml
alerts:
  - type: email
    method: smtp
    from: pdt-alerts@example.com
    to: [it-ops@example.com]
    events: [job:run-failed, compliance:changed]
```

- `method` is how pdt sends the email: `azure-communication-services`, `microsoft-365`, or `smtp`.
- `from` is the address the email comes from.
- `to` is the list of addresses that get it.
- `events` names the events that send an email. `all` is every event, and a name may hold a `*`, such as `job:*`. `exclude-events` takes events out again.

The entry sits at the top level of the project's `pdt.yml`, so it works for every app. An app that sets its own `alerts:` uses its own list.

The values of the method are env vars. Put them in the `.env` file of the project. `pdt deploy` uploads them with each app's other secrets, so no app lists them under `env:`.

## The methods

### azure-communication-services

pdt sends through Azure Communication Services Email. It needs no mailbox and no administrator consent.

In `pdt alerts setup`, choose "Azure Communication Services: no mailbox needed; pdt creates the Azure email service". pdt signs in to Azure with the same email sign-in as Microsoft 365, apart from the sign-in that `pdt deploy` uses. When the account has more than one subscription, pdt asks which one holds the email service. The provider of the project does not matter.

- **The Azure address.** Press Enter at the sender question. pdt creates, in the resource group `pdt-email`, an Email Communication Service, its Azure managed domain, and a Communication Service, each with the tag `managed-by=pdt`. The email comes from `DoNotReply@<id>.azurecomm.net`. Azure sends at most 5 messages each minute and 10 each hour from an Azure address, for the whole subscription, and does not raise that limit ([Microsoft: service limits](https://learn.microsoft.com/en-us/azure/communication-services/concepts/service-limits#email)).
- **Your own domain.** Type an address of your domain. When the subscription holds a verified email domain with that name, pdt uses the Communication Service that sends from it, or links the domain to its own Communication Service. Otherwise pdt creates the domain. Azure then needs four DNS records: a TXT record that proves you own the domain, an SPF TXT record, and two DKIM CNAME records. When the domain has an Azure DNS zone in the same subscription, pdt adds the records and starts the verification. Otherwise pdt prints the records and saves them in the project folder as a zone file, `pdt-dns-<domain>.txt`. Import that file at your DNS provider, or add the records by hand. pdt adds the file to `.gitignore`. A domain can have only one SPF record: when it has one already, remove the SPF line from the file and add `include:spf.protection.outlook.com` to that record. Azure verifies a domain in 15 to 30 minutes. Run `pdt alerts setup` again: it starts or checks the verification, and finishes the setup when the domain is verified. When the user name of the address is not `DoNotReply`, pdt adds it to the domain. A custom domain sends at most 30 messages each minute and 100 each hour, and Microsoft can raise that limit.

pdt writes `PDT_ACS_CONNECTION_STRING` to `.env`. A second run finds each resource and changes nothing. pdt never changes a resource without the tag `managed-by=pdt`.

### microsoft-365

pdt sends through Microsoft Graph as an app registration that signs in with a certificate. `from` is the mailbox that sends. It must be a mailbox of your Microsoft 365 organization, for example a shared mailbox; pdt does not create it.

#### The guided setup

In `pdt alerts setup`, choose "Microsoft 365: sign in once, and pdt does the setup" and type the sender address. pdt keeps a Microsoft sign-in for email apart from the Azure sign-in that `pdt deploy` uses (`pdt az account show` does not change), so the email organization can be another one than the deploy account. The first time, pdt opens the Microsoft sign-in of the organization of the sender address in your browser. Sign in as an administrator. A later setup asks whether to use that account again or to sign in with another account. The provider of the project does not matter. pdt then checks that the sender address is a mailbox of the organization (a user or a shared mailbox, by its user name, mail, or an alias); when it is not, pdt changes nothing and asks for the sender address again. pdt then makes sure of three items in your organization, and prints one line for each:

- the app registration `pdt-email`, for this organization only;
- a certificate on that registration. Its private key is the file `.secrets/pdt-email.pfx` in the project. git ignores that folder, and the file never goes into an image. The certificate is valid for 10 years;
- the Microsoft Graph application permission `Mail.Send`, granted for the organization.

pdt writes `PDT_EMAIL_TENANT_ID`, `PDT_EMAIL_CLIENT_ID`, and `PDT_EMAIL_PRIVATE_KEY_PATH` to `.env`. A second run finds each item and changes nothing. pdt uses only a registration that it created, or the one that `PDT_EMAIL_CLIENT_ID` in `.env` names. When another registration named `pdt-email` exists, the setup stops, changes nothing, and says what you can do. When the sign-in is for another organization than the `PDT_EMAIL_TENANT_ID` in `.env`, the setup asks whether to replace the saved settings with those of the new organization. With yes, pdt finds or creates the registration in the new organization as in a first setup, puts the certificate `.secrets/pdt-email.pfx` on it, writes the new values to `.env`, and removes `PDT_EMAIL_PRIVATE_KEY_B64` from `.env` when it is there. With no, pdt changes nothing and the setup stops.

Microsoft can take a short time to accept a new permission. The test message of the setup waits for a maximum of two minutes and tries again during that time. During the first minutes, Microsoft can also refuse some alerts, so pdt signs in again and tries a refused email a maximum of five times.

When your account cannot create the registration or grant the permission, pdt names the role that is missing and prints a link. An administrator opens the link and approves the permission. Then run `pdt alerts setup` again; it continues with what is already there.

#### What the permission allows

The `Mail.Send` application permission lets the registration `pdt-email` send as each mailbox of the organization, not only as the sender address. Keep `.secrets/pdt-email.pfx` and the `.env` file as safe as a password.

To limit the registration to one mailbox, Microsoft documents [role based access control for applications in Exchange Online](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac). An administrator with the Exchange Administrator role runs these commands in Exchange Online PowerShell, after `Connect-ExchangeOnline`:

```powershell
# The AppId and the ObjectId come from Enterprise applications > pdt-email in the Microsoft Entra admin center, not from App registrations.
New-ServicePrincipal -AppId <application-id> -ObjectId <object-id> -DisplayName "pdt-email"
New-ManagementScope -Name "pdt-alerts" -RecipientRestrictionFilter "<filter>"
New-ManagementRoleAssignment -App <object-id> -Role "Application Mail.Send" -CustomResourceScope "pdt-alerts"
Test-ServicePrincipalAuthorization -Identity <object-id> -Resource pdt-alerts@example.com
```

`<filter>` is a filter expression that matches only the sender mailbox. The Microsoft page links the list of [filterable properties](https://learn.microsoft.com/en-us/powershell/exchange/recipientfilter-properties); its own example is `"CustomAttribute1 -eq '012332'"`. In the result of the last command, `InScope` is `True` when the permission applies to that mailbox.

The Exchange assignment acts in addition to the permission that Microsoft Entra ID granted. The registration can send as each mailbox until that grant is gone, so revoke it: sign in to the Microsoft Entra admin center as at least a Cloud Application Administrator, go to Entra ID > Enterprise apps > All applications > pdt-email > Permissions, open the Admin consent tab, select `...` next to `Mail.Send`, and select Revoke permission ([Microsoft: review permissions granted to enterprise applications](https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/manage-application-permissions)). Exchange keeps app permissions in a cache for 30 minutes to 2 hours, so a change can take that long.

After this change, do not let `pdt alerts setup` replace the email entry: the guided setup grants `Mail.Send` in Microsoft Entra ID again.

#### The values by hand

- `PDT_EMAIL_TENANT_ID`
- `PDT_EMAIL_CLIENT_ID`
- `PDT_EMAIL_PRIVATE_KEY_PATH`: the path of a `.pfx` file with no password that holds the certificate and its private key. A relative path starts at the project folder. `pdt deploy` uploads the file's content as `PDT_EMAIL_PRIVATE_KEY_B64`; you can also set that variable yourself, to the base64 of the file.

The app registration needs the Microsoft Graph application permission `Mail.Send` with admin consent, and the certificate under Certificates & secrets. Write the entry with `method: microsoft-365` in `pdt.yml`.

Microsoft Graph takes one body, so an email with an HTML body goes out as HTML only.

### smtp

- `PDT_SMTP_HOST`
- `PDT_SMTP_USER`
- `PDT_SMTP_PASSWORD`
- `PDT_SMTP_PORT` (optional): 587 is the default and uses STARTTLS; 465 uses implicit TLS.

pdt signs in with the user name and the password.

For Amazon SES, use this method. In the Amazon SES console, choose SMTP settings, then Create SMTP Credentials. AWS shows an SMTP user name and an SMTP password one time; they are `PDT_SMTP_USER` and `PDT_SMTP_PASSWORD`. The SMTP password is different from an AWS secret access key, and the credentials work in one AWS Region only. `PDT_SMTP_HOST` is the SMTP endpoint of that Region; the [list of SES endpoints](https://docs.aws.amazon.com/general/latest/gr/ses.html) has each one. The endpoint takes port 587 with STARTTLS and port 465 with implicit TLS. See [AWS: obtaining Amazon SES SMTP credentials](https://docs.aws.amazon.com/ses/latest/dg/smtp-credentials.html) and [AWS: connecting to an Amazon SES SMTP endpoint](https://docs.aws.amazon.com/ses/latest/dg/smtp-connect.html).

## Send an alert from an app

```python
from pdt.utils import alerts

alerts.send("compliance:changed", "3 devices changed.",
            link="https://example.com/devices", devices=3,
            options={"email": {"subject": "Compliance changed",
                               "html": "<p>3 devices changed.</p>",
                               "to": ["lead@example.com"]}})
```

From PowerShell or any other program:

```
pdt alert compliance:changed "3 devices changed." --link https://example.com/devices --field devices=3 --option email.subject="Compliance changed" --option email.to=lead@example.com
```

`alerts.send` sends one alert with the name you choose, `<group>:<name>`. Every entry under `alerts:` whose `events` match that name gets it. Add the name to the `events` of the email entry to get it by email. [Send your own alert](alerts.md#send-your-own-alert) describes the text, the link, and the fields.

`options` holds settings for one type of alert. Only an email entry reads the `email` settings, and Slack, Teams, and the console do not show them. Each setting is optional:

| Setting | What it is | Without it |
| --- | --- | --- |
| `subject` | The subject of the email. | The event, the app, and the project, such as `Changed: my-app (my-project)`. |
| `html` | The HTML body. The text of the alert is then the plain body. | pdt builds the email from the text, the fields, and the link. |
| `to` | Who gets this email: one address or a list. With `pdt alert`, repeat `--option email.to=ADDRESS` for each address. It replaces the `to` of the email entry; pdt does not add the two lists together. | The `to` of the email entry. |

A setting that pdt does not know, such as `email.subjct`, stops the alert with an error that lists the settings.

pdt waits a maximum of about one minute for the mail server. A delivery that fails prints a warning and the alert line in the run's output, and does not change the result of the run. When no entry lists the event name, the run's output shows one line, `[alert] Changed: my-app: 3 devices changed.` for the app `my-app`, and nothing is sent.

## send_email

`pdt.utils.send_email.send_email(from_addr, to_addrs, subject, body, html="")` and `python -m pdt.utils.send_email` still work, with a `DeprecationWarning`. Use `alerts.send` in new code.

| The project has | What `send_email` does |
| --- | --- |
| An email entry whose `events` list holds `email:send` or `all` | The entry sends the email to `to_addrs`, from the `from` of the entry. `from_addr` is not used. A failure is a warning, and the run continues. |
| No such entry, and the email env vars of pdt 0.1.20 | pdt sends the email with those env vars, from `from_addr`. A failure ends the run with an error. |
| Neither | pdt prints the body in the run's output. An SMTP entry for other events does not change this: pdt uses its `PDT_SMTP_` values for `send_email` only when the app lists them under `env:`, or when an OAuth value or `PDT_SMTP_AUTH` is set. |

To move an app to an email entry, run `pdt alerts setup`, then add `email:send` to the entry in `pdt.yml` by hand:

```yaml
    events: [app:deploy-completed, app:deploy-failed, job:run-failed, email:send]
```

### The email env vars of pdt 0.1.20

An app that already uses these env vars needs no change. `pdt alerts setup` does not offer them, and a later release will remove them. Set one group only, and list each name under [`env:`](settings.md#env-keys) of the app. The app's `config:` needs `email_from`.

| Method | Env vars |
| --- | --- |
| SMTP with a password | `PDT_SMTP_HOST`, `PDT_SMTP_USER`, `PDT_SMTP_PASSWORD`, optional `PDT_SMTP_PORT` |
| SMTP with a Google or Microsoft sign-in | `PDT_SMTP_HOST`, `PDT_SMTP_USER`, `PDT_SMTP_OAUTH_CLIENT_ID`, `PDT_SMTP_OAUTH_CLIENT_SECRET` (Google only), optional `PDT_SMTP_AUTH` and `PDT_SMTP_OAUTH_TENANT_ID` |
| Microsoft Graph with a Microsoft sign-in | `PDT_GRAPH_MAIL_USER` (the same address as `email_from`), `PDT_GRAPH_MAIL_CLIENT_ID`, optional `PDT_GRAPH_MAIL_TENANT_ID` |
| Amazon SES | `PDT_SES_REGION`, optional `PDT_SES_ACCESS_KEY_ID` and `PDT_SES_SECRET_ACCESS_KEY` |
| Resend | `PDT_RESEND_API_KEY` |

`pdt run` and `pdt deploy` open the browser for a Google or Microsoft sign-in, and save it in `PDT_SMTP_OAUTH_CACHE_B64` or `PDT_GRAPH_MAIL_CACHE_B64`. A deployed job renews it. When it expires or is revoked, run `pdt deploy` from a terminal to sign in again.
