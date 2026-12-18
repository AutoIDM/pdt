import json

import pytest

from pdt import deploy_google_cloud as google

SA = "pdt-job-report@my-project.iam.gserviceaccount.com"
MEMBER = f"serviceAccount:{SA}"
FOLDER = f"{google.STORAGE_API}/b/pdt-data-abc/managedFolders/report%2F"
LABELS = {"managed-by": "pdt", google.BUILD_TAG: "abc"}
ENV = [("PDT_STORAGE_URL", "gs://pdt-data-abc/report/")]
SIZE = (1, 512)


def fake_api(monkeypatch, answer):
    calls = []

    def api_json(url, data=None, method=None):
        body = json.loads(data) if data else None
        calls.append((method or ("POST" if data else "GET"), url, body))
        return answer(url, body, method)

    monkeypatch.setattr(google, "api_json", api_json)
    return calls


def deployed_job():
    body = google.run_job_body(None, "pdt-report", "my-project", "image@sha256:1", SA, LABELS,
                               ENV, "", SIZE)
    body["metadata"]["labels"]["run.googleapis.com/satisfiesPzs"] = "true"
    body["metadata"]["labels"][google.DEPLOY_TAG] = "old"
    body["status"] = {"observedGeneration": 1}
    return body


def test_a_job_that_already_matches_the_deploy_is_not_written():
    assert google.run_job_body(deployed_job(), "pdt-report", "my-project", "image@sha256:1", SA,
                               LABELS, ENV, "", SIZE) is None


def test_a_new_image_rewrites_the_job_and_keeps_the_labels_of_cloud_run():
    body = google.run_job_body(deployed_job(), "pdt-report", "my-project", "image@sha256:2", SA,
                               LABELS, ENV, "", SIZE)
    container = body["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == "image@sha256:2"
    assert body["metadata"]["labels"] == {**LABELS, "run.googleapis.com/satisfiesPzs": "true"}
    assert "status" not in body


def test_a_job_is_rewritten_only_when_its_size_changes():
    current = deployed_job()
    container = current["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]
    container["resources"] = {"limits": {"cpu": "1000m", "memory": "512Mi"}}
    assert google.run_job_body(current, "pdt-report", "my-project", "image@sha256:1", SA,
                               LABELS, ENV, "", SIZE) is None
    body = google.run_job_body(current, "pdt-report", "my-project", "image@sha256:1", SA,
                               LABELS, ENV, "", (2, 4096))
    container = body["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]
    assert container["resources"]["limits"] == {"cpu": "2", "memory": "4096Mi"}


def test_a_policy_that_already_holds_the_member_is_not_written(monkeypatch):
    calls = fake_api(monkeypatch, lambda url, body, method: {
        "bindings": [{"role": google.READ_ROLE, "members": [MEMBER]}]})
    assert google.change_policy(FOLDER, MEMBER, (google.READ_ROLE,), True)
    assert [method for method, _, _ in calls] == ["GET"]


def test_a_policy_write_that_meets_a_newer_policy_reads_it_again(monkeypatch):
    monkeypatch.setattr(google, "POLICY_RETRY_WAITS", (0,))
    other = "serviceAccount:other@my-project.iam.gserviceaccount.com"
    policies = iter([{"etag": "1", "bindings": []},
                     {"etag": "2", "bindings": [{"role": google.READ_ROLE, "members": [other]}]}])
    writes = []

    def answer(url, body, method):
        if method != "PUT":
            return next(policies)
        writes.append(body)
        if len(writes) == 1:
            raise google.ApiReadError(url, 412)
        return body

    fake_api(monkeypatch, answer)
    assert google.change_policy(FOLDER, MEMBER, (google.READ_ROLE,), True)
    assert writes[-1] == {"etag": "2", "bindings": [{"role": google.READ_ROLE,
                                                     "members": [other, MEMBER]}]}


def test_a_change_that_fails_over_rest_runs_its_gcloud_fallback():
    ran = []

    def refused():
        raise google.ApiReadError("url", 403)

    google.write_all([(refused, lambda: ran.append("first")),
                      (lambda: True, lambda: ran.append("second")),
                      (lambda: False, lambda: ran.append("third"))])
    assert ran == ["first", "third"]


@pytest.mark.parametrize("change, matches", [({}, True), ({"schedule": "0 7 * * *"}, False),
                                             ({"timeZone": "Europe/Paris"}, False)])
def test_a_scheduler_job_is_written_only_when_it_differs(change, matches):
    schedule = {"description": "pdt report", "schedule": "0 6 * * *", "timeZone": "Etc/UTC",
                "httpTarget": {"uri": "https://run", "httpMethod": "POST",
                               "oauthToken": {"serviceAccountEmail": SA}}}
    found = {**schedule, "state": "ENABLED", "name": "jobs/pdt-report", **change}
    assert google.scheduler_matches(found, schedule) is matches
