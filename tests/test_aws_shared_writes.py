import json

import pytest
from botocore.exceptions import ClientError

from pdt import deploy_aws
from pdt import deploy_aws_batch as batch_deploy

MANAGED = [{"Key": "managed-by", "Value": "pdt"}]
STATEMENTS = [{"Effect": "Allow", "Action": ["s3:GetObject"], "Resource": "arn:aws:s3:::b/*"}]


def client_error(code: str, message: str = "") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "Call")


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    monkeypatch.setattr(deploy_aws.time, "sleep", lambda seconds: None)


class FakeIam:
    """One role as boto3 returns it: both policies decoded to mappings."""

    def __init__(self, trust="ecs-tasks.amazonaws.com", policy=STATEMENTS, exists=True,
                 created_by_other=False, busy=0):
        self.role = {"RoleName": "pdt-my-app-job", "Arn": "arn:role", "Tags": MANAGED,
                     "AssumeRolePolicyDocument": json.loads(deploy_aws.trust_policy(trust))}
        self.policy = {"Version": "2012-10-17", "Statement": policy}
        self.exists = exists
        self.created_by_other = created_by_other
        self.busy = busy
        self.writes = []

    def get_role(self, RoleName):
        if not self.exists:
            raise client_error("NoSuchEntity")
        return {"Role": self.role}

    def create_role(self, **kwargs):
        if self.created_by_other:
            self.exists = True
            raise client_error("EntityAlreadyExists")
        self.writes.append("create_role")
        self.exists = True
        return {"Role": self.role}

    def update_assume_role_policy(self, RoleName, PolicyDocument):
        self.writes.append("update_assume_role_policy")

    def list_role_policies(self, RoleName):
        return {"PolicyNames": ["pdt-job"] if self.exists and self.policy else []}

    def get_role_policy(self, RoleName, PolicyName):
        return {"PolicyDocument": self.policy}

    def put_role_policy(self, RoleName, PolicyName, PolicyDocument):
        if self.busy:
            self.busy -= 1
            raise client_error("ConcurrentModification")
        self.writes.append("put_role_policy")

    def delete_role_policy(self, RoleName, PolicyName):
        self.writes.append("delete_role_policy")


def ensure(iam, statements=STATEMENTS):
    return deploy_aws.ensure_role(iam, "pdt-my-app-job", "ecs-tasks.amazonaws.com", "pdt-job",
                                  statements)


def test_a_role_that_holds_both_policies_gets_no_write():
    iam = FakeIam()
    assert ensure(iam) == "arn:role"
    assert iam.writes == []


def test_a_role_with_another_trust_or_policy_gets_only_that_write():
    iam = FakeIam(trust="scheduler.amazonaws.com")
    ensure(iam)
    assert iam.writes == ["update_assume_role_policy"]
    iam = FakeIam()
    ensure(iam, STATEMENTS + [{"Effect": "Allow", "Action": ["s3:PutObject"], "Resource": "*"}])
    assert iam.writes == ["put_role_policy"]


def test_a_role_another_deploy_created_first_is_used():
    iam = FakeIam(exists=False, created_by_other=True)
    assert ensure(iam) == "arn:role"
    assert iam.writes == []


def test_a_policy_write_waits_while_another_deploy_changes_the_role():
    iam = FakeIam(policy=[], busy=2)
    ensure(iam)
    assert iam.writes == ["put_role_policy"] and iam.busy == 0


class FakeS3:
    def __init__(self, exists=False, tags_after=0):
        self.exists = exists
        self.tags_after = tags_after
        self.writes = []

    def head_bucket(self, Bucket):
        if not self.exists:
            raise client_error("404")

    def create_bucket(self, Bucket, **kwargs):
        raise client_error("BucketAlreadyOwnedByYou")

    def get_bucket_tagging(self, Bucket):
        if self.tags_after:
            self.tags_after -= 1
            raise client_error("NoSuchTagSet")
        return {"TagSet": MANAGED}


def test_a_bucket_another_deploy_just_created_is_used_once_it_has_its_tag():
    s3 = FakeS3(tags_after=2)
    deploy_aws.ensure_store(s3, "pdt-data-1", "us-east-2")
    assert s3.tags_after == 0


def test_a_bucket_that_never_gets_the_tag_stops_the_deploy():
    with pytest.raises(SystemExit):
        deploy_aws.ensure_store(FakeS3(exists=True, tags_after=99), "pdt-data-1", "us-east-2")


class FakeLogs:
    def __init__(self, retention):
        self.retention = retention
        self.writes = []

    def describe_log_groups(self, logGroupNamePrefix):
        return {"logGroups": [{"logGroupName": logGroupNamePrefix, "arn": "arn:log:*",
                               "retentionInDays": self.retention}]}

    def list_tags_for_resource(self, resourceArn):
        return {"tags": {"managed-by": "pdt"}}

    def put_retention_policy(self, logGroupName, retentionInDays):
        self.writes.append(retentionInDays)


def test_a_log_group_keeps_its_retention_when_it_is_already_30_days():
    logs = FakeLogs(30)
    deploy_aws.ensure_log_group(logs, "/pdt/my-app")
    assert logs.writes == []
    logs = FakeLogs(None)
    deploy_aws.ensure_log_group(logs, "/pdt/my-app")
    assert logs.writes == [30]


class FakeEcr:
    def __init__(self):
        self.reads = 0

    def describe_repositories(self, repositoryNames):
        self.reads += 1
        if self.reads == 1:
            raise client_error("RepositoryNotFoundException")
        return {"repositories": [{"repositoryUri": "registry/pdt"}]}

    def create_repository(self, **kwargs):
        raise client_error("RepositoryAlreadyExistsException")


def test_a_repository_another_deploy_created_first_is_used():
    assert batch_deploy.repository_uri(FakeEcr()) == "registry/pdt"


class FakeLifecycle:
    def __init__(self, policy):
        self.policy = policy
        self.writes = []

    def get_lifecycle_policy(self, repositoryName):
        if self.policy is None:
            raise client_error("LifecyclePolicyNotFoundException")
        return {"lifecyclePolicyText": json.dumps(self.policy)}

    def put_lifecycle_policy(self, repositoryName, lifecyclePolicyText):
        self.writes.append(json.loads(lifecyclePolicyText))


OTHER_POLICY = {"rules": [{**batch_deploy.LIFECYCLE_POLICY["rules"][0],
                           "selection": {"tagStatus": "untagged", "countType": "sinceImagePushed",
                                         "countUnit": "days", "countNumber": 30}}]}


@pytest.mark.parametrize("stored, written", [
    (None, [batch_deploy.LIFECYCLE_POLICY]),
    (OTHER_POLICY, [batch_deploy.LIFECYCLE_POLICY]),
    (batch_deploy.LIFECYCLE_POLICY, []),
])
def test_the_repository_gets_the_lifecycle_policy_only_when_it_differs(stored, written):
    ecr = FakeLifecycle(stored)
    batch_deploy.ensure_lifecycle_policy(ecr)
    assert ecr.writes == written


def refuse(code):
    def call(**kwargs):
        raise client_error(code)
    return call


@pytest.mark.parametrize("call", ["get_lifecycle_policy", "put_lifecycle_policy"])
def test_a_login_that_may_not_set_the_lifecycle_policy_still_deploys(call, capsys):
    ecr = FakeLifecycle(None)
    setattr(ecr, call, refuse("AccessDeniedException"))
    batch_deploy.ensure_lifecycle_policy(ecr)
    assert ecr.writes == []
    assert "keeps its old images" in capsys.readouterr().out


def test_another_failed_read_of_the_lifecycle_policy_stops_the_deploy():
    ecr = FakeLifecycle(None)
    ecr.get_lifecycle_policy = refuse("ServerException")
    with pytest.raises(ClientError):
        batch_deploy.ensure_lifecycle_policy(ecr)
    assert ecr.writes == []


class FakeEc2:
    def __init__(self):
        self.groups = []

    def create_security_group(self, **kwargs):
        self.groups = [{"GroupId": "sg-other", "Tags": MANAGED}]
        raise client_error("InvalidGroup.Duplicate")

    def describe_security_groups(self, Filters):
        return {"SecurityGroups": self.groups}


def test_a_security_group_another_deploy_created_first_is_used():
    assert batch_deploy.ensure_security_group(FakeEc2(), "vpc-1", None) == "sg-other"


def test_a_queue_or_environment_another_deploy_created_first_counts_as_created():
    assert deploy_aws.already_exists(client_error(
        "ClientException", "Object already exists"))
    assert not deploy_aws.already_exists(client_error("ClientException", "bad subnet"))
