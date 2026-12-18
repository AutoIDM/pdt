"""What pdt knows about each cloud, in one small module per cloud provider.

Each module fills in one `Cloud` (pdt.providers.cloud): the sizes a job may have there, what a
web app may have there (or None when pdt runs no web app there yet), and the checks of the
`platform:` values only that cloud takes. `pdt validate` reads them in the pdt process, and the
deploy scripts import them too, so a cloud's facts live once, and provider-neutral code asks
`CLOUDS[provider]` instead of branching on the provider's name.

A module here imports only the standard library. A provider's SDK (`boto3`, `azure-cli`) stays
in the script header of its `deploy_<provider>.py`, so `pdt validate` never needs it;
tests/test_provider_facts.py fails on any other import.
"""

from __future__ import annotations

from pdt.providers import aws, azure, google_cloud
from pdt.providers.cloud import Cloud

# Every cloud provider, by its `platform.provider` name, in the order of config.PROVIDERS.
# `windows` runs the app on this PC and has no cloud.
CLOUDS: dict[str, Cloud] = {"google-cloud": google_cloud.CLOUD, "azure": azure.CLOUD,
                            "aws": aws.CLOUD}
