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
| **Sign-in** | [Container Apps built-in authentication](https://learn.microsoft.com/en-us/azure/container-apps/authentication) (Microsoft accounts) | [Identity-Aware Proxy](https://cloud.google.com/iap/docs/concepts-overview) (Google accounts) |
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

### Custom domains

Every web app gets an address from its cloud, such as `https://pdt-dashboards-123456789.us-east4.run.app/`. That works, but it is long and names the cloud, not your company. Set `web.domain` to serve the app at a host name of your own as well, such as `dashboards.example.com`, behind the same sign-in:

```yaml
# dashboards/pdt.yml
app_profile: web
web:
  domain: dashboards.example.com
  auth:
    provider: google
    allowed_groups: [sales@example.com]
```

Then run `pdt deploy dashboards`. The cloud's own address keeps working too.

| Provider | Custom domain | How |
| --- | --- | --- |
| Google Cloud | Yes | A [Cloud Run domain mapping](https://docs.cloud.google.com/run/docs/mapping-custom-domains), at no extra cost. |
| Azure | Not yet | `pdt validate` rejects `web.domain`. Use the address the deploy prints. |
| AWS, Windows | No | pdt runs no web app there. |

**Google Cloud.** The deploy maps the domain to the app's Cloud Run service and then prints the DNS record to add at your DNS host, usually one `CNAME` record pointing the name at `ghs.googlehosted.com.`. pdt does not edit your DNS, because your DNS host may be anywhere. Once the record is in place, Google issues a certificate for the domain by itself, usually within 15 minutes and at most in 24 hours; until then the domain answers with errors and the app stays at its `run.app` address. Nothing needs another deploy.

Each deploy, including one that finds the app unchanged, reports where the domain stands, step by step, so run `pdt deploy <app>` again after you add the record:

1. **DNS.** Either "set up properly", or what is wrong and the record to add.
2. **Certificate.** Whether Google has issued it, in Google's own words, with a link to Cloud Run's custom domains page in the Cloud console, where Google shows its own DNS and certificate checks. An interactive deploy then offers to wait for it, checking every 15 seconds for up to 30 minutes; Ctrl+C stops the wait, not the deploy, which is already done. A deploy with `--yes` or no terminal does not wait.
3. **Live.** Once the certificate is on, pdt visits `https://<web.domain>/` as a visitor who is not signed in, and expects Identity-Aware Proxy to send it to Google's sign-in. It warns if the app answers instead.

For the DNS step, pdt asks public DNS ([Google Public DNS](https://developers.google.com/speed/public-dns/docs/doh), over HTTPS) rather than this computer's cache, because public DNS is what Google's certificate authority sees. It says whether the record is there and right, whether a DNS host proxies the name (as Cloudflare's orange cloud does, which keeps Google from issuing the certificate), and whether a `CAA` record keeps Google's certificate authorities (`pki.goog`, `letsencrypt.org`) out.

Identity-Aware Proxy guards the domain exactly as it guards the `run.app` address, and the app's `PDT_URL` holds `https://<web.domain>/`.

Google maps a domain only for a Google account that has proved it owns the domain in [Google Search Console](https://search.google.com/search-console/welcome), once per domain. Verifying `example.com` covers every name under it, such as `dashboards.example.com`. When the account you deploy with has not verified it, an interactive `pdt deploy` shows the steps, opens Search Console, and waits while you add the TXT record it asks for; a deploy with `--yes` or no terminal stops with the same steps before it changes anything. Verification belongs to one Google account, so a deploy from another account (a coworker, or a service account in CI) needs that account added as an owner of the property in Search Console.

Remove `web.domain` and deploy again to unmap the domain; `pdt destroy` unmaps it too. pdt only removes mappings it made.

Know before you use it:

- Cloud Run domain mappings are a Google **Preview** feature. Google says they can add latency and does not recommend them for production. For an internal dashboard that is usually fine. If it is not for you, put a [load balancer](https://docs.cloud.google.com/run/docs/mapping-custom-domains) in front of the service yourself; pdt does not manage one.
- Domain mappings work only in [some regions](https://docs.cloud.google.com/run/docs/locations). In other regions the deploy stops with Google's reason.

| Scenario | What happens | What to do |
| --- | --- | --- |
| The deploying account has not verified the domain | An interactive deploy walks you through Search Console; a non-interactive deploy stops before any change. | Verify the domain (or a domain it belongs to) in Search Console as the deploying account, then deploy again. |
| The domain is already mapped to another service, or by hand | The deploy stops before any change and names the service. | Remove that mapping in the Cloud console, or choose another domain. |
| The DNS record is missing or wrong | The domain does not answer. The deploy says what public DNS holds instead and prints the record again. | Add the record exactly as printed, then run `pdt deploy <app>` again to check it. |
| The DNS host proxies the name (Cloudflare's orange cloud) | Public DNS shows the proxy's addresses, so Google cannot issue the certificate. The deploy says so. | Turn the proxy off for that name, so it is "DNS only". |
| A `CAA` record leaves out Google's certificate authorities | Google cannot issue the certificate. The deploy names the authorities the record allows. | Add a `CAA` record `0 issue "pki.goog"` next to the ones you have. |
| Public DNS is out of reach (a network that blocks `dns.google`) | The deploy says it could not check and prints the record. | Check the record yourself with `nslookup <domain>`. |
| The certificate is still pending after 24 hours while the deploy finds no DNS problem | Google keeps retrying. | Remove the mapping (remove `web.domain`, deploy), add it back, and deploy again. |
| Someone deleted the mapping in the console | The next deploy of an unchanged app skips it. | Run `pdt deploy <app> --force`. |
