# Types of apps

An app's profile sets which services pdt picks for it on each cloud.

| Profile | What it is | Where it runs |
| --- | --- | --- |
| `job` | A script that runs on a schedule and exits. The default. | AWS, Azure, Google Cloud, Windows |
| `web` | An HTTP server that checks each visitor's sign-in. | Azure, Google Cloud |

## Scheduled Jobs

| | AWS | Azure | Google Cloud | Windows |
| --- | --- | --- | --- | --- |
| **Compute** | AWS Batch (Fargate) | Container Apps Jobs | Cloud Run Jobs | Task Scheduler |
| **Schedule** | EventBridge Scheduler | Container Apps Jobs | Cloud Scheduler | Task Scheduler |
| **Secrets** | Secrets Manager | Key Vault | Secret Manager | `.env` file, read at each run |
| **Storage** (job files and state) | S3 | Blob Storage | Cloud Storage | `%ProgramData%\pdt` |
| **Logs** | CloudWatch Logs | Log Analytics | Cloud Logging | Log files |
| **Alerts** | Slack, Teams, email | Slack, Teams, email | Slack, Teams, email | Slack, Teams, email |

## Web Apps

A web app runs an HTTP server in your cloud account. The cloud platform checks each visitor's account before the platform forwards a request to your server.

| | Azure | Google Cloud |
| --- | --- | --- |
| **Compute** | Container Apps | Cloud Run services |
| **Sign-in** | [Container Apps built-in authentication](https://learn.microsoft.com/en-us/azure/container-apps/authentication) (Microsoft or Google accounts) | [Identity-Aware Proxy](https://cloud.google.com/iap/docs/concepts-overview) (Google accounts) |
| **Secrets** | Key Vault | Secret Manager |
| **Storage** (app files) | Blob Storage | Cloud Storage |
| **Logs** | Log Analytics | Cloud Logging |
| **Alerts** | Slack, Teams, email | Slack, Teams, email |

A web app on Azure cannot use `storage.read` to read another app's files yet.

### How a visitor signs in

pdt runs no sign-in code and handles no visitor requests. `pdt deploy` sends the sign-in settings to Google Cloud, or to Azure and [Microsoft Entra](https://learn.microsoft.com/en-us/azure/container-apps/authentication-entra), one time. After deploy, the cloud platform checks each visitor before it forwards the request to your server. Your server image holds no sign-in code. Your server reads the signed-in visitor's name with `pdt.utils.auth.current_user`. For who can enter on each cloud, see [Who can sign in](settings.md#who-can-sign-in).

**Google Cloud.** [Identity-Aware Proxy](https://cloud.google.com/iap/docs/concepts-overview) is a Google service, not a part of pdt. Google's network runs Identity-Aware Proxy. Identity-Aware Proxy checks each request and forwards it to your container only after the visitor signs in and passes the IAM check.

```mermaid
sequenceDiagram
    participant B as Browser (the visitor)
    participant P as Identity-Aware Proxy (Google's service)
    participant G as Google sign-in (Google's service)
    participant S as Your server (your container)
    B->>P: GET / (no session)
    P-->>B: 302 to the Google sign-in page
    B->>G: The visitor signs in
    G-->>B: 302 back with a code
    B->>P: Return with the code
    P->>G: Exchange the code
    Note over P: IAM check: a role by domain or by group. No role: 403
    P->>S: GET / + email header + signed token
    S-->>B: 200, the page
```

**Azure.** [Container Apps built-in authentication](https://learn.microsoft.com/en-us/azure/container-apps/authentication) is a feature of Microsoft Azure, not a part of pdt. Microsoft's code does the Azure sign-in. Azure adds it as a second container to each instance of your app and runs it. That container is not in your image, and pdt runs no sign-in code. `pdt deploy` only sends settings to Azure and [Microsoft Entra](https://learn.microsoft.com/en-us/azure/container-apps/authentication-entra) one time. The Azure sign-in checks each request before Azure forwards it to your container.

```mermaid
sequenceDiagram
    participant B as Browser (the visitor)
    participant A as Sign-in container (Microsoft's code)
    participant E as Microsoft Entra (Microsoft's service)
    participant S as Your server (your container)
    B->>A: GET / (no session)
    A-->>B: 302 to the tenant sign-in page (401 if not a browser)
    B->>E: The visitor signs in
    E-->>B: A page that posts an ID token to the app
    B->>A: POST /.auth/login/aad/callback with the ID token
    Note over A: Token check: signature, tenant, application, groups. Fail: an error page, no entry
    A-->>B: 302 to / with a session cookie
    B->>A: GET / with the cookie
    A->>S: GET / + X-MS-CLIENT-PRINCIPAL-NAME
    S-->>B: 200, the page
```

### How a visitor signs in with Google on Azure

Container Apps built-in authentication is Microsoft's code. Azure adds it as a second container to each instance of the app and runs it. With `web.auth.provider: google`, that container sends the visitor to Google. Google decides which accounts can sign in: the Google client has the audience "Internal", so Google refuses an account that is not in your Google organization. The sign-in container checks no domain and no group.

```mermaid
sequenceDiagram
    participant B as Browser (the visitor)
    participant A as Sign-in container (Microsoft's code)
    participant G as Google sign-in (Google's service)
    participant S as Your server (your container)
    B->>A: GET / (no session)
    A-->>B: 302 to the Google sign-in page (401 if not a browser)
    B->>G: The visitor signs in
    Note over G: Audience check: the account must be in your Google organization. If not: Google shows an error
    G-->>B: 302 to /.auth/login/google/callback with a code
    B->>A: GET /.auth/login/google/callback with the code
    A->>G: Exchange the code, with the client secret from Key Vault
    G-->>A: An ID token
    Note over A: Token check: signature and client ID. No domain check, no group check
    A-->>B: 302 to / with a session cookie
    B->>A: GET / with the cookie
    A->>S: GET / + X-MS-CLIENT-PRINCIPAL (the claims, with the email)
    S-->>B: 200, the page
```
