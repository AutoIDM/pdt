# Types of apps

An app's profile sets which services pdt picks for it on each cloud.

| Profile | What it is | Where it runs |
| --- | --- | --- |
| `job` | A script that runs on a schedule and exits. The default. | AWS, Azure, Google Cloud, Windows |
| `web` | An HTTP server behind a Google sign-in. | Google Cloud |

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

| | Azure | Google Cloud |
| --- | --- | --- |
| **Compute** | Container Apps | Cloud Run services |
| **Sign-in** | Container Apps built-in authentication (Microsoft accounts) | Identity-Aware Proxy (Google accounts) |
| **Secrets** | Key Vault | Secret Manager |
| **Storage** (app files) | Blob Storage | Cloud Storage |
| **Logs** | Log Analytics | Cloud Logging |
| **Alerts** | Slack, Teams, email | Slack, Teams, email |

A web app on Azure reads another app's files (`storage.read`) with `pdt storage read` or `pdt.utils.storage.read_only`, not from a folder at `/pdt/storage/`, because Azure Container Apps cannot mount Blob Storage.

### How a visitor signs in

pdt takes no part in a request. `pdt deploy` sends the sign-in settings to the platform one time, and after that the platform's own sign-in stands in front of your server. Your server holds no sign-in code. It reads the name of the visitor with `pdt.utils.auth.current_user`.

**Google Cloud.** Identity-Aware Proxy is a Google service. It runs in Google's network, and a request reaches your container only after it passes.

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

**Azure.** Container Apps built-in authentication is Microsoft's code. Azure adds it as a second container to each instance of the app and runs it. It is not in your image, and it does not come from pdt.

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
    Note over A: Token check: signature, tenant, application, groups. Fail: 403
    A-->>B: 302 to / with a session cookie
    B->>A: GET / with the cookie
    A->>S: GET / + X-MS-CLIENT-PRINCIPAL-NAME
    S-->>B: 200, the page
```
