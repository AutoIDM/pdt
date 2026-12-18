"""What an AWS destroy keeps by design, and `pdt destroy --everything`, which deletes it."""

import pytest
from botocore.exceptions import ClientError
from conftest import plain
from test_aws_shared_deletes import fake_clients

from pdt import deploy_aws
from pdt import deploy_aws_batch as batch_deploy
from pdt.deploy_common import AUDIT_NAME, EVERYTHING_ENV, store_name

ACCOUNT = "123456789012"
REGION = "us-east-1"
STORE = store_name(ACCOUNT)
AUDIT_BUCKET = deploy_aws.audit_bucket(ACCOUNT)
MANAGED = [{"Key": "managed-by", "Value": "pdt"}]
TRAIL_ARN = f"arn:aws:cloudtrail:us-west-2:{ACCOUNT}:trail/{AUDIT_NAME}"


class FakeS3:
    def __init__(self, buckets: dict[str, list[str]], tags=MANAGED):
        self.buckets = {name: list(keys) for name, keys in buckets.items()}
        self.tags = tags

    def head_bucket(self, Bucket):
        if Bucket not in self.buckets:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadBucket")

    def get_bucket_tagging(self, Bucket):
        return {"TagSet": self.tags}

    def list_objects_v2(self, Bucket, Prefix="", Delimiter=None, **kwargs):
        keys = [key for key in self.buckets[Bucket] if key.startswith(Prefix)]
        if Delimiter:
            folders = sorted({key.split(Delimiter)[0] + Delimiter for key in keys
                              if Delimiter in key})
            return {"CommonPrefixes": [{"Prefix": folder} for folder in folders]}
        return {"Contents": [{"Key": key} for key in keys]}

    def delete_objects(self, Bucket, Delete):
        gone = {item["Key"] for item in Delete["Objects"]}
        self.buckets[Bucket] = [key for key in self.buckets[Bucket] if key not in gone]

    def delete_bucket(self, Bucket):
        assert self.buckets[Bucket] == []
        del self.buckets[Bucket]


class FakeCloudTrail:
    def __init__(self, present=True, tags=MANAGED):
        self.trails = [{"Name": AUDIT_NAME, "TrailARN": TRAIL_ARN,
                        "HomeRegion": "us-west-2"}] if present else []
        self.tags = tags
        self.regions = []

    def describe_trails(self, trailNameList, includeShadowTrails):
        return {"trailList": self.trails}

    def list_tags(self, ResourceIdList):
        return {"ResourceTagList": [{"ResourceId": ResourceIdList[0], "TagsList": self.tags}]}

    def delete_trail(self, Name):
        assert Name == TRAIL_ARN
        self.trails = []


class FakeSession:
    region_name = REGION

    def __init__(self, cloudtrail: FakeCloudTrail):
        self.cloudtrail = cloudtrail

    def client(self, name, region_name=None, config=None):
        assert name == "cloudtrail"
        self.cloudtrail.regions.append(region_name)
        return self.cloudtrail


def account(other_app=False, trail=True):
    store = ["my-app/a.csv", "my-app/b.csv"] + (["other/c.csv"] if other_app else [])
    return FakeS3({STORE: store, AUDIT_BUCKET: ["AWSLogs/1.json.gz"]}), FakeCloudTrail(trail)


def retained(s3, cloudtrail, last_in_region=True, audit=True) -> deploy_aws.Retained:
    return deploy_aws.retained_state(FakeSession(cloudtrail), s3, ACCOUNT, "my-app",
                                     last_in_region, audit)


def test_the_last_app_keeps_its_data_the_data_store_and_the_audit_logs():
    state = retained(*account())
    assert plain(state.kept(False)) == [
        f"the app's stored data: 2 objects under my-app/ in S3 bucket {STORE}",
        f"S3 bucket {STORE}, the data store, which the next deploy uses again",
        f"CloudTrail trail {AUDIT_NAME} and S3 bucket {AUDIT_BUCKET}, the audit logs: each "
        "record is deleted 400 days after it was written"]
    assert state.hint(False) == ("pdt destroy my-app --everything", "also delete the app's "
                                 "stored data, the data store, and the audit logs")
    assert state.plan(False) == []


def test_everything_deletes_the_data_store_the_trail_and_the_audit_bucket():
    s3, cloudtrail = account()
    state = retained(s3, cloudtrail)
    assert state.kept(True) == [] and state.hint(True) is None
    plan = state.plan(True)
    assert plain([line for line, _ in plan]) == [
        f"delete S3 bucket {STORE}, the data store, and everything in it (2 objects of the "
        "app's stored data among them)",
        f"delete CloudTrail trail {AUDIT_NAME}, which stops the audit logs",
        f"delete S3 bucket {AUDIT_BUCKET} and the audit logs in it"]
    for _line, action in plan:
        action()
    assert s3.buckets == {} and cloudtrail.trails == []
    assert cloudtrail.regions[-1] == "us-west-2"


def test_another_apps_folder_keeps_the_data_store_and_the_audit_logs():
    s3, cloudtrail = account(other_app=True)
    state = retained(s3, cloudtrail)
    assert not state.last_app
    assert plain(state.kept(False)) == [
        f"the app's stored data: 2 objects under my-app/ in S3 bucket {STORE}"]
    assert state.hint(False)[1] == "also delete the app's stored data"
    for _line, action in state.plan(True):
        action()
    assert s3.buckets[STORE] == ["other/c.csv"]
    assert AUDIT_BUCKET in s3.buckets and cloudtrail.trails


def test_another_app_in_the_region_keeps_the_data_store_without_reading_the_trail():
    s3, cloudtrail = account()
    state = retained(s3, cloudtrail, last_in_region=False)
    assert not state.last_app and cloudtrail.regions == []
    assert plain([line for line, _ in state.plan(True)]) == [
        f"delete the app's stored data: 2 objects under my-app/ in S3 bucket {STORE}"]


def test_a_trail_or_bucket_pdt_did_not_tag_is_neither_kept_nor_deleted():
    s3 = FakeS3({AUDIT_BUCKET: ["x"]}, tags=[])
    state = retained(s3, FakeCloudTrail(tags=[]))
    assert state.kept(False) == [] and state.plan(True) == []
    assert state.hint(False) is None


def test_everything_asks_for_the_deletes_only_then(monkeypatch):
    monkeypatch.delenv(EVERYTHING_ENV, raising=False)
    actions = batch_deploy.deployer_actions({})
    assert "cloudtrail:DeleteTrail" not in actions
    store_deletes = [statement for statement in
                     deploy_aws.deployer_policy(actions, ACCOUNT, REGION)["Statement"]
                     if "s3:DeleteBucket" in statement["Action"]]
    assert all(f"arn:aws:s3:::{STORE}" not in str(statement) and "pdt-data-*" not in
               str(statement) for statement in store_deletes)
    monkeypatch.setenv(EVERYTHING_ENV, "1")
    actions = batch_deploy.deployer_actions({"audit_logs": False})
    assert set(deploy_aws.EVERYTHING_ACTIONS + deploy_aws.AUDIT_ACTIONS) <= set(actions)
    policy = str(deploy_aws.deployer_policy(actions, ACCOUNT, REGION))
    assert "arn:aws:s3:::pdt-data-*/*" in policy and "cloudtrail:DeleteTrail" in policy


@pytest.fixture
def destroy(monkeypatch):
    shown = {}
    monkeypatch.setattr(batch_deploy, "BATCH_WAIT_DELAYS", (0, 0))
    monkeypatch.setattr(batch_deploy, "aws_settings", lambda app, session: (ACCOUNT, REGION))
    monkeypatch.setattr(batch_deploy, "preflight", lambda *args: (ACCOUNT, lambda: None))
    monkeypatch.setattr(batch_deploy, "warn_if_locked", lambda store, name: None)
    monkeypatch.setattr(batch_deploy, "deployer_store", lambda app, session, account: None)

    def confirm(actions, assume_yes, kept=None, hint=None):
        shown.update(actions=plain(actions), kept=plain(kept or []), hint=hint)
        return True
    monkeypatch.setattr(batch_deploy, "confirm", confirm)

    def run(everything=False):
        s3, cloudtrail = account()
        clients = {**fake_clients(), "s3": s3}
        monkeypatch.setattr(batch_deploy, "ensure_session", lambda app: FakeSession(cloudtrail))
        monkeypatch.setattr(batch_deploy, "batch_clients", lambda session: clients)
        if everything:
            monkeypatch.setenv(EVERYTHING_ENV, "1")
        code = batch_deploy.destroy({"name": "my-app", "storage": True}, assume_yes=True)
        return code, shown, s3
    return run


def test_destroy_lists_what_it_keeps_before_it_asks(destroy, capsys):
    code, shown, s3 = destroy()
    assert code == 0
    assert len(shown["kept"]) == 3 and shown["hint"][0] == "pdt destroy my-app --everything"
    assert not any("data store" in line for line in shown["actions"])
    assert STORE in s3.buckets and AUDIT_BUCKET in s3.buckets
    assert "Not deleted:" in capsys.readouterr().out


def test_destroy_everything_deletes_what_destroy_keeps(destroy, capsys):
    code, shown, s3 = destroy(everything=True)
    assert code == 0
    assert shown["kept"] == [] and shown["hint"] is None
    assert f"delete S3 bucket {AUDIT_BUCKET} and the audit logs in it" in shown["actions"]
    assert s3.buckets == {}
    assert "Not deleted:" not in capsys.readouterr().out
