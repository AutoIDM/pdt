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
| **Sign-in** | [Container Apps built-in authentication](https://learn.microsoft.com/en-us/azure/container-apps/authentication) (Microsoft or Google accounts) | [Identity-Aware Proxy](https://cloud.google.com/iap/docs/concepts-overview) (Google accounts) |
| **Secrets** | Key Vault | Secret Manager |
| **Storage** (app files) | Blob Storage | Cloud Storage |
| **Logs** | Log Analytics | Cloud Logging |
| **Alerts** | Slack, Teams, email | Slack, Teams, email |

Azure web apps read another app's files (`storage.read`) on demand with `pdt storage <app> ls|get` or `pdt.utils.storage.read_only` rather than from `/pdt/storage/`, because Azure Container Apps cannot mount Blob Storage. See [Keeping files between runs](storage.md#how-a-web-app-reads-another-apps-files).

### How sign-in works

`pdt deploy` sets up the cloud platform's sign-in for you, and pdt never sits in the request path. When someone visits your app, the cloud platform signs them in and checks their access before forwarding the request to your server. Your code reads who signed in with `pdt.utils.auth.current_user`. For access rules, client secrets, and consent, see [Who can sign in](settings.md#who-can-sign-in).

**Google Cloud.** [Identity-Aware Proxy](https://cloud.google.com/iap/docs/concepts-overview) runs inside Google's network in front of Cloud Run. It signs visitors in with Google, checks IAM access by domain or group, and forwards approved requests to your container with the visitor's email header.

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

**Azure (`provider: microsoft`).** [Container Apps built-in authentication](https://learn.microsoft.com/en-us/azure/container-apps/authentication) runs Microsoft's sign-in code as a sidecar container alongside each instance of your app, outside your image. During deploy, pdt registers an application in [Microsoft Entra](https://learn.microsoft.com/en-us/azure/container-apps/authentication-entra) and saves a client secret for it in Key Vault. When a visitor signs in, the sidecar exchanges the authorization code with Entra, checks group membership, returns HTTP 403 to unauthorized accounts, and forwards approved requests to your container with the `X-MS-CLIENT-PRINCIPAL` claims header.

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

**Azure (`provider: google`).** Built-in authentication uses the same sidecar container, but sends visitors to Google instead of Microsoft Entra. Because the sidecar checks neither domains nor groups for Google sign-in, Google's Internal audience setting on your Google OAuth client controls who can enter. The sidecar verifies the ID token with the client secret stored in Key Vault and forwards approved requests to your container with `X-MS-CLIENT-PRINCIPAL`.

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
