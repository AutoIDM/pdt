import json
import subprocess

import pytest

from conftest import plain
from pdt import deploy_google_cloud
from pdt.deploy_common import store_plan_lines

SA = "pdt-runner@my-project.iam.gserviceaccount.com"
FOLDER = "gs://pdt-data-abc/hello-world/"


class Result:
    def __init__(self, returncode, stdout=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


def record_gcloud(monkeypatch, answers):
    calls = []

    def fake_run(command, *args, **kwargs):
        calls.append(list(command)[1:])
        for prefix, result in answers:
            if list(command)[1:1 + len(prefix)] == list(prefix):
                return result
        return Result(1)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def policy(*bindings):
    return Result(0, json.dumps({"bindings": list(bindings)}))


def test_plan_lines_use_the_shared_words():
    bucket = deploy_google_cloud.store_bucket("my-project")
    create, grant = plain(store_plan_lines(f"bucket {bucket}", False, "pdt-runner", "hello-world"))
    assert create == f"create bucket {bucket} (kept after destroy)"
    assert grant == f"grant pdt-runner write access to hello-world/ in bucket {bucket}"


def test_the_legacy_bucket_condition_names_the_app_folder():
    condition = deploy_google_cloud.store_condition("pdt-data-abc", "hello-world")
    assert condition == (
        'expression=resource.name.startsWith("projects/_/buckets/pdt-data-abc/objects/hello-world/")'
        ",title=pdt-hello-world")


def test_the_folder_grant_is_found_by_role_and_member(monkeypatch):
    get_policy = ["storage", "managed-folders", "get-iam-policy", FOLDER]
    binding = {"role": deploy_google_cloud.STORE_ROLE, "members": [f"serviceAccount:{SA}"]}
    record_gcloud(monkeypatch, [(get_policy, policy(binding))])
    assert deploy_google_cloud.folder_grant_exists("pdt-data-abc", "hello-world", SA)
    record_gcloud(monkeypatch, [(get_policy, Result(0, "{}"))])
    assert not deploy_google_cloud.folder_grant_exists("pdt-data-abc", "hello-world", SA)
    record_gcloud(monkeypatch, [])
    assert not deploy_google_cloud.folder_grant_exists("pdt-data-abc", "hello-world", SA)


def test_the_legacy_bucket_grant_is_found_by_title_role_and_member(monkeypatch):
    get_policy = ["storage", "buckets", "get-iam-policy", "gs://pdt-data-abc"]
    binding = {"role": deploy_google_cloud.STORE_ROLE, "members": [f"serviceAccount:{SA}"],
               "condition": {"title": "pdt-hello-world"}}
    record_gcloud(monkeypatch, [(get_policy, policy(binding))])
    assert deploy_google_cloud.bucket_grant_exists("pdt-data-abc", "hello-world", SA)
    assert not deploy_google_cloud.bucket_grant_exists("pdt-data-abc", "other-app", SA)
    record_gcloud(monkeypatch, [(get_policy, policy({**binding, "condition": None}))])
    assert not deploy_google_cloud.bucket_grant_exists("pdt-data-abc", "hello-world", SA)


GRANT = ["storage", "managed-folders", "add-iam-policy-binding", FOLDER,
         "--member", f"serviceAccount:{SA}", "--role", deploy_google_cloud.STORE_ROLE]


def test_granting_store_access_binds_the_existing_folder(monkeypatch):
    calls = record_gcloud(monkeypatch, [
        (["storage", "managed-folders", "describe"], Result(0, "{}")),
        (["storage", "managed-folders", "add-iam-policy-binding"], Result(0)),
    ])
    deploy_google_cloud.write_all([deploy_google_cloud.grant_store_access("pdt-data-abc",
                                                                          "hello-world", SA)])
    assert calls == [["storage", "managed-folders", "describe", FOLDER, "--format=json"], GRANT]


def test_granting_store_access_creates_a_missing_folder_first(monkeypatch):
    calls = record_gcloud(monkeypatch, [
        (["storage", "managed-folders", "create"], Result(0)),
        (["storage", "managed-folders", "add-iam-policy-binding"], Result(0)),
    ])
    deploy_google_cloud.write_all([deploy_google_cloud.grant_store_access("pdt-data-abc",
                                                                          "hello-world", SA)])
    assert calls == [["storage", "managed-folders", "describe", FOLDER, "--format=json"],
                     ["storage", "managed-folders", "create", FOLDER], GRANT]


def test_a_folder_that_another_deploy_created_first_counts_as_created(monkeypatch):
    exists = Result(1)
    exists.stderr = ("ERROR: (gcloud.storage.managed-folders.create) B instance [pdt-data-abc] is "
                     "the subject of a conflict: The specified managed folder already exists.")
    calls = record_gcloud(monkeypatch, [
        (["storage", "managed-folders", "create"], exists),
        (["storage", "managed-folders", "add-iam-policy-binding"], Result(0)),
    ])
    deploy_google_cloud.write_all([deploy_google_cloud.grant_store_read("pdt-data-abc",
                                                                        "hello-world", SA)])
    assert calls[1:] == [["storage", "managed-folders", "create", FOLDER],
                         [*GRANT[:-1], deploy_google_cloud.READ_ROLE]]


# What gcloud printed when parallel deploys wrote one policy, or created service accounts, at once.
CONFLICTS = [
    "ERROR: (gcloud.storage.managed-folders.add-iam-policy-binding) HTTPError 412: At least one "
    "of the pre-conditions you specified did not hold.",
    "ERROR: (gcloud.artifacts.repositories.add-iam-policy-binding) ABORTED: There were concurrent "
    "policy changes. Please retry the whole read-modify-write with exponential backoff.",
    '"message": "A quota has been reached for project number 341743169237: Service accounts '
    'created per minute per project.",\n"status": "RESOURCE_EXHAUSTED",',
]


@pytest.mark.parametrize("stderr", CONFLICTS)
def test_a_write_that_a_parallel_deploy_refused_is_tried_again(monkeypatch, stderr):
    refused = Result(1)
    refused.stderr = stderr
    answers = [refused, Result(0)]
    calls = record_gcloud(monkeypatch, [])
    monkeypatch.setattr(subprocess, "run", lambda command, *args, **kwargs: (
        calls.append(command[1:]), answers.pop(0))[1])
    sleeps = []
    monkeypatch.setattr(deploy_google_cloud.time, "sleep", sleeps.append)
    deploy_google_cloud.run_quiet(*GRANT)
    assert calls == [GRANT, GRANT]
    assert sleeps == [deploy_google_cloud.RETRY_WAITS[0]]


def test_revoking_store_access_removes_the_folder_and_legacy_bucket_bindings(monkeypatch):
    calls = record_gcloud(monkeypatch, [(["storage"], Result(0))])
    deploy_google_cloud.revoke_store_access("pdt-data-abc", "hello-world", SA,
                                            folder=True, bucket_binding=True)
    member = ["--member", f"serviceAccount:{SA}", "--role", deploy_google_cloud.STORE_ROLE]
    assert calls == [
        ["storage", "managed-folders", "remove-iam-policy-binding", FOLDER, *member],
        ["storage", "buckets", "remove-iam-policy-binding", "gs://pdt-data-abc", *member,
         "--condition", deploy_google_cloud.store_condition("pdt-data-abc", "hello-world")],
    ]


def test_revoking_store_access_touches_only_the_bindings_that_exist(monkeypatch):
    calls = record_gcloud(monkeypatch, [(["storage"], Result(0))])
    deploy_google_cloud.revoke_store_access("pdt-data-abc", "hello-world", SA,
                                            folder=True, bucket_binding=False)
    assert [call[:3] for call in calls] == [["storage", "managed-folders", "remove-iam-policy-binding"]]
    calls.clear()
    deploy_google_cloud.revoke_store_access("pdt-data-abc", "hello-world", SA,
                                            folder=False, bucket_binding=True)
    assert [call[:3] for call in calls] == [["storage", "buckets", "remove-iam-policy-binding"]]


def test_the_read_grants_are_found_on_the_other_folders(monkeypatch):
    held = {"role": deploy_google_cloud.READ_ROLE, "members": [f"serviceAccount:{SA}"]}
    record_gcloud(monkeypatch, [
        (["storage", "managed-folders", "list"],
         Result(0, json.dumps([{"name": "hello-world/"}, {"name": "client1/"},
                               {"name": "client2/"}]))),
        (["storage", "managed-folders", "get-iam-policy", "gs://pdt-data-abc/client1/"],
         policy(held)),
        (["storage", "managed-folders", "get-iam-policy", "gs://pdt-data-abc/client2/"],
         policy({**held, "role": deploy_google_cloud.STORE_ROLE})),
    ])
    assert deploy_google_cloud.held_reads("pdt-data-abc", SA, "hello-world") == (["client1"], "")


def test_the_read_grant_scan_stops_at_a_policy_it_cannot_read(monkeypatch):
    held = {"role": deploy_google_cloud.READ_ROLE, "members": [f"serviceAccount:{SA}"]}
    denied = Result(1)
    denied.stderr = "ERROR: (gcloud.storage.managed-folders.get-iam-policy) HTTPError 403"
    missing = Result(1)
    missing.stderr = "ERROR: NOT_FOUND: The specified managed folder does not exist."
    record_gcloud(monkeypatch, [
        (["storage", "managed-folders", "list"],
         Result(0, json.dumps([{"name": "client1/"}, {"name": "client2/"}, {"name": "client3/"},
                               {"name": "client4/"}]))),
        (["storage", "managed-folders", "get-iam-policy", "gs://pdt-data-abc/client1/"],
         policy(held)),
        (["storage", "managed-folders", "get-iam-policy", "gs://pdt-data-abc/client2/"], missing),
        (["storage", "managed-folders", "get-iam-policy", "gs://pdt-data-abc/client3/"], denied),
        (["storage", "managed-folders", "get-iam-policy", "gs://pdt-data-abc/client4/"],
         policy(held)),
    ])
    assert deploy_google_cloud.held_reads("pdt-data-abc", SA, "") == (["client1"], "client3")


def test_a_read_grant_binds_the_viewer_role_on_the_other_folder(monkeypatch):
    calls = record_gcloud(monkeypatch, [(["storage"], Result(0, "{}"))])
    deploy_google_cloud.write_all([deploy_google_cloud.grant_store_read("pdt-data-abc", "client1", SA)])
    deploy_google_cloud.write_all([deploy_google_cloud.revoke_store_read("pdt-data-abc", "client1",
                                                                         SA)])
    member = ["--member", f"serviceAccount:{SA}", "--role", "roles/storage.objectViewer"]
    assert calls[1:] == [
        ["storage", "managed-folders", "add-iam-policy-binding", "gs://pdt-data-abc/client1/",
         *member],
        ["storage", "managed-folders", "remove-iam-policy-binding", "gs://pdt-data-abc/client1/",
         *member],
    ]
