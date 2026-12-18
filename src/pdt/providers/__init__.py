"""What pdt knows about each cloud, in one small module per cloud provider.

A module here holds the facts and rules of one cloud that pdt needs before, or without, running
that provider's deploy script: the sizes a job or a web app may have there, and the checks of a
value only that cloud takes (an AWS account ID, an Azure environment). `pdt validate` reads
them in the pdt process, and the deploy scripts import them too, so each fact lives once.

A module here imports only the standard library. A provider's SDK (`boto3`, `azure-cli`) stays
in the script header of its `deploy_<provider>.py`, so `pdt validate` never needs it;
tests/test_provider_facts.py fails on any other import.
"""

from __future__ import annotations

from types import ModuleType

from pdt.providers import aws, azure, google_cloud

# Every cloud provider, by its `platform.provider` name. `windows` runs the app on this PC and
# has no cloud facts.
CLOUDS: dict[str, ModuleType] = {"aws": aws, "azure": azure, "google-cloud": google_cloud}
