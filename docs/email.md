# Sending email

Apps send email through `pdt.utils.send_email`. Pick one transport below and set its env vars in `.env` (and list them under `env:` in the app's `pdt.yml`). If no email transport is configured, `send_email` prints the message to stdout so local runs still work.

## Choosing a transport

| Transport | Best for | Required env vars | Notes |
| --- | --- | --- | --- |
| **SMTP + password** | Mail relays or app passwords | `PDT_SMTP_HOST`, `PDT_SMTP_USER`, `PDT_SMTP_PASSWORD` | Defaults to port 587 (STARTTLS). Port 465 uses implicit TLS. |
| **SMTP + OAuth** | Gmail or Microsoft 365 without app passwords | `PDT_SMTP_HOST`, `PDT_SMTP_USER`, `PDT_SMTP_OAUTH_CLIENT_ID` (plus `PDT_SMTP_OAUTH_CLIENT_SECRET` for Google) | pdt infers OAuth for `smtp.gmail.com`, `smtp.office365.com`, and `smtp-mail.outlook.com` when no password is set. |
| **Microsoft Graph** | Microsoft 365 mailboxes where Authenticated SMTP is disabled | `PDT_GRAPH_MAIL_USER`, `PDT_GRAPH_MAIL_CLIENT_ID` | `email_from` in `pdt.yml` must match `PDT_GRAPH_MAIL_USER`. Sends HTML only when `html` is provided. |
| **Amazon SES** | AWS accounts already sending through SES | `PDT_SES_REGION` | Uses standard AWS credentials if `PDT_SES_ACCESS_KEY_ID` and `PDT_SES_SECRET_ACCESS_KEY` are omitted. |
| **Resend** | Simplest API-key setup with no mailbox OAuth | `PDT_RESEND_API_KEY` | Requires only one API key. |

For every optional env var and default (including `PDT_SMTP_PORT`, `PDT_SMTP_AUTH`, and CI cache variables), see [Settings: Email env vars](settings.md#email-env-vars).

## SMTP

Set `PDT_SMTP_HOST` and `PDT_SMTP_USER`, plus either `PDT_SMTP_PASSWORD` (for password auth) or `PDT_SMTP_OAUTH_CLIENT_ID` (for OAuth). Port 587 (STARTTLS) is the default, and port 465 uses implicit TLS. Set `PDT_SMTP_AUTH=oauth2` explicitly if you use OAuth with a custom SMTP hostname.

If Google or Microsoft revokes an OAuth token later, run `pdt run APP` or `pdt deploy APP` from an interactive terminal to reauthorize.

### Google OAuth

Create a **Desktop app** OAuth client in the [Google Auth Platform](https://console.cloud.google.com/auth/clients) and set `PDT_SMTP_OAUTH_CLIENT_ID` and `PDT_SMTP_OAUTH_CLIENT_SECRET`. Include the `https://mail.google.com/` scope on the OAuth consent screen because Google requires it for SMTP OAuth.

### Microsoft OAuth

Create an app registration in the [Microsoft Entra admin center](https://entra.microsoft.com/):

1. Add a **Mobile and desktop applications** platform with `http://localhost` as a redirect URI.
2. Add the delegated Office 365 Exchange Online permission `https://outlook.office.com/SMTP.Send`.
3. Enable **Allow public client flows**.
4. Ensure Authenticated SMTP is enabled for the sending mailbox in Microsoft 365.

Set `PDT_SMTP_OAUTH_TENANT_ID` for a single-tenant app registration, or leave it unset to default to `common`.

## Microsoft Graph

Use Microsoft Graph (`Mail.Send`) when your tenant blocks Authenticated SMTP. Set `PDT_GRAPH_MAIL_USER` and `PDT_GRAPH_MAIL_CLIENT_ID`, and make sure `email_from` in the app's `pdt.yml` matches `PDT_GRAPH_MAIL_USER`. Leave `PDT_GRAPH_MAIL_TENANT_ID` unset for `common` or set your tenant ID for a single-tenant app.

Create an app registration in the [Microsoft Entra admin center](https://entra.microsoft.com/):

1. Add a **Mobile and desktop applications** platform with `http://localhost` as a redirect URI.
2. Add the Microsoft Graph delegated permission `Mail.Send`.
3. Enable **Allow public client flows** and do not add a client secret.

Unlike the other transports, Graph sends the HTML body alone when `html` is supplied (other transports send both plain text and HTML). If Microsoft revokes authorization later, run `pdt run APP` or `pdt deploy APP` from a terminal to reauthorize.

## Amazon SES

Set `PDT_SES_REGION`. Leave `PDT_SES_ACCESS_KEY_ID` and `PDT_SES_SECRET_ACCESS_KEY` unset to use the standard AWS credential chain (`AWS_PROFILE`, environment credentials, or a workload IAM role), or set both to use dedicated SES credentials.

## Resend

Set `PDT_RESEND_API_KEY` to your Resend API key.
