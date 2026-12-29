from decimal import Decimal

from conftest import add_app
from pdt import config, web_app
from pdt.config import merged_app, validate_app
from pdt.sizes import Size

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
    assert any("list who may enter in allowed_domains, allowed_groups, or allowed_users" in p
               for p in validate_app("dashboard"))


def test_a_web_apps_size_and_scale_are_checked(project):
    (project / "pdt.yml").write_text(GOOGLE_CLOUD)
    add_app(project, "warehouse", "schedule: hourly\n")

    def app(resources="", web=""):
        text = CLOUD_WEB_APP.replace("web:\n", f"web:\n{web}", 1)
        add_app(project, "dashboard", text + (f"resources:\n{resources}" if resources else ""))
        return validate_app("dashboard")

    assert app("  cpu: 2\n  memory: 4GiB\n", "  timeout: 900\n") == []
    service = web_app.service(merged_app("dashboard"), "google-cloud")
    assert (service.size, service.timeout, service.max_instances) == (Size(Decimal(2), 4096), 900, 3)
    assert any("resources: 1 vCPU cannot have 8GiB on Google Cloud; it takes 1 vCPU with "
               "512MiB to 4GiB" in p for p in app("  cpu: 1\n  memory: 8GiB\n"))
    assert app("  cpu: 4\n") == []
    assert web_app.service(merged_app("dashboard"), "google-cloud").size == Size(Decimal(4), 2048)
    problems = app("  cpu: 3\n  disk: 9\n")
    assert any("resources.cpu must be one of 1, 2, 4, 6, or 8" in p for p in problems)
    assert any("disk" in p for p in problems)
    assert any("resources.memory must be a size" in p for p in app("  memory: 1TB\n"))
    assert any("web.min_instances must not be more than max_instances" in p
               for p in app(web="  min_instances: 4\n  max_instances: 2\n"))
    assert any("web.timeout must be a whole number from 1 to 3600" in p
               for p in app(web="  timeout: 0\n"))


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


def test_web_domain_takes_a_host_name_on_google_cloud_only(project):
    add_app(project, "warehouse", "schedule: hourly\n")

    def problems(domain, platform=GOOGLE_CLOUD):
        (project / "pdt.yml").write_text(platform)
        add_app(project, "dashboard", CLOUD_WEB_APP.replace("web:\n", f"web:\n  domain: {domain}\n"))
        return validate_app("dashboard")

    assert problems("dashboards.example.com") == []
    assert web_app.domain(merged_app("dashboard")) == "dashboards.example.com"
    assert any("no https:// and no path" in p for p in problems("https://dashboards.example.com"))
    assert any("no https:// and no path" in p for p in problems("example.com/app"))
    assert any("in lower case: dashboards.example.com" in p
               for p in problems("Dashboards.example.com"))
    assert any("needs at least one dot" in p for p in problems("dashboards"))
    assert any("needs at least one dot" in p for p in problems("-bad.example.com"))
    assert any("web.domain must be a host name" in p for p in problems("[]"))
    azure = problems("dashboards.example.com", "platform:\n  provider: azure\n")
    assert any("web.domain: a custom domain is not yet available on the azure provider; it "
               "works on google-cloud" in p for p in azure)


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


def test_allowed_users_and_external_accounts_validate(project):
    (project / "pdt.yml").write_text(
        GOOGLE_CLOUD + "  oauth_client_id: 123-abc.apps.googleusercontent.com\n")
    add_app(project, "dashboard", """\
app_profile: web
web:
  auth:
    provider: google
    allowed_users: [alice@example.com]
    external_accounts: true
""")
    assert validate_app("dashboard") == []
    add_app(project, "dashboard", """\
app_profile: web
web:
  auth:
    provider: google
    allowed_users: alice@example.com
    external_accounts: "yes"
""")
    problems = validate_app("dashboard")
    assert any("allowed_users must be a list of names" in p for p in problems)
    assert any("web.auth.external_accounts must be true or false" in p for p in problems)
    (project / "pdt.yml").write_text("platform:\n  provider: azure\n")
    add_app(project, "dashboard", """\
app_profile: web
web:
  auth:
    provider: microsoft
    allowed_users: [alice@example.com]
    external_accounts: true
""")
    assert any("web.auth.external_accounts is not yet available on the azure provider" in p
               for p in validate_app("dashboard"))


def test_platform_oauth_client_id_is_validated(project):
    (project / "pdt.yml").write_text(GOOGLE_CLOUD + "  oauth_client_id: ''\n")
    add_app(project, "warehouse", "schedule: hourly\n")
    add_app(project, "dashboard", CLOUD_WEB_APP)
    assert any("platform.oauth_client_id must be a non-empty OAuth client ID" in p
               for p in validate_app("dashboard"))


def test_validate_command_checks_google_oauth_client_and_secret(project, monkeypatch, capsys):
    from pdt import cli

    (project / "pdt.yml").write_text(GOOGLE_CLOUD)
    add_app(project, "dashboard", """\
app_profile: web
web:
  auth:
    provider: google
    external_accounts: true
    allowed_groups: [dashboards@partner.example]
""")
    monkeypatch.delenv(web_app.ENV_OAUTH_CLIENT_ID, raising=False)
    monkeypatch.delenv(web_app.ENV_OAUTH_CLIENT_SECRET, raising=False)
    monkeypatch.setattr("sys.argv", ["pdt", "validate"])
    assert cli.main() == 1
    assert "web.auth.external_accounts requires your own Google OAuth client" in (
        " ".join(capsys.readouterr().out.split()))

    (project / "pdt.yml").write_text(
        GOOGLE_CLOUD + "  oauth_client_id: 123-abc.apps.googleusercontent.com\n")
    assert cli.main() == 1
    assert f"{web_app.ENV_OAUTH_CLIENT_SECRET} is not set in .env" in (
        " ".join(capsys.readouterr().out.split()))

    monkeypatch.setenv(web_app.ENV_OAUTH_CLIENT_SECRET, "GOCSPX-secret")
    assert cli.main() == 0
    assert "Configuration is valid." in capsys.readouterr().out

    (project / "pdt.yml").write_text(GOOGLE_CLOUD)
    assert cli.main() == 1
    assert "platform.oauth_client_id is not set in pdt.yml" in (
        " ".join(capsys.readouterr().out.split()))
