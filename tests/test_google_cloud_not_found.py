import pytest

from pdt.deploy_google_cloud import not_found


@pytest.mark.parametrize("stderr, missing", [
    ("ERROR: (gcloud.run.jobs.describe) Cannot find job [pdt-app].", True),
    ("ERROR: (gcloud.secrets.describe) NOT_FOUND: Secret [x] not found.", True),
    ("ERROR: (gcloud.run.jobs.describe) PERMISSION_DENIED", False),
])
def test_only_a_not_found_wording_counts_as_not_found(stderr, missing):
    assert not_found(stderr) is missing
