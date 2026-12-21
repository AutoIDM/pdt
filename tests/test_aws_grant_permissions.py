import json

import pytest
from botocore.exceptions import ClientError

from pdt import console, deploy_aws
from pdt.deploy_aws import MANAGED_POLICY_SIZE, deployer_policy, preflight
from pdt.deploy_aws_batch import DEPLOYER_ACTIONS
from test_aws_deployer_policy import ACCOUNT, REGION, PolicyIam

ROLE = f"arn:aws:sts::{ACCOUNT}:assumed-role/deployer/session"
USER = f"arn:aws:iam::{ACCOUNT}:user/team/deployer"
IDENTITY_CENTER = f"arn:aws:sts::{ACCOUNT}:assumed-role/AWSReservedSSO_Deploy_0123abcd/me"
NOTHING = {"Version": "2012-10-17", "Statement": []}


def policy() -> dict:
    return deployer_policy(DEPLOYER_ACTIONS, ACCOUNT, REGION)


class Sts:
    def __init__(self, arn: str, account: str = ACCOUNT):
        self.identity = {"Account": account, "Arn": arn}

    def get_caller_identity(self):
        return self.identity


class Admin:
    """The IAM client of an administrator profile. A write changes what `login` may do."""

    def __init__(self, login: PolicyIam, refuse: str = ""):
        self.login, self.refuse = login, refuse
        self.role_policies, self.managed, self.attached = {}, {}, []

    def put_role_policy(self, RoleName, PolicyName, PolicyDocument):
        if self.refuse:
            raise ClientError({"Error": {"Code": self.refuse, "Message": "no"}}, "PutRolePolicy")
        self.role_policies[RoleName, PolicyName] = PolicyDocument
        self.login.statements = json.loads(PolicyDocument)["Statement"]

    def create_policy(self, PolicyName, PolicyDocument):
        if PolicyName in self.managed:
            raise ClientError({"Error": {"Code": "EntityAlreadyExists"}}, "CreatePolicy")
        self.managed[PolicyName] = [PolicyDocument]

    def list_policy_versions(self, PolicyArn):
        versions = self.managed[PolicyArn.rsplit("/", 1)[-1]]
        return {"Versions": [{"VersionId": f"v{number}", "IsDefaultVersion": number == len(versions)}
                             for number in range(1, len(versions) + 1)]}

    def delete_policy_version(self, PolicyArn, VersionId):
        raise AssertionError("the only version of a policy is its default version")

    def create_policy_version(self, PolicyArn, PolicyDocument, SetAsDefault):
        assert SetAsDefault
        self.managed[PolicyArn.rsplit("/", 1)[-1]].append(PolicyDocument)

    def attach_user_policy(self, UserName, PolicyArn):
        self.attached.append((UserName, PolicyArn))
        self.login.statements = [statement for versions in self.managed.values()
                                 for statement in json.loads(versions[-1])["Statement"]]


@pytest.fixture
def asked(project, monkeypatch):
    """A person at a terminal who answers yes, and one administrator profile, `admin`."""
    login = PolicyIam(NOTHING)
    admin = Admin(login)
    monkeypatch.setattr(deploy_aws, "can_ask", lambda: True)
    monkeypatch.setattr(deploy_aws, "ROLE_PROPAGATION_DELAYS", (0,))
    monkeypatch.setattr(deploy_aws, "administrators", lambda *_: [("admin", admin)])
    questions = []
    monkeypatch.setattr(console, "confirm", lambda question: questions.append(question) or True)
    return login, admin, questions


def check(arn: str, iam) -> None:
    preflight(Sts(arn), iam, ACCOUNT, REGION, DEPLOYER_ACTIONS)[1]()


def test_an_administrator_profile_adds_the_policy_to_a_role_and_the_command_continues(asked):
    login, admin, questions = asked
    check(ROLE, login)
    assert json.loads(admin.role_policies["deployer", "pdt-deployer"]) == policy()
    assert questions == ["Add the permissions with admin?"]


def test_a_user_gets_the_policy_as_managed_policies_that_each_fit_the_iam_limit(asked):
    login, admin, _ = asked
    check(USER, login)
    documents = [versions[-1] for versions in admin.managed.values()]
    assert len(documents) > 1
    assert all(len(document) <= MANAGED_POLICY_SIZE for document in documents)
    assert [s for document in documents for s in json.loads(document)["Statement"]] \
        == policy()["Statement"]
    assert admin.attached == [("deployer", f"arn:aws:iam::{ACCOUNT}:policy/{name}")
                              for name in admin.managed]


def test_a_second_grant_to_a_user_replaces_the_managed_policies(asked):
    login, admin, _ = asked
    check(USER, login)
    login.statements = []
    deploy_aws.forget_preflight_passes()
    check(USER, login)
    assert all(len(versions) == 2 for versions in admin.managed.values())


def test_a_no_answer_writes_nothing_and_shows_the_policy(asked, monkeypatch, capsys):
    login, admin, _ = asked
    monkeypatch.setattr(console, "confirm", lambda question: False)
    with pytest.raises(SystemExit):
        check(ROLE, login)
    assert admin.role_policies == {}
    assert '"Statement"' in capsys.readouterr().out


def test_a_refused_write_shows_the_refusal_and_the_policy(asked, capsys):
    login, admin, _ = asked
    admin.refuse = "LimitExceeded"
    with pytest.raises(SystemExit):
        check(ROLE, login)
    out = capsys.readouterr().out
    assert "AWS refused the change" in out and "LimitExceeded" in out
    assert '"Statement"' in out


@pytest.mark.parametrize("arn, can_ask", [(IDENTITY_CENTER, True), (ROLE, False)])
def test_no_other_profile_is_tried_for_an_identity_center_login_or_with_no_one_to_ask(
        asked, monkeypatch, arn, can_ask):
    login, _, _ = asked
    monkeypatch.setattr(deploy_aws, "can_ask", lambda: can_ask)
    monkeypatch.setattr(deploy_aws, "administrators",
                        lambda *_: pytest.fail("another profile was tried"))
    with pytest.raises(SystemExit):
        check(arn, login)


def test_only_a_signed_in_profile_of_the_account_that_may_change_the_login_is_found(monkeypatch):
    role = f"arn:aws:iam::{ACCOUNT}:role/deployer"
    may = PolicyIam({"Statement": [{"Action": ["iam:*"], "Resource": ["*"]}]})
    profiles = {
        "admin": (Sts(f"arn:aws:sts::{ACCOUNT}:assumed-role/Admin/me"), may),
        "reader": (Sts(f"arn:aws:sts::{ACCOUNT}:assumed-role/Reader/me"), PolicyIam(NOTHING)),
        "current": (Sts(ROLE), may),
        "other-account": (Sts("arn:aws:sts::999999999999:assumed-role/Admin/me", "999999999999"), may),
        "signed-out": (None, may),
        "identity-center-elsewhere": (None, may),
        "needs-a-code": (None, may),
    }
    settings = {name: {} for name in profiles}
    settings["identity-center-elsewhere"] = {"sso_account_id": "999999999999"}
    settings["needs-a-code"] = {"mfa_serial": "arn:aws:iam::123456789012:mfa/me"}
    tried = []

    class Session:
        def __init__(self, profile_name):
            tried.append(profile_name)
            self.sts, self.iam = profiles[profile_name]

        def client(self, service, config):
            if service == "sts" and self.sts is None:
                raise RuntimeError("The SSO session has expired")
            return self.sts if service == "sts" else self.iam

    monkeypatch.setattr(deploy_aws.boto3, "Session", Session)
    monkeypatch.setattr(deploy_aws.botocore.session, "Session",
                        lambda: type("Config", (), {"full_config": {"profiles": settings}}))
    found = deploy_aws.administrators(
        ACCOUNT, role, deploy_aws.grant_requests("role", role, ACCOUNT))
    assert found == [("admin", may)]
    assert "identity-center-elsewhere" not in tried and "needs-a-code" not in tried
