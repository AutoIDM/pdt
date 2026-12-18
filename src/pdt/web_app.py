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

`web.resources` sizes the deployed app: cpu, memory, timeout (seconds a request
may take), min_instances, max_instances, and concurrency (requests one instance
serves at once). Each key that is not set takes RESOURCE_DEFAULTS. Azure Container Apps
gives each vCPU 2 GiB and stops a request after 240 seconds, so there `memory` and
`timeout` take those values and no others.

`storage.read` names the apps whose files this app may read. The deployed app
finds each one's folder read-only under STORAGE_READ_DIR/<app>/, the way the
platform does it best (a Cloud Storage volume on Cloud Run), and the folder URLs
in PDT_STORAGE_READ_URLS. Azure Container Apps cannot mount Blob Storage, so there the
app has no such folder: it reads each file with `pdt storage <app> ls|get` or
`pdt.utils.storage.read_only`, which work on every provider.
"""

from __future__ import annotations

import os

WEB_KEYS = {"port", "health_path", "auth", "resources"}
AUTH_KEYS = {"provider", "allowed_domains", "allowed_groups", "allowed_users", "external_accounts"}
# The deployer's own OAuth client for IAP on Google Cloud, never given to the app.
# Its id lives in platform.oauth_client_id (or PDT_GOOGLE_OAUTH_CLIENT_ID in .env),
# and its secret lives strictly in .env as PDT_GOOGLE_OAUTH_CLIENT_SECRET.
ENV_OAUTH_CLIENT_ID = "PDT_GOOGLE_OAUTH_CLIENT_ID"
ENV_OAUTH_CLIENT_SECRET = "PDT_GOOGLE_OAUTH_CLIENT_SECRET"
# What a deployed web app gets when web.resources does not say.
RESOURCE_DEFAULTS = {"cpu": 1, "memory": "512MiB", "timeout": 300, "min_instances": 0,
                     "max_instances": 3, "concurrency": 80}
# The vCPU counts a Cloud Run instance can have, and the least and the most memory, in MiB,
# each allows (https://docs.cloud.google.com/run/docs/configuring/services/memory-limits).
CPU_MEMORY = {1: (512, 4096), 2: (512, 8192), 4: (2048, 16384), 6: (4096, 24576),
              8: (4096, 32768)}
TIMEOUT_MAX = 3600
CONCURRENCY_MAX = 1000
# Azure Container Apps takes only fixed pairs of vCPU and memory, 2 GiB for each vCPU
# (https://learn.microsoft.com/en-us/azure/container-apps/containers), and at most 2 vCPU in
# an environment with no workload profiles. Its HTTP ingress stops a request after 240 seconds
# (https://learn.microsoft.com/en-us/azure/container-apps/ingress-overview).
AZURE_CPUS = (1, 2)
AZURE_MIB_A_CPU = 2048
AZURE_TIMEOUT = 240
# An app has at most 300 replicas
# (https://learn.microsoft.com/en-us/azure/container-apps/scale-app).
AZURE_INSTANCES_MAX = 300
INSTANCES_MAX = 1000
# Azure removes the last instance 300 seconds after the last request, and bills them
# (https://learn.microsoft.com/en-us/azure/container-apps/scale-app).
AZURE_COOL_DOWN = 300
AUTH_PROVIDERS = ("google", "microsoft")
DEFAULT_PORT = 8080
DEFAULT_HEALTH_PATH = "/"
# The providers that can run this profile today. The others are refused at validation
# time, so a deploy never gets as far as the cloud.
PROVIDERS = ("google-cloud", "azure")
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


def memory_mib(text: str) -> int | None:
    """512 for "512MiB", 2048 for "2GiB"; None for any other text."""
    for unit, size in (("MiB", 1), ("GiB", 1024)):
        number = text[:-len(unit)] if isinstance(text, str) and text.endswith(unit) else ""
        if number.isdigit():
            return int(number) * size
    return None


def resources(app: dict, provider: str = "") -> dict:
    """web.resources with RESOURCE_DEFAULTS filled in. On Azure, `memory` and `timeout` are
    the values Azure gives the cpu count."""
    merged = {**RESOURCE_DEFAULTS, **(app["web"].get("resources") or {})}
    if provider == "azure":
        merged |= {"memory": f"{merged['cpu'] * AZURE_MIB_A_CPU // 1024}GiB",
                   "timeout": AZURE_TIMEOUT}
    return merged


def resource_problems(value, where: str, provider: str = "") -> list[str]:
    from pdt import config

    if value is None:
        return []
    if not isinstance(value, dict):
        return [f"{where}: web.resources must be a mapping"]
    problems = config.key_problems(f"{where}: web.resources", value, set(RESOURCE_DEFAULTS))
    merged = {**RESOURCE_DEFAULTS, **value}

    def whole(key: str, low: int, high: int) -> bool:
        number = merged[key]
        if isinstance(number, bool) or not isinstance(number, int) or not low <= number <= high:
            problems.append(f"{where}: web.resources.{key} must be a whole number from {low} "
                            f"to {high}")
            return False
        return True

    cpu = merged["cpu"]
    if provider == "azure":
        if cpu not in AZURE_CPUS or isinstance(cpu, bool):
            problems.append(f"{where}: web.resources.cpu must be one of "
                            + ", ".join(str(count) for count in AZURE_CPUS)
                            + " on the azure provider")
        elif "memory" in value and memory_mib(value["memory"]) != cpu * AZURE_MIB_A_CPU:
            problems.append(f"{where}: web.resources.memory: on the azure provider {cpu} vCPU "
                            f"always gets {cpu * AZURE_MIB_A_CPU // 1024}GiB; remove the key")
        if "timeout" in value and value["timeout"] != AZURE_TIMEOUT:
            problems.append(f"{where}: web.resources.timeout: on the azure provider a request "
                            f"may take {AZURE_TIMEOUT} seconds, and no setting changes that; "
                            "remove the key")
    else:
        cpu_ok = cpu in CPU_MEMORY and not isinstance(cpu, bool)
        if not cpu_ok:
            problems.append(f"{where}: web.resources.cpu must be one of "
                            + ", ".join(str(count) for count in CPU_MEMORY))
        memory = memory_mib(merged["memory"])
        if memory is None:
            problems.append(f"{where}: web.resources.memory must be a size such as 512MiB or 2GiB")
        elif cpu_ok and not CPU_MEMORY[cpu][0] <= memory <= CPU_MEMORY[cpu][1]:
            low, high = CPU_MEMORY[cpu]
            problems.append(f"{where}: web.resources.memory: {cpu} vCPU needs from "
                            f"{low if low < 1024 else low // 1024}{'MiB' if low < 1024 else 'GiB'} "
                            f"to {high // 1024}GiB")
        whole("timeout", 1, TIMEOUT_MAX)
    whole("concurrency", 1, CONCURRENCY_MAX)
    most = AZURE_INSTANCES_MAX if provider == "azure" else INSTANCES_MAX
    if whole("max_instances", 1, most) & whole("min_instances", 0, most):
        if merged["min_instances"] > merged["max_instances"]:
            problems.append(f"{where}: web.resources.min_instances must not be more than "
                            "max_instances")
    return problems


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
    problems.extend(resource_problems(web.get("resources"), where, provider))
    return problems
