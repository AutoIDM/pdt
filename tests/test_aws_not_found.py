import pytest
from botocore.exceptions import ClientError

from pdt.deploy_aws import not_found


@pytest.mark.parametrize("code, message, expected", [
    ("ClientException", "Unable to describe task definition.", True),
    ("ClientException", "Job queue pdt does not exist", True),
    ("ClientException", "Invalid revision number.", False),
    ("ResourceNotFoundException", "", True),
])
def test_not_found(code, message, expected):
    error = ClientError({"Error": {"Code": code, "Message": message}}, "Describe")
    assert not_found(error) is expected
