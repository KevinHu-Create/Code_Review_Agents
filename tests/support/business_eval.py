"""Evaluation ownership is independent of unit/integration execution tiers."""
from pathlib import Path
import pytest
from evals.catalog import PROJECT, check_owners


def pytest_collection_modifyitems(items):
    owners = check_owners()
    for item in items:
        try:
            path = Path(str(item.path)).resolve().relative_to(PROJECT).as_posix()
        except ValueError:
            continue
        owner = owners.get(path)
        if owner:
            item.add_marker(getattr(pytest.mark, "eval_" + owner))
            if owner == "business":
                item.add_marker(pytest.mark.business)
