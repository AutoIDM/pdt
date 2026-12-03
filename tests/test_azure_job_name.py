import re

import pytest

from pdt import deploy_azure, deploy_azure_container_apps

SUBSCRIPTION = "11111111-1111-1111-1111-111111111111"


def settings_for(resource_group: str) -> dict[str, str]:
    return deploy_azure.azure_settings({"platform": {
        "provider": "azure", "subscription": SUBSCRIPTION, "resource_group": resource_group}})


# Container Apps job names: lowercase letters, digits, and single hyphens, a letter
# first, a letter or digit last, at most 32 characters (az containerapp job create --name).
AZURE_JOB_NAME = re.compile(r"^(?=.{2,32}$)[a-z](?!.*--)[a-z0-9-]*[a-z0-9]$")

EXAMPLES = [
    ("hello-world", "pdt-hello-world", "pdt-hello-world-"),
    ("2024-q3-report", "pdt-2024-q3-report", "pdt-2024-q3-report-"),
    ("salesforce-netsuite-accounts", "pdt-salesforce-netsuite-accounts", "pdt-slsfrc-ntst-accnts-"),
    ("salesforce-netsuite-opportunities", "pdt-slsfrc-ntst-opprtnts", "pdt-slsfrc-ntst-opprtnts-"),
    ("salesforce-netsuite-invoice-sync", "pdt-slsfrc-ntst-invc-sync", "pdt-ntst-invc-sync-"),
    ("workday-to-active-directory-user-provisioning", "pdt-t-actv-drctry-usr-prvsnng",
     "pdt-drctry-usr-prvsnng-"),
    ("netsuitetimesheetexportnightly", "pdt-ntsttmshtxprtnghtly", "pdt-ntsttmshtxprtnghtly-"),
    ("abcdefghijklmnopqrstu", "pdt-abcdefghijklmnopqrstu", "pdt-abcdfghjklmnpqrst-"),
    ("aeiou-aeiou-aeiou-aeiou-aeiou", "pdt-a-a-a-a-a", "pdt-a-a-a-a-a-"),
    ("a" * 60, "pdt-a", "pdt-a-"),
    ("Sales Force_Sync!!", "pdt-sales-force-sync", "pdt-sales-force-sync-"),
    ("___", "pdt", "pdt-"),
]


@pytest.mark.parametrize(("app", "readable", "start"), EXAMPLES)
def test_a_job_name_is_valid_for_azure_and_readable_and_the_hashed_one_adds_the_hash(
        app, readable, start):
    assert deploy_azure_container_apps.job_name(settings_for("pdt"), app) == readable
    hashed = deploy_azure_container_apps.job_name(settings_for("pdt"), app, hashed=True)
    assert AZURE_JOB_NAME.match(readable) and AZURE_JOB_NAME.match(hashed), (readable, hashed)
    assert hashed.startswith(start) and re.fullmatch(r"[0-9a-f]{7}", hashed[len(start):])


def test_the_hashed_name_of_one_app_differs_between_resource_groups():
    one = deploy_azure_container_apps.job_name(settings_for("pdt"), "hello-world", hashed=True)
    two = deploy_azure_container_apps.job_name(settings_for("pdt-jon"), "hello-world", hashed=True)
    assert one != two


def found(monkeypatch, *jobs):
    settings = settings_for("pdt") | {"token": "t"}
    monkeypatch.setattr(deploy_azure_container_apps, "arm_list",
                        lambda token, url, az_command: list(jobs))
    return deploy_azure_container_apps.find_job(settings, "hello-world")


def tagged(name, app="hello-world"):
    return {"name": name, "tags": {"managed-by": "pdt", "pdt-app": app}}


@pytest.mark.parametrize("name", ["pdt-hello-world", "pdt-hello-world-f8614c1", "my-own-name"])
def test_find_job_finds_the_job_by_its_tags_under_any_name(monkeypatch, name):
    job = tagged(name)
    assert found(monkeypatch, tagged("pdt-hello-world-2", "other"), job) == (name, job)


def test_find_job_gives_a_new_job_the_readable_name_unless_a_job_in_the_group_holds_it(
        monkeypatch):
    assert found(monkeypatch, tagged("pdt-other", "other")) == ("pdt-hello-world", None)
    assert found(monkeypatch, {"name": "pdt-hello-world", "tags": {}}) == (
        deploy_azure_container_apps.job_name(settings_for("pdt"), "hello-world", hashed=True), None)
