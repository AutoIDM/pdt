from conftest import add_app
from pdt import config, web_app
from pdt.config import merged_app, validate_app

GOOGLE_CLOUD = "platform:\n  provider: google-cloud\n"
CLOUD_WEB_APP = """\
app_profile: web
web:
  port: 8050
  auth:
    provider: google
    allowed_domains: [example.com]
storage:
  read: [warehouse]
"""


def test_an_app_with_no_profile_is_a_job(project):
    add_app(project, "my-report", "schedule: daily\n")
    assert merged_app("my-report")["app_profile"] == "job"
    assert validate_app("my-report") == []


def test_a_web_app_validates(project):
    (project / "pdt.yml").write_text(GOOGLE_CLOUD)
    add_app(project, "warehouse", "schedule: hourly\n")
    add_app(project, "dashboard", CLOUD_WEB_APP)
    assert validate_app("dashboard") == []
    app = merged_app("dashboard")
    assert app["app_profile"] == "web"
    assert app["storage"] is True
    assert app["storage_read"] == ["warehouse"]
    assert web_app.port(app) == 8050


def test_an_unknown_profile_is_refused(project):
    add_app(project, "my-report", "app_profile: batch\n")
    assert any("app_profile must be one of: job, web" in p for p in validate_app("my-report"))


def test_a_web_app_rejects_a_schedule(project):
    (project / "pdt.yml").write_text(GOOGLE_CLOUD)
    add_app(project, "dashboard", CLOUD_WEB_APP + "schedule: hourly\n")
    assert any("a web app runs all the time; remove the key" in p
               for p in validate_app("dashboard"))


def test_a_job_rejects_the_web_and_auth_sections(project):
    add_app(project, "my-report", "schedule: daily\nweb:\n  port: 80\n")
    assert any("only an app with app_profile: web uses this section" in p
               for p in validate_app("my-report"))


def test_a_web_app_is_never_open_to_everyone(project):
    (project / "pdt.yml").write_text(GOOGLE_CLOUD)
    add_app(project, "warehouse", "schedule: hourly\n")
    add_app(project, "dashboard", CLOUD_WEB_APP.replace("  auth:\n    provider: google\n"
                                                        "    allowed_domains: [example.com]\n", ""))
    assert any("web.auth.provider must be google" in p
               for p in validate_app("dashboard"))
    add_app(project, "dashboard", CLOUD_WEB_APP.replace("provider: google", "provider: public"))
    assert any("web.auth.provider must be google" in p
               for p in validate_app("dashboard"))
    add_app(project, "dashboard", "app_profile: web\nweb:\n  auth: public\n")
    assert any("web.auth: must be a mapping" in p for p in validate_app("dashboard"))
    add_app(project, "dashboard", "app_profile: web\nweb:\n  auth:\n    provider: google\n")
    assert any("list who may enter in allowed_domains, allowed_groups, or both" in p
               for p in validate_app("dashboard"))


def test_web_resources_are_checked(project):
    (project / "pdt.yml").write_text(GOOGLE_CLOUD)
    add_app(project, "warehouse", "schedule: hourly\n")
    base = CLOUD_WEB_APP.replace("web:\n", "web:\n  resources:\n    RES\n", 1)
    add_app(project, "dashboard", base.replace("RES", "cpu: 2\n    memory: 4GiB\n    timeout: 900"))
    assert validate_app("dashboard") == []
    assert web_app.resources(merged_app("dashboard"))["max_instances"] == 3
    add_app(project, "dashboard", base.replace("RES", "cpu: 1\n    memory: 8GiB"))
    assert any("1 vCPU needs from 512MiB to 4GiB" in p for p in validate_app("dashboard"))
    add_app(project, "dashboard", base.replace("RES", "cpu: 4"))
    assert any("4 vCPU needs from 2GiB to 16GiB" in p for p in validate_app("dashboard"))
    add_app(project, "dashboard", base.replace("RES", "cpu: 3\n    memory: 1TB\n    disk: 9"))
    problems = validate_app("dashboard")
    assert any("web.resources.cpu must be one of 1, 2, 4, 6, 8" in p for p in problems)
    assert any("web.resources.memory must be a size" in p for p in problems)
    assert any("disk" in p for p in problems)
    add_app(project, "dashboard", base.replace("RES", "min_instances: 4\n    max_instances: 2"))
    assert any("min_instances must not be more than max_instances" in p
               for p in validate_app("dashboard"))


def test_each_cloud_gate_is_a_known_pair(project):
    (project / "pdt.yml").write_text(GOOGLE_CLOUD)
    add_app(project, "warehouse", "schedule: hourly\n")
    add_app(project, "dashboard", CLOUD_WEB_APP)
    assert validate_app("dashboard") == []
    app = merged_app("dashboard")
    assert web_app.gate(app, "google-cloud") == "Identity-Aware Proxy"
    assert web_app.health_path(app) == "/"
    (project / "pdt.yml").write_text("platform:\n  provider: azure\n")
    assert any("not yet available on the azure provider" in p for p in validate_app("dashboard"))
    (project / "pdt.yml").write_text("platform:\n  provider: windows\n")
    assert any("not yet available on the windows provider" in p for p in validate_app("dashboard"))
    (project / "pdt.yml").write_text("platform:\n  provider: aws\n")
    assert any("not yet available on the aws provider" in p for p in validate_app("dashboard"))


def test_a_container_with_a_config_file_is_a_web_app(project):
    (project / "pdt.yml").write_text(GOOGLE_CLOUD)
    folder = project / "site"
    folder.mkdir()
    (folder / "Dockerfile").write_text("FROM nginx:alpine\n")
    (folder / "pdt.yml").write_text("app_profile: web\nweb:\n  port: 80\n  auth:\n"
                                    "    provider: google\n    allowed_domains: [example.com]\n")
    assert "site" in config.app_folders()
    assert validate_app("site") == []
    assert web_app.port(merged_app("site")) == 80
    (folder / "pdt.yml").unlink()
    assert "site" not in config.app_folders()


def test_storage_enabled_must_be_true_or_false(project):
    add_app(project, "my-report", "schedule: daily\nstorage:\n  enabled: maybe\n")
    assert any("storage.enabled must be true or false" in p for p in validate_app("my-report"))


def test_a_top_level_auth_section_points_at_web(project):
    (project / "pdt.yml").write_text(GOOGLE_CLOUD)
    add_app(project, "dashboard", "app_profile: web\nauth: public\n")
    assert any("auth" in p and "web.auth" in p for p in validate_app("dashboard"))


def test_a_job_takes_its_schedule_from_the_job_section_or_the_top_level(project):
    add_app(project, "report", "job:\n  schedule: hourly\n  timezone: America/Chicago\n")
    app = merged_app("report")
    assert app["schedule"] == "hourly" and app["timezone"] == "America/Chicago"
    assert validate_app("report") == []
    add_app(project, "old", "schedule: daily\n")
    assert merged_app("old")["schedule"] == "daily" and validate_app("old") == []
    add_app(project, "report", "job:\n  schedule: hourly\n  retries: 3\n")
    assert any("unknown key 'retries'" in p for p in validate_app("report"))


def test_memory_takes_any_case_and_short_units():
    for text in ("512MiB", "512mib", "512Mi", "512m", "512MB", "0.5g", "0.5GiB"):
        assert web_app.memory_mib(text) == 512, text
    for text in ("2GiB", "2g", "2G", "2gb", "2048M"):
        assert web_app.memory_mib(text) == 2048, text
    for text in ("512", "1.5m", "2TB", "lots", 512, None):
        assert web_app.memory_mib(text) is None, text


def test_job_resources_take_each_providers_default_and_the_least_memory_of_the_cpu(project):
    add_app(project, "report", "schedule: daily\n")
    app = merged_app("report")
    assert config.job_resources(app, "aws") == (0.25, 512)
    assert config.job_resources(app, "azure") == (0.5, 1024)
    assert config.job_resources(app, "google-cloud") == (1, 512)
    add_app(project, "report", "job:\n  resources:\n    cpu: 2\n")
    app = merged_app("report")
    assert config.job_resources(app, "aws") == (2, 4096)
    assert config.job_resources(app, "azure") == (2, 4096)
    add_app(project, "report", "job:\n  resources:\n    cpu: 1\n    memory: 3g\n")
    assert config.job_resources(merged_app("report"), "aws") == (1, 3072)


def test_job_resources_are_checked_for_the_provider(project):
    def problems(provider: str, resources: str) -> list[str]:
        (project / "pdt.yml").write_text(f"platform:\n  provider: {provider}\n")
        add_app(project, "report", f"schedule: daily\njob:\n  resources:\n    {resources}\n")
        return validate_app("report")

    assert problems("aws", "cpu: 1\n    memory: 4g") == []
    assert problems("azure", "cpu: 1.5") == []
    assert problems("google-cloud", "cpu: 2\n    memory: 8GiB") == []
    assert problems("windows", "cpu: 64") == []
    assert any("1 vCPU on the aws provider takes 2048MiB, 3072MiB" in p
               for p in problems("aws", "cpu: 1\n    memory: 1g"))
    assert any("job.resources.cpu must be one of 0.25, 0.5, 1, 2, 4, 8, 16 on the aws provider"
               in p for p in problems("aws", "cpu: 3"))
    assert any("on the azure provider 1 vCPU always gets 2GiB; remove the key" in p
               for p in problems("azure", "cpu: 1\n    memory: 1g"))
    assert any("job.resources.cpu must be one of 0.25, 0.5," in p
               for p in problems("azure", "cpu: 4"))
    assert any("job.resources.cpu must be one of 1, 2, 4, 6, 8 on the google-cloud provider" in p
               for p in problems("google-cloud", "cpu: 0.5"))
    assert any("4 vCPU on the google-cloud provider needs from 2GiB to 16GiB" in p
               for p in problems("google-cloud", "cpu: 4\n    memory: 1g"))
    assert any("job.resources.memory must be a size" in p
               for p in problems("google-cloud", "memory: 512"))
    assert any("unknown key 'disk'" in p for p in problems("aws", "disk: 9"))
