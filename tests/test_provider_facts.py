import ast
import sys
from pathlib import Path

import pytest

from pdt import config, providers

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


def test_every_cloud_provider_has_a_facts_module_with_job_sizes():
    assert set(providers.CLOUDS) == set(config.CONTAINER_PROVIDERS)
    for facts in providers.CLOUDS.values():
        assert facts.JOB_DEFAULT_CPU in facts.JOB_MEMORY
        assert list(facts.JOB_MEMORY) == sorted(facts.JOB_MEMORY)
