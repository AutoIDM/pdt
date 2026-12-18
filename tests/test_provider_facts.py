import ast
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from pdt import config, providers
from pdt.providers.cloud import Cloud

FACTS = Path(providers.__file__).parent


@pytest.mark.parametrize("path", sorted(FACTS.glob("*.py")), ids=lambda path: path.name)
def test_a_provider_facts_module_imports_only_the_standard_library(path):
    imported = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            imported.add(node.module)
    outside = {name for name in imported
               if name.split(".")[0] not in sys.stdlib_module_names | {"__future__"}
               and not name.startswith("pdt.providers")}
    assert outside == set()


def test_every_cloud_provider_has_a_cloud():
    assert set(providers.CLOUDS) == set(config.CONTAINER_PROVIDERS)
    assert all(isinstance(cloud, Cloud) for cloud in providers.CLOUDS.values())


@pytest.mark.parametrize("name", list(providers.CLOUDS))
def test_a_size_table_is_exact_sorted_and_holds_each_default(name):
    cloud = providers.CLOUDS[name]
    assert all(isinstance(cpu, Decimal) for cpu in cloud.memory_mib_by_vcpu)
    assert list(cloud.memory_mib_by_vcpu) == sorted(cloud.memory_mib_by_vcpu)
    assert all(len(allowed) and list(allowed) == sorted(allowed) for allowed in cloud.memory_mib_by_vcpu.values())
    assert cloud.job_cpu in cloud.memory_mib_by_vcpu
    assert cloud.web is None or cloud.web.cpu in cloud.memory_mib_by_vcpu


@pytest.mark.parametrize("name", [name for name, cloud in providers.CLOUDS.items() if cloud.web])
def test_a_web_default_timeout_is_one_the_cloud_takes(name):
    web = providers.CLOUDS[name].web
    assert web.default_timeout in web.timeout
