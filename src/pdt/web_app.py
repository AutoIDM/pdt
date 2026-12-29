"""A web app: an HTTP server behind the platform's sign-in.

The app is any container that listens on the port in `web.port` (PDT_PORT), or a
`run.py` that does. It needs no sign-in code. The platform's own gate stands in
front of it and lets no request through until the visitor signed in: Identity-Aware
Proxy on Cloud Run, built-in authentication on Azure Container Apps. `web.auth.provider`
names where visitors sign in (`google` on Google Cloud, `microsoft` on Azure). A
web app is never open to everyone: `pdt validate` requires a provider and at least
one of `web.auth.allowed_domains` and `web.auth.allowed_groups`. The gate sets a
header with the visitor's email, and the
app may ignore it.

`web.auth.allowed_domains` and `web.auth.allowed_groups` say who may enter.

`web.domain` serves the app at a host name of the user's own as well as at the platform's URL,
behind the same sign-in, on the clouds in DOMAIN_PROVIDERS: a Cloud Run domain mapping on Google
Cloud. Azure has no such step in pdt yet. The deploy prints the DNS record the user adds; pdt
edits no DNS zone.

The app's `resources:` sizes each instance, as it sizes a job (pdt.sizes). `web.timeout` (seconds
a request may take), `web.min_instances`, `web.max_instances`, and `web.concurrency` (requests
one instance serves at once) are what only a web app has: timeout takes the cloud's default
(pdt.providers) and the others SCALE_DEFAULTS when not set. Azure Container Apps stops a
request after 240 seconds, so there `timeout` takes that value and no other.

`storage.read` names the apps whose files this app may read. The deployed app
finds each one's folder read-only under STORAGE_READ_DIR/<app>/, the way the
platform does it best (a Cloud Storage volume on Cloud Run), and the folder URLs
in PDT_STORAGE_READ_URLS. Azure Container Apps cannot mount Blob Storage, so there the
app has no such folder: it reads each file with `pdt storage <app> ls|get` or
`pdt.utils.storage.read_only`, which work on every provider.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from pdt import providers, sizes
from pdt.providers.cloud import Web
from pdt.sizes import Size

# How a deployed web app scales when web: does not say. Its timeout, when not set, is the
# cloud's (pdt.providers).
SCALE_DEFAULTS = {"min_instances": 0, "max_instances": 3, "concurrency": 80}
WEB_KEYS = {"port", "health_path", "auth", "timeout", "domain", *SCALE_DEFAULTS}
AUTH_KEYS = {"provider", "allowed_domains", "allowed_groups", "allowed_users", "external_accounts"}
# The deployer's own OAuth client for IAP on Google Cloud, never given to the app.
# Its id lives in platform.oauth_client_id (or PDT_GOOGLE_OAUTH_CLIENT_ID in .env),
# and its secret lives strictly in .env as PDT_GOOGLE_OAUTH_CLIENT_SECRET.
ENV_OAUTH_CLIENT_ID = "PDT_GOOGLE_OAUTH_CLIENT_ID"
ENV_OAUTH_CLIENT_SECRET = "PDT_GOOGLE_OAUTH_CLIENT_SECRET"
CONCURRENCY_MAX = 1000
AUTH_PROVIDERS = ("google", "microsoft")
DEFAULT_PORT = 8080
DEFAULT_HEALTH_PATH = "/"
# The providers that can run this profile today. The others are refused at validation
# time, so a deploy never gets as far as the cloud.
PROVIDERS = tuple(provider for provider, cloud in providers.CLOUDS.items() if cloud.web)
# The clouds where pdt can serve a web app at a domain of the user's own (web.domain).
DOMAIN_PROVIDERS = tuple(provider for provider, cloud in providers.CLOUDS.items()
                         if cloud.web and cloud.web.custom_domain)
# One label of a host name: letters, digits, and hyphens, no hyphen at either end.
DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Which sign-in gate each (provider, web.auth.provider) pair gets.
GATES = {
    ("google-cloud", "google"): "Identity-Aware Proxy",
    ("azure", "microsoft"): "Container Apps built-in authentication",
}

# A new app has no use to measure yet. These defaults come from the first web app pdt ran:
# each visit starts an instance (a cold start), serves about 3 requests, and bills about 7 s.
VISITS_A_WEEKDAY = 20
VISITS_A_WEEKEND_DAY = 2
SECONDS_A_VISIT = 7
REQUESTS_A_VISIT = 3
WEEKDAYS_A_MONTH = 21.7
WEEKEND_DAYS_A_MONTH = 8.7
MONTH_SECONDS = 730 * 3600

# What the app reads.
ENV_PORT = "PDT_PORT"
# Set only by `pdt run` with sign-in, to 127.0.0.1: the address the app listens on, so that
# only pdt's sign-in reaches it. Deployed, it is unset and the app listens on 0.0.0.0.
ENV_HOST = "PDT_HOST"
ENV_URL = "PDT_URL"
ENV_STORAGE_READ_DIR = "PDT_STORAGE_READ_DIR"
# Where the deployed app finds a read-only copy of each `storage.read` app's files.
STORAGE_READ_DIR = "/pdt/storage"


def auth_provider(app: dict) -> str:
    """`google` or `microsoft`."""
    return str(app["auth"].get("provider") or "")


def gate(app: dict, provider: str) -> str:
    """The sign-in gate this platform puts in front of the app."""
    return GATES.get((provider, auth_provider(app)), "")


def external_accounts(app: dict) -> bool:
    """Whether web.auth.external_accounts is true: the app admits Google accounts from outside
    the Google Cloud project's organization."""
    return app["auth"].get("external_accounts") is True


def oauth_client_id(app: dict) -> str:
    """The OAuth client ID for Google Cloud IAP: platform.oauth_client_id, else
    PDT_GOOGLE_OAUTH_CLIENT_ID from the environment."""
    from_config = app["platform"].get("oauth_client_id")
    if isinstance(from_config, str) and from_config.strip():
        return from_config.strip()
    return os.environ.get(ENV_OAUTH_CLIENT_ID, "").strip()


def oauth_problems(app: dict) -> list[str]:
    """OAuth client checks that depend on .env (run by `pdt validate` after load_env)."""
    provider = app["platform"].get("provider") or ""
    if app["app_profile"] != "web" or provider != "google-cloud" or not gate(app, provider):
        return []
    client_id = oauth_client_id(app)
    secret = os.environ.get(ENV_OAUTH_CLIENT_SECRET, "").strip()
    if client_id and not secret:
        source = ("platform.oauth_client_id"
                  if isinstance(app["platform"].get("oauth_client_id"), str)
                  and app["platform"]["oauth_client_id"].strip()
                  else ENV_OAUTH_CLIENT_ID)
        return [f"{ENV_OAUTH_CLIENT_SECRET} is not set in .env; {source} needs its client secret "
                f"in .env as {ENV_OAUTH_CLIENT_SECRET}"]
    if secret and not client_id:
        return [f"{ENV_OAUTH_CLIENT_SECRET} is set in .env, but platform.oauth_client_id is not "
                f"set in pdt.yml (and {ENV_OAUTH_CLIENT_ID} is not set in .env)"]
    if external_accounts(app) and not client_id:
        return ["web.auth.external_accounts requires your own Google OAuth client: set "
                f"platform.oauth_client_id in pdt.yml and {ENV_OAUTH_CLIENT_SECRET} in .env, "
                f"or run `pdt deploy {app['name']}` to set it up"]
    return []


@dataclass(frozen=True)
class Service:
    """How a deployed web app runs: the size of each instance, and the web: keys of its scale
    and timeout, with each key it does not set filled in."""

    size: Size
    timeout: int
    min_instances: int
    max_instances: int
    concurrency: int


def limits(provider: str) -> Web | None:
    """What only a web app has on `provider`; None where pdt runs no web app yet."""
    cloud = providers.CLOUDS.get(provider)
    return cloud.web if cloud else None


def _scale(app: dict, web: Web) -> dict:
    return {**SCALE_DEFAULTS, "timeout": web.default_timeout,
            **{key: app["web"][key] for key in ("timeout", *SCALE_DEFAULTS) if key in app["web"]}}


def service(app: dict, provider: str) -> Service:
    """How the app runs on `provider`, a cloud in PROVIDERS."""
    web = limits(provider)
    assert web, f"no web app runs on the {provider} provider"
    scale = _scale(app, web)
    return Service(size=sizes.size(app, provider), timeout=scale["timeout"],
                   min_instances=scale["min_instances"], max_instances=scale["max_instances"],
                   concurrency=scale["concurrency"])


def scale_problems(app: dict, where: str, provider: str) -> list[str]:
    """The problems of web.timeout and the web: keys of the app's scale on `provider`."""
    from pdt import config

    web = limits(provider)
    if web is None:
        return []
    scale, problems = _scale(app, web), []

    def whole(key: str, low: int, high: int) -> bool:
        number = scale[key]
        if isinstance(number, bool) or not isinstance(number, int) or not low <= number <= high:
            problems.append(f"{where}: web.{key} must be a whole number from {low} to {high}")
            return False
        return True

    if len(web.timeout) == 1:
        if scale["timeout"] != web.timeout[0]:
            problems.append(f"{where}: web.timeout: on {config.STORE_NAMES[provider]} a request "
                            f"may take {web.timeout[0]} seconds, and no setting changes that; "
                            "remove the key")
    else:
        whole("timeout", web.timeout[0], web.timeout[-1])
    whole("concurrency", 1, CONCURRENCY_MAX)
    if whole("max_instances", 1, web.max_instances) & whole("min_instances", 0, web.max_instances):
        if scale["min_instances"] > scale["max_instances"]:
            problems.append(f"{where}: web.min_instances must not be more than max_instances")
    return problems


def domain(app: dict) -> str:
    """web.domain, the host name the app answers at besides the platform's own URL, or ""."""
    return str(app["web"].get("domain") or "")


def domain_problem(value: object) -> str:
    """Why `value` is no host name such as dashboards.example.com, or ""."""
    if not isinstance(value, str) or not value:
        return "must be a host name, such as dashboards.example.com"
    if "/" in value or ":" in value:
        return (f"{value} must be a host name alone, such as dashboards.example.com, with no "
                "https:// and no path or port")
    if value != value.lower():
        return f"write {value} in lower case: {value.lower()}"
    labels = value.split(".")
    if (len(labels) < 2 or len(value) > 253
            or not all(DOMAIN_LABEL.fullmatch(label) for label in labels)):
        return (f"{value} is not a host name: it needs at least one dot, and each part between "
                "dots holds only letters, digits, and hyphens")
    return ""


def port(app: dict) -> int:
    return int(app["web"].get("port", DEFAULT_PORT))


def health_path(app: dict) -> str:
    return str(app["web"].get("health_path", DEFAULT_HEALTH_PATH))


def _names(value, what: str, where: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        return [f"{where}: {what} must be a list of names"]
    return []


def problems(app: dict, provider: str) -> list[str]:
    from pdt import config

    name = app["name"]
    where = f"{name}/{config.APP_FILE}"
    problems = []
    if provider in config.PROVIDERS and provider not in PROVIDERS:
        problems.append(f"{name}: app_profile: web is not yet available on the {provider} "
                        f"provider; it runs on {', '.join(PROVIDERS)}")
    if app["schedule"] is not None:
        problems.append(f"{name}: schedule: a web app runs all the time; remove the key")
    if app.get("job"):
        problems.append(f"{name}: job: only an app with app_profile: job uses this section; "
                        "remove it")
    web, auth = app["web"], app["auth"]
    problems.extend(config.key_problems(f"{where}: web", web, WEB_KEYS))
    problems.extend(config.key_problems(f"{where}: web.auth", auth, AUTH_KEYS))
    port = web.get("port", DEFAULT_PORT)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        problems.append(f"{where}: web.port must be a number from 1 to 65535")
    path = web.get("health_path", DEFAULT_HEALTH_PATH)
    if not isinstance(path, str) or not path.startswith("/"):
        problems.append(f"{where}: web.health_path must be a path that starts with /")
    chosen = auth.get("provider")
    if chosen not in AUTH_PROVIDERS:
        problems.append(f"{where}: web.auth.provider must be {' or '.join(AUTH_PROVIDERS)}")
    elif provider in PROVIDERS and (provider, chosen) not in GATES:
        problems.append(f"{where}: web.auth.provider: {chosen} sign-in is not yet available on the "
                        f"{provider} provider; it works with "
                        + ", ".join(sorted(p for (prov, p) in GATES if prov == provider)))
    problems.extend(_names(auth.get("allowed_domains"), "allowed_domains", f"{where}: web.auth"))
    problems.extend(_names(auth.get("allowed_groups"), "allowed_groups", f"{where}: web.auth"))
    problems.extend(_names(auth.get("allowed_users"), "allowed_users", f"{where}: web.auth"))
    external = auth.get("external_accounts")
    if external is not None and not isinstance(external, bool):
        problems.append(f"{where}: web.auth.external_accounts must be true or false")
    elif external is True and provider == "azure":
        problems.append(f"{where}: web.auth.external_accounts is not yet available on the azure "
                        "provider")
    if (not auth.get("allowed_domains") and not auth.get("allowed_groups")
            and not auth.get("allowed_users")):
        problems.append(f"{where}: web.auth: list who may enter in allowed_domains, "
                        "allowed_groups, or allowed_users")
    if "domain" in web:
        wrong = domain_problem(web["domain"])
        if wrong:
            problems.append(f"{where}: web.domain {wrong}")
        elif provider in PROVIDERS and provider not in DOMAIN_PROVIDERS:
            problems.append(f"{where}: web.domain: a custom domain is not yet available on the "
                            f"{provider} provider; it works on {', '.join(DOMAIN_PROVIDERS)}. "
                            "Remove the key, and use the address the deploy prints")
    problems.extend(scale_problems(app, where, provider))
    return problems
