"""Audit logs on AWS: the CloudTrail trail pdt-audit and the bucket it writes to."""

import json

import pytest
from botocore.exceptions import ClientError
from conftest import plain

from pdt import deploy_aws
from pdt import deploy_aws_batch as batch_deploy
from pdt.deploy_common import AUDIT_NAME, AUDIT_RETENTION_DAYS

ACCOUNT = "123456789012"
REGION = "us-east-1"
STORE = "pdt-data-abc"
MANAGED = [{"Key": "managed-by", "Value": "pdt"}]
TRAIL_ARN = f"arn:aws:cloudtrail:{REGION}:{ACCOUNT}:trail/{AUDIT_NAME}"


def held_audit(session=None, account=ACCOUNT, region=REGION, store=STORE) -> deploy_aws.Audit:
    """An account that already holds every part of pdt's audit logs, so a deploy test reads and
    writes only what it is about. Other AWS deploy tests use it in place of audit_state."""
    audit = deploy_aws.Audit(session, account, region, store)
    audit.trail = {"Name": AUDIT_NAME, "TrailARN": TRAIL_ARN, "HomeRegion": region,
                   "S3BucketName": audit.bucket, "IsMultiRegionTrail": True}
    audit.trail_tags = MANAGED
    audit.logging = True
    audit.selectors = deploy_aws.audit_selectors(store)
    audit.bucket_present = True
    audit.bucket_tags = MANAGED
    audit.policy = deploy_aws.audit_bucket_policy(audit.bucket, account)
    audit.expiry = AUDIT_RETENTION_DAYS
    return audit


def client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "Call")


class FakeCloudTrail:
    def __init__(self, trails=(), tags=MANAGED, logging=True, selectors=None, full=False):
        self.trails = list(trails)
        self.tags = tags
        self.logging = logging
        self.selectors = selectors or []
        self.full = full
        self.calls = []

    def describe_trails(self, trailNameList, includeShadowTrails):
        assert includeShadowTrails
        return {"trailList": [t for t in self.trails if t["Name"] in trailNameList]}

    def list_tags(self, ResourceIdList):
        return {"ResourceTagList": [{"ResourceId": ResourceIdList[0], "TagsList": self.tags}]}

    def get_trail_status(self, Name):
        return {"IsLogging": self.logging}

    def get_event_selectors(self, TrailName):
        return {"TrailARN": TrailName, "AdvancedEventSelectors": self.selectors}

    def create_trail(self, **kwargs):
        if self.full:
            raise client_error("MaximumNumberOfTrailsExceededException")
        self.calls.append(("create_trail", kwargs))
        return {"TrailARN": TRAIL_ARN}

    def update_trail(self, **kwargs):
        self.calls.append(("update_trail", kwargs))

    def put_event_selectors(self, **kwargs):
        self.calls.append(("put_event_selectors", kwargs))

    def start_logging(self, Name):
        self.calls.append(("start_logging", Name))


class FakeS3:
    def __init__(self, present=False, tags=MANAGED, policy=None, rules=None):
        self.present = present
        self.tags = tags
        self.policy = policy
        self.rules = rules
        self.calls = []

    def head_bucket(self, Bucket):
        if not self.present:
            raise client_error("404")

    def get_bucket_tagging(self, Bucket):
        return {"TagSet": self.tags}

    def get_bucket_policy(self, Bucket):
        if self.policy is None:
            raise client_error("NoSuchBucketPolicy")
        return {"Policy": json.dumps(self.policy)}

    def get_bucket_lifecycle_configuration(self, Bucket):
        if self.rules is None:
            raise client_error("NoSuchLifecycleConfiguration")
        return {"Rules": self.rules}

    def __getattr__(self, name):
        def call(**kwargs):
            self.calls.append((name, kwargs))
            if name == "create_bucket":
                self.present = True
        return call


class FakeSession:
    def __init__(self, cloudtrail, s3):
        self.cloudtrail = cloudtrail
        self.s3 = s3
        self.regions = []

    def client(self, name, region_name=None, config=None):
        if name == "cloudtrail":
            self.regions.append(region_name)
            return self.cloudtrail
        return self.s3


def state(cloudtrail=None, s3=None):
    session = FakeSession(cloudtrail or FakeCloudTrail(), s3 or FakeS3())
    return deploy_aws.audit_state(session, ACCOUNT, REGION, STORE), session


def test_the_bucket_name_follows_the_data_store_suffix():
    assert deploy_aws.audit_bucket(ACCOUNT).startswith(f"{AUDIT_NAME}-")
    assert deploy_aws.audit_bucket(ACCOUNT)[len(AUDIT_NAME) + 1:] == (
        deploy_aws.store_name(ACCOUNT).rsplit("-", 1)[1])


def test_an_account_that_holds_everything_has_nothing_to_do():
    assert held_audit().actions() == []


def test_a_new_account_plans_the_bucket_its_policy_and_the_trail():
    audit, _ = state()
    lines = plain(audit.actions())
    assert len(lines) == 3
    assert lines[0].startswith("create private S3 bucket") and "400 days" in lines[0]
    assert "write to" in lines[1]
    assert lines[2].startswith(f"create CloudTrail trail {AUDIT_NAME} (all regions)")


def test_the_read_finds_the_trail_from_another_region_and_asks_its_home():
    trail = {**held_audit().trail, "HomeRegion": "eu-west-1"}
    audit, session = state(FakeCloudTrail([trail], selectors=deploy_aws.audit_selectors(STORE)))
    assert audit.home == "eu-west-1"
    assert session.regions == [REGION, "eu-west-1"]
    assert audit.logging and not audit.set_selectors


def test_a_trail_or_bucket_without_the_tag_stops_the_deploy(capsys):
    audit, _ = state(FakeCloudTrail([held_audit().trail], tags=[]))
    with pytest.raises(SystemExit):
        audit.check_owned()
    out = capsys.readouterr().out
    assert "not managed by PDT" in out and "audit-logs: false" in out
    audit, _ = state(s3=FakeS3(present=True, tags=[]))
    with pytest.raises(SystemExit):
        audit.check_owned()


def test_selectors_compare_by_the_events_they_select():
    wanted = deploy_aws.audit_selectors(STORE)
    reordered = [{"Name": "other", "FieldSelectors": list(reversed(wanted[1]["FieldSelectors"]))},
                 {**wanted[0], "Name": "renamed"}]
    assert deploy_aws.selector_key(reordered) == deploy_aws.selector_key(wanted)
    other = deploy_aws.audit_selectors("pdt-data-other")
    assert deploy_aws.selector_key(other) != deploy_aws.selector_key(wanted)


def test_the_data_events_cover_only_the_data_store():
    [management, data] = deploy_aws.audit_selectors(STORE)
    assert management["FieldSelectors"] == [{"Field": "eventCategory", "Equals": ["Management"]}]
    assert {"Field": "resources.ARN", "StartsWith": [f"arn:aws:s3:::{STORE}/"]} in (
        data["FieldSelectors"])


def test_the_bucket_policy_lets_only_the_accounts_trail_write():
    policy = deploy_aws.audit_bucket_policy("pdt-audit-abc", ACCOUNT)
    for statement in policy["Statement"]:
        assert statement["Principal"] == {"Service": "cloudtrail.amazonaws.com"}
        assert statement["Condition"]["ArnLike"] == {
            "aws:SourceArn": f"arn:aws:cloudtrail:*:{ACCOUNT}:trail/{AUDIT_NAME}"}
    write = policy["Statement"][1]
    assert write["Resource"] == f"arn:aws:s3:::pdt-audit-abc/AWSLogs/{ACCOUNT}/*"


def test_apply_creates_the_bucket_before_the_trail_and_starts_it(monkeypatch):
    monkeypatch.setattr(deploy_aws.time, "sleep", lambda seconds: None)
    cloudtrail, s3 = FakeCloudTrail(), FakeS3()
    audit, _ = state(cloudtrail, s3)
    audit.apply()
    names = [name for name, _ in s3.calls]
    assert names[:1] == ["create_bucket"]
    assert {"put_public_access_block", "put_bucket_tagging", "put_bucket_encryption",
            "put_bucket_lifecycle_configuration", "put_bucket_policy"} <= set(names)
    lifecycle = dict(s3.calls)["put_bucket_lifecycle_configuration"]["LifecycleConfiguration"]
    assert lifecycle["Rules"][0]["Expiration"] == {"Days": AUDIT_RETENTION_DAYS}
    tags = dict(s3.calls)["put_bucket_tagging"]["Tagging"]["TagSet"]
    assert {"Key": "pdt-lifecycle", "Value": "retain"} in tags
    assert [name for name, _ in cloudtrail.calls] == [
        "create_trail", "put_event_selectors", "start_logging"]
    created = cloudtrail.calls[0][1]
    assert created["IsMultiRegionTrail"] and created["S3BucketName"] == audit.bucket
    assert created["TagsList"] == [*MANAGED, {"Key": "pdt-lifecycle", "Value": "retain"}]


def test_a_stopped_trail_with_old_selectors_is_fixed_without_a_new_trail():
    cloudtrail = FakeCloudTrail([held_audit().trail], logging=False, selectors=[])
    s3 = FakeS3(present=True, policy=deploy_aws.audit_bucket_policy(
        deploy_aws.audit_bucket(ACCOUNT), ACCOUNT),
        rules=[{"ID": deploy_aws.AUDIT_EXPIRY_RULE, "Status": "Enabled",
                "Expiration": {"Days": AUDIT_RETENTION_DAYS}}])
    audit, _ = state(cloudtrail, s3)
    assert [line.split(" ")[0] for line in plain(audit.actions())] == ["update", "start"]
    audit.apply()
    assert s3.calls == []
    assert [name for name, _ in cloudtrail.calls] == ["put_event_selectors", "start_logging"]


def test_no_room_for_a_trail_names_the_key(capsys):
    audit, _ = state(FakeCloudTrail(full=True), FakeS3(present=True))
    with pytest.raises(SystemExit):
        audit.apply()
    assert "audit-logs: false" in capsys.readouterr().out


def test_audit_logs_false_needs_no_audit_permission():
    assert set(deploy_aws.AUDIT_ACTIONS) <= set(batch_deploy.deployer_actions({}))
    off = batch_deploy.deployer_actions({"audit_logs": False})
    assert not [action for action in off if action.startswith("cloudtrail:")]
    assert set(off) < set(batch_deploy.DEPLOYER_ACTIONS)
