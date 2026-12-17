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

A web app runs an HTTP server in your cloud account behind the platform's own sign-in gate. Neither pdt nor your container image runs sign-in code.

| | Azure | Google Cloud |
| --- | --- | --- |
| **Compute** | Container Apps | Cloud Run services |
| **Sign-in** | [Container Apps built-in authentication](https://learn.microsoft.com/en-us/azure/container-apps/authentication) (Microsoft accounts) | [Identity-Aware Proxy](https://cloud.google.com/iap/docs/concepts-overview) (Google accounts, or Microsoft accounts through Workforce Identity Federation) |
| **Secrets** | Key Vault | Secret Manager |
| **Storage** (app files) | Blob Storage | Cloud Storage |
| **Logs** | Log Analytics | Cloud Logging |
| **Alerts** | Slack, Teams, email | Slack, Teams, email |

Azure web apps read another app's files (`storage.read`) on demand with `pdt storage <app> ls|get` or `pdt.utils.storage.read_only` rather than from `/pdt/storage/`, because Azure Container Apps cannot mount Blob Storage. See [Keeping files between runs](storage.md#how-a-web-app-reads-another-apps-files).

### How sign-in works

`pdt deploy` sets up the cloud platform's sign-in for you, and pdt never sits in the request path. When someone visits your app, the cloud platform signs them in and checks their access before forwarding the request to your server. Your code reads who signed in with `pdt.utils.auth.current_user`. For access rules, client secrets, and consent, see [Who can sign in](settings.md#who-can-sign-in).

**Google Cloud (`provider: google`).** [Identity-Aware Proxy](https://cloud.google.com/iap/docs/concepts-overview) runs inside Google's network in front of Cloud Run. It signs visitors in with Google, checks IAM access by domain or group, and forwards approved requests to your container with the visitor's email header.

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

**Google Cloud (`provider: microsoft`).** Identity-Aware Proxy uses [Workforce Identity Federation](https://cloud.google.com/iap/docs/use-workforce-identity-federation) to accept sign-in from Microsoft Entra. `pdt deploy` creates a workforce pool pointing at your Entra tenant and registers an Entra application for it. Identity-Aware Proxy checks IAM roles so `allowed_domains` admits tenant members and `allowed_groups` admits members of each listed Entra security group.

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

**Azure.** [Container Apps built-in authentication](https://learn.microsoft.com/en-us/azure/container-apps/authentication) runs Microsoft's sign-in code as a sidecar container alongside each instance of your app, outside your image. During deploy, pdt registers an application in [Microsoft Entra](https://learn.microsoft.com/en-us/azure/container-apps/authentication-entra) and saves a client secret for it in Key Vault. When a visitor signs in, the sidecar exchanges the authorization code with Entra, checks group membership, returns HTTP 403 to unauthorized accounts, and forwards approved requests to your container with the `X-MS-CLIENT-PRINCIPAL` claims header.

All apps and jobs in the same Container Apps environment share one network. If you run untrusted workloads in the same subscription, see [Azure environment trust boundary](platforms.md#azure-environment-trust-boundary).

```mermaid
sequenceDiagram
    participant B as Browser (the visitor)
    participant A as Sign-in container (Microsoft's code)
    participant E as Microsoft Entra (Microsoft's service)
    participant S as Your server (your container)
    B->>A: GET / (no session)
    A-->>B: 302 to the tenant sign-in page (401 if not a browser)
    B->>E: The visitor signs in
    E-->>B: A page that posts a code and an ID token to the app
    B->>A: POST /.auth/login/aad/callback with the code and the ID token
    A->>E: Exchange the code, with the client secret
    E-->>A: The visitor's tokens
    Note over A: Token check: signature, tenant, application, groups. No permitted group: 403
    A-->>B: 302 to / with a session cookie
    B->>A: GET / with the cookie
    A->>S: GET / + X-MS-CLIENT-PRINCIPAL (the visitor's claims)
    S-->>B: 200, the page
```
