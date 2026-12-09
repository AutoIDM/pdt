# Types of apps

An app's profile sets which services pdt picks for it on each cloud.

| Profile | What it is | Where it runs |
| --- | --- | --- |
| `job` | A script that runs on a schedule and exits. The default. | AWS, Azure, Google Cloud, Windows |
| `web` | An HTTP server behind a Google or Microsoft sign-in. | Azure, Google Cloud |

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
| **Sign-in** | Container Apps built-in authentication (Microsoft accounts) | Identity-Aware Proxy (Google accounts, or Microsoft accounts through Workforce Identity Federation) |
| **Secrets** | Key Vault | Secret Manager |
| **Storage** (app files) | Blob Storage | Cloud Storage |
| **Logs** | Log Analytics | Cloud Logging |
| **Alerts** | Slack, Teams, email | Slack, Teams, email |

A web app on Azure cannot read another app's files yet (`storage.read`).

### How a visitor signs in with Microsoft on Google Cloud

Identity-Aware Proxy (IAP) is a Google service. With `web.auth.provider: microsoft`, IAP uses Workforce Identity Federation, a Google service that accepts the sign-in of another identity provider. `pdt deploy` creates a workforce pool with a provider for your Microsoft Entra tenant. IAP checks the IAM roles: `allowed_domains` admits the member accounts of the tenant, and `allowed_groups` admits the members of each Entra security group.

```mermaid
sequenceDiagram
    participant B as Browser (the visitor)
    participant P as Identity-Aware Proxy (Google's service)
    participant W as Workforce Identity Federation (Google's service)
    participant E as Microsoft Entra (Microsoft's service)
    participant S as Your server (your container)
    B->>P: GET / (no session)
    P-->>B: 302 to the sign-in page of the workforce pool
    B->>W: Open the sign-in page
    W-->>B: 302 to the tenant sign-in page
    B->>E: The visitor signs in
    E-->>B: 302 to the callback of the workforce pool with a code
    B->>W: Return with the code
    W->>E: Exchange the code, with the client secret
    E-->>W: An ID token with the account type and the groups
    W-->>B: 302 back to the app
    B->>P: Return with the sign-in of the workforce pool
    Note over P: IAM check: a role by account type or by group. No role: 403
    P->>S: GET / + signed token (X-Goog-IAP-JWT-Assertion)
    S-->>B: 200, the page
```
