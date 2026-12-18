from decimal import Decimal

import pytest

from conftest import add_app
from pdt import deploy_aws_batch, deploy_azure_container_apps, deploy_google_cloud, sizes
from pdt.config import merged_app, validate_app
from pdt.config import ConfigError
from pdt.sizes import Size, default


def fill(value, provider, app_profile="job"):
    return sizes.size({"app_profile": app_profile, "resources": value}, provider)


@pytest.mark.parametrize("provider", ["google-cloud", "aws", "azure"])
def test_a_job_with_no_resources_keeps_the_size_pdt_always_deployed(provider):
    assert fill({}, provider) == default(provider)


def test_the_defaults_are_the_sizes_pdt_deployed_before_the_key():
    assert {provider: default(provider) for provider in ("google-cloud", "aws", "azure")} == {
        "google-cloud": Size(Decimal(1), 512), "aws": Size(Decimal("0.25"), 512),
        "azure": Size(Decimal("0.5"), 1024)}
    assert default("google-cloud", "web") == Size(Decimal(1), 512)
    assert default("azure", "web") == Size(Decimal(1), 2048)


def test_a_web_app_and_a_job_take_the_same_sizes():
    assert fill({"cpu": 0.5}, "azure", "web") == fill({"cpu": 0.5}, "azure") == Size(
        Decimal("0.5"), 1024)
    assert fill({"memory": "6GiB"}, "google-cloud", "web") == Size(Decimal(2), 6144)


def test_a_cpu_count_is_read_exactly_and_printed_as_written():
    size = fill({"cpu": 0.25}, "aws")
    assert size.cpu == Decimal("0.25")
    assert (size.cpu_text(), size.describe()) == ("0.25", "0.25 vCPU / 512 MiB")
    assert fill({"cpu": 2.0}, "google-cloud").cpu_text() == "2"


@pytest.mark.parametrize("provider, memory, expected", [
    ("google-cloud", "2GiB", Size(Decimal(1), 2048)),
    ("google-cloud", "6GiB", Size(Decimal(2), 6144)),
    ("aws", "2GiB", Size(Decimal("0.25"), 2048)),
    ("aws", "3GiB", Size(Decimal("0.5"), 3072)),
    ("azure", "2GiB", Size(Decimal(1), 2048)),
    ("azure", "3GiB", Size(Decimal("1.5"), 3072)),
])
def test_memory_alone_gets_the_fewest_vcpu_that_can_hold_it(provider, memory, expected):
    assert fill({"memory": memory}, provider) == expected


@pytest.mark.parametrize("provider, cpu, expected", [
    ("google-cloud", 4, Size(Decimal(4), 2048)),
    ("aws", 1, Size(Decimal(1), 2048)),
    ("aws", 0.5, Size(Decimal("0.5"), 1024)),
    ("azure", 0.25, Size(Decimal("0.25"), 512)),
    ("azure", 2, Size(Decimal(2), 4096)),
])
def test_cpu_alone_gets_the_least_memory_that_cpu_allows(provider, cpu, expected):
    assert fill({"cpu": cpu}, provider) == expected


@pytest.mark.parametrize("provider, value, words", [
    ("google-cloud", {"cpu": 3}, "cpu must be one of 1, 2, 4, 6, or 8"),
    ("google-cloud", {"cpu": 1, "memory": "8GiB"}, "1 vCPU cannot have 8GiB on Google Cloud; "
                                                   "it takes 1 vCPU with 512MiB to 4GiB"),
    ("google-cloud", {"memory": "256MiB"}, "Google Cloud has no size with 256MiB"),
    ("aws", {"cpu": 0.25, "memory": "1536MiB"}, "it takes 0.25 vCPU with 512MiB, 1GiB, or 2GiB"),
    ("aws", {"cpu": 1, "memory": "1GiB"}, "it takes 1 vCPU with 2GiB to 8GiB in steps of 1GiB"),
    ("azure", {"cpu": 1, "memory": "4GiB"}, "1 vCPU cannot have 4GiB on Azure; it takes 1 vCPU with 2GiB"),
    ("azure", {"cpu": 4}, "cpu must be one of 0.25, 0.5"),
    ("azure", {"memory": "2G"}, "memory must be a size such as 512MiB or 2GiB"),
    ("aws", {"cpu": True}, "cpu must be one of"),
])
def test_a_size_the_provider_does_not_take_says_which_sizes_it_does(provider, value, words):
    with pytest.raises(ConfigError, match=r"^resources") as raised:
        fill(value, provider)
    assert words in str(raised.value)


def test_validate_names_the_file_and_key_of_a_size_google_cloud_cannot_run(project):
    (project / "pdt.yml").write_text("platform:\n  provider: google-cloud\n")
    add_app(project, "warehouse", "job:\n  schedule: daily\nresources:\n  cpu: 1\n"
                                  "  memory: 8GiB\n")
    assert validate_app("warehouse") == [
        "warehouse/pdt.yml: resources: 1 vCPU cannot have 8GiB on Google Cloud; "
        "it takes 1 vCPU with 512MiB to 4GiB"]


def test_validate_refuses_an_unknown_resources_key(project):
    (project / "pdt.yml").write_text("platform:\n  provider: aws\n")
    add_app(project, "warehouse", "resources:\n  memory: 2GiB\n  disk: 10GiB\n")
    assert validate_app("warehouse") == [
        "warehouse/pdt.yml: resources: unknown key 'disk'"]


def test_a_job_on_windows_is_told_to_remove_resources(project):
    (project / "pdt.yml").write_text("platform:\n  provider: windows\n")
    add_app(project, "warehouse", "resources:\n  memory: 2GiB\n")
    assert validate_app("warehouse") == [
        "warehouse/pdt.yml: resources sizes a container in the cloud, and the windows provider "
        "runs the app on this PC; remove the key"]


def test_resources_in_job_is_pointed_to_the_top_level(project):
    (project / "pdt.yml").write_text("platform:\n  provider: aws\n")
    add_app(project, "warehouse", "job:\n  resources:\n    memory: 2GiB\n")
    assert any("job: 'resources' belongs in the top level of the app's pdt.yml" in problem
               for problem in validate_app("warehouse"))


def test_size_reads_resources_from_the_app(project):
    (project / "pdt.yml").write_text("platform:\n  provider: google-cloud\n")
    add_app(project, "warehouse", "resources:\n  memory: 2GiB\n")
    assert validate_app("warehouse") == []
    assert sizes.size(merged_app("warehouse"), "google-cloud") == Size(Decimal(1), 2048)


def test_resources_in_the_apps_entry_is_read_and_named_there(project):
    (project / "pdt.yml").write_text("platform:\n  provider: google-cloud\napps:\n"
                                     "  - name: warehouse\n    resources:\n      cpu: 3\n")
    add_app(project, "warehouse", "job:\n  schedule: daily\n")
    assert validate_app("warehouse") == [
        "pdt.yml: apps entry 'warehouse': resources.cpu must be one of 1, 2, 4, 6, or 8"]


# Google Cloud

SA = "pdt-job-warehouse@my-project.iam.gserviceaccount.com"


def google_body(current=None, size=default("google-cloud")):
    return deploy_google_cloud.run_job_body(current, "pdt-warehouse", "my-project", "image@1",
                                            SA, {"managed-by": "pdt"}, [], "", size)


def limits(body):
    container = body["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]
    return container["resources"]["limits"]


def test_a_cloud_run_job_gets_the_size_as_limits():
    assert limits(google_body(size=Size(Decimal(2), 4096))) == {"cpu": "2000m", "memory": "4096Mi"}


def test_a_cloud_run_job_that_cloud_run_describes_at_the_same_size_is_not_written():
    current = google_body()
    limits(current).update({"cpu": "1000m", "memory": "512Mi"})
    assert google_body(current) is None


def test_a_new_size_rewrites_the_cloud_run_job_and_keeps_its_other_limits():
    current = google_body()
    limits(current)["nvidia.com/gpu"] = "1"
    body = google_body(current, Size(Decimal(1), 2048))
    assert limits(body) == {"cpu": "1000m", "memory": "2048Mi", "nvidia.com/gpu": "1"}


def test_a_size_set_by_hand_on_the_cloud_run_job_goes_back_to_the_config():
    current = google_body()
    limits(current)["memory"] = "2Gi"
    assert limits(google_body(current))["memory"] == "512Mi"


# AWS

def test_the_batch_job_definition_asks_fargate_for_the_size():
    definition = deploy_aws_batch.desired_job_definition(
        deploy_aws_batch.resource_names("warehouse"), "image", "us-east-1", "arn:execution",
        "arn:job", "arn:secret", {}, Size(Decimal("0.5"), 3072))
    assert {item["type"]: item["value"]
            for item in definition["containerProperties"]["resourceRequirements"]} == {
        "VCPU": "0.5", "MEMORY": "3072"}


# Azure

def azure_body(size):
    return deploy_azure_container_apps.job_body(
        "pdtregistry", "pdt-warehouse-1", "image", "0 0 * * *", "/identity", None, None,
        "warehouse", "f" * 32, size=size)


def test_the_container_apps_job_gets_the_size_in_the_form_az_takes():
    container = azure_body(Size(Decimal("1.5"), 3072))["properties"]["template"]["containers"][0]
    assert container["resources"] == {"cpu": 1.5, "memory": "3.0Gi"}


def test_a_container_apps_job_azure_describes_at_the_same_size_compares_equal():
    body = azure_body(Size(Decimal(1), 2048))
    described = azure_body(Size(Decimal(1), 2048))
    described["properties"]["template"]["containers"][0]["resources"] = {
        "cpu": 1, "memory": "2Gi", "ephemeralStorage": ""}
    normalized = deploy_azure_container_apps.normalized_job
    assert normalized(described) == normalized(body)
    assert normalized(described) != normalized(azure_body(Size(Decimal(2), 4096)))


def test_the_azure_estimate_prices_the_size():
    prices = {"vCPU": 1.0, "memory": 10.0, "registry": 0.0, "Key Vault": 0.0, "storage": 0.0}
    items = deploy_azure_container_apps.priced_items(1, 1, "1 s", 0, None, prices, Size(Decimal(2), 4096))
    assert items[0] == ("Container Apps job: ~1 runs x 1 s x 2 vCPU / 4 GiB", 42.0)
