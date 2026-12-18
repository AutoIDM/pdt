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


def every_sizes():
    for name, cloud in providers.CLOUDS.items():
        yield f"{name} job", cloud.job
        if cloud.web:
            yield f"{name} web", cloud.web.sizes


@pytest.mark.parametrize("where, sizes", list(every_sizes()), ids=lambda value: str(value)[:20])
def test_sizes_are_exact_sorted_and_hold_their_default(where, sizes):
    assert all(isinstance(cpu, Decimal) for cpu in sizes.memory), where
    assert list(sizes.memory) == sorted(sizes.memory), where
    assert all(list(allowed) == sorted(allowed) and len(allowed) for allowed in sizes.memory.values())
    assert sizes.default_cpu in sizes.memory, where


@pytest.mark.parametrize("name", [name for name, cloud in providers.CLOUDS.items() if cloud.web])
def test_a_web_default_timeout_is_one_the_cloud_takes(name):
    web = providers.CLOUDS[name].web
    assert web.default_timeout in web.timeout
