import pytest

from conftest import plain
from pdt.deploy import DECLINED
from pdt.deploy_common import DEPLOY_TAG
from pdt import deploy_aws_batch as batch_deploy
from pdt.deploy_aws_batch import (
    COMPUTE_ENVIRONMENT, SECURITY_GROUP, ensure_compute_environment, ensure_security_group,
    find_security_group,
)

MANAGED_TAGS = [{"Key": "managed-by", "Value": "pdt"}]


class FakeEc2:
    def __init__(self, groups=()):
        self.groups = list(groups)
        self.created = []

    def describe_vpcs(self, Filters):
        return {"Vpcs": [{"VpcId": "vpc-1"}]}

    def describe_subnets(self, Filters):
        return {"Subnets": [{"SubnetId": "subnet-b"}, {"SubnetId": "subnet-a"}]}

    def describe_security_groups(self, Filters):
        return {"SecurityGroups": self.groups}

    def create_security_group(self, **kwargs):
        self.created.append(kwargs)
        return {"GroupId": "sg-new"}


class FakeBatch:
    def __init__(self, groups=None):
        self.environment = None if groups is None else self.item(groups)
        self.calls = []

    def item(self, groups):
        return {"computeEnvironmentName": "pdt", "computeEnvironmentArn": "arn:ce/pdt",
                "status": "VALID", "state": "ENABLED", "tags": {"managed-by": "pdt"},
                "computeResources": {"type": "FARGATE", "securityGroupIds": groups}}

    def describe_compute_environments(self, computeEnvironments):
        return {"computeEnvironments": [self.environment] if self.environment else []}

    def describe_job_definitions(self, **kwargs):
        return {"jobDefinitions": []}

    def create_compute_environment(self, **kwargs):
        self.calls.append(("create", kwargs["computeResources"]["securityGroupIds"]))
        self.environment = self.item(kwargs["computeResources"]["securityGroupIds"])

    def update_compute_environment(self, computeEnvironment, computeResources):
        self.calls.append(("update", computeResources["securityGroupIds"]))
        self.environment = self.item(computeResources["securityGroupIds"])


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(batch_deploy, "BATCH_WAIT_DELAYS", (0, 0))


def test_a_missing_group_is_created_tagged_with_no_inbound_rules():
    ec2 = FakeEc2()
    assert find_security_group(ec2, "vpc-1") is None
    assert ensure_security_group(ec2, "vpc-1", None) == "sg-new"
    [created] = ec2.created
    assert created["GroupName"] == SECURITY_GROUP
    assert created["VpcId"] == "vpc-1"
    assert created["TagSpecifications"] == [{"ResourceType": "security-group", "Tags": [
        {"Key": "managed-by", "Value": "pdt"}, {"Key": "shared", "Value": "true"}]}]


def test_an_existing_pdt_group_is_used_as_it_is():
    ec2 = FakeEc2([{"GroupId": "sg-pdt", "Tags": MANAGED_TAGS}])
    group = find_security_group(ec2, "vpc-1")
    assert ensure_security_group(ec2, "vpc-1", group) == "sg-pdt"
    assert ec2.created == []


def test_a_same_named_group_pdt_did_not_create_stops_the_deploy():
    ec2 = FakeEc2([{"GroupId": "sg-theirs", "Tags": []}])
    with pytest.raises(SystemExit):
        ensure_security_group(ec2, "vpc-1", find_security_group(ec2, "vpc-1"))


def test_a_new_compute_environment_starts_on_the_pdt_group():
    batch = FakeBatch()
    assert ensure_compute_environment(batch, ["subnet-a"], "sg-pdt", move=False) == "arn:ce/pdt"
    assert batch.calls == [("create", ["sg-pdt"])]


def test_an_environment_on_the_default_group_moves_to_the_pdt_group_in_place():
    batch = FakeBatch(["sg-default"])
    assert ensure_compute_environment(batch, ["subnet-a"], "sg-pdt", move=True) == "arn:ce/pdt"
    assert batch.calls == [("update", ["sg-pdt"])]


@pytest.fixture
def plan(monkeypatch):
    shown = []

    def confirm(actions, assume_yes, estimate):
        shown.extend(plain(actions))
        return False

    for name, value in {
        "build_in_cloud": lambda app, builder, image_platform: False,
        "ensure_session": lambda app: None,
        "aws_settings": lambda app, session: ("123456789012", "us-east-1"),
        "preflight": lambda *args: ("123456789012", lambda: None),
        "gather_secrets": lambda app: {},
        "target_labels": lambda *args: {DEPLOY_TAG: "0" * 32},
        "job_target": lambda *args: {DEPLOY_TAG: "0" * 32},
        "reads_registration": lambda: False,
        "registration_secrets": lambda current: {},
        "cost_estimate_for": lambda *args: None,
        "resource_exists": lambda *args, **kwargs: False,
        "confirm": confirm,
    }.items():
        monkeypatch.setattr(batch_deploy, name, value)
    monkeypatch.setattr(batch_deploy.console, "warn", lambda message: None)

    def run(ec2, batch):
        clients = {"ec2": ec2, "batch": batch, "logs": None, "scheduler": None,
                   "secretsmanager": None, "sts": None, "iam": None}
        monkeypatch.setattr(batch_deploy, "batch_clients", lambda session: clients)
        app = {"name": "my-app", "storage": False, "storage_read": [], "schedule": "0 6 * * *",
               "timezone": "UTC", "dir": ".", "pause": False}
        assert batch_deploy.deploy(app, assume_yes=False) == DECLINED
        return [line for line in shown if "security group" in line]
    return run


CREATE_LINE = (f"create security group {SECURITY_GROUP} (no inbound rules, all outbound) "
               "in default VPC vpc-1")


@pytest.mark.parametrize("groups, environment, expected", [
    ((), None, [CREATE_LINE]),
    ((), ["sg-default"], [CREATE_LINE, f"move Batch compute environment {COMPUTE_ENVIRONMENT.name} "
                                       f"from security group sg-default to {SECURITY_GROUP}"]),
    (({"GroupId": "sg-pdt", "Tags": MANAGED_TAGS},), ["sg-pdt"],
     [f"use security group {SECURITY_GROUP} (sg-pdt) in default VPC vpc-1"]),
])
def test_the_plan_names_the_security_group_action(plan, groups, environment, expected):
    assert plan(FakeEc2(groups), FakeBatch(environment)) == expected
