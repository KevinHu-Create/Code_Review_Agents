"""Recovery eval options and machine-readable reporting (opt-in)."""
import random
import uuid
from pathlib import Path

import pytest

from tests.support.recovery.report import build_report, fingerprint, save_report
from tests.support.recovery.scenarios import SCENARIOS


def pytest_addoption(parser):
    group = parser.getgroup("Recovery reliability eval")
    group.addoption("--recovery-eval", action="store_true", help="Run process-level recovery trials")
    group.addoption("--recovery-report", default="reports/recovery/latest.json")
    group.addoption("--recovery-repeats", type=int, default=1)
    group.addoption("--recovery-seed", type=int, default=20260916)


def pytest_configure(config):
    config.recovery_records = []
    config.recovery_selected = []
    config.recovery_environment = {}
    if config.getoption("--recovery-eval"):
        if config.getoption("--recovery-repeats") < 1:
            raise pytest.UsageError("--recovery-repeats must be positive")
        if not config.getoption("--isolated-postgres"):
            raise pytest.UsageError("Recovery eval requires --isolated-postgres; shared DB fault injection is forbidden")
        config.recovery_environment = fingerprint(Path(str(config.rootpath)))


def pytest_generate_tests(metafunc):
    if "recovery_case" not in metafunc.fixturenames:
        return
    rng = random.Random(metafunc.config.getoption("--recovery-seed"))
    cases = [(scenario, rng.randrange(2**31), repeat)
             for repeat in range(metafunc.config.getoption("--recovery-repeats")) for scenario in SCENARIOS]
    metafunc.parametrize("recovery_case", cases, ids=[f"{case.name}-{repeat}-{seed}" for case, seed, repeat in cases])


def pytest_collection_finish(session):
    for item in session.items:
        if hasattr(item, "callspec") and "recovery_case" in item.callspec.params:
            scenario, seed, repeat = item.callspec.params["recovery_case"]
            session.config.recovery_selected.append({"scenario": scenario.name, "provider": scenario.provider, "seed": seed,
                "category": scenario.category, "repeat": repeat})


@pytest.fixture(scope="session")
def recovery_output(request, isolated_postgres):
    request.config.recovery_environment["postgres"] = isolated_postgres.settings()
    path = Path(request.config.getoption("--recovery-report")).resolve()
    output = path.parent / (path.stem + "-artifacts") / uuid.uuid4().hex[:12]
    output.mkdir(parents=True, exist_ok=False)
    return output


@pytest.fixture
def recovery_records(request):
    return request.config.recovery_records


def pytest_sessionfinish(session, exitstatus):
    config = session.config
    if not config.getoption("--recovery-eval"):
        return
    final_fingerprint = fingerprint(Path(str(config.rootpath)))
    config.recovery_environment["workspace_changed_during_run"] = final_fingerprint["workspace_sha256"] != config.recovery_environment["workspace_sha256"]
    records = config.recovery_records
    observed = {(item["scenario"], item["seed"]) for item in records}
    for selected in config.recovery_selected:
        if (selected["scenario"], selected["seed"]) not in observed:
            records.append({**selected, "status": "not_run", "error": {"type": "setup_or_skip", "message": "Selected trial did not reach its runner"}})
    save_report(Path(config.getoption("--recovery-report")), build_report(records, config.recovery_environment, len(config.recovery_selected), exitstatus))


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--recovery-eval"):
        for item in items:
            if item.path.parent.name == "reliability":
                item.add_marker(pytest.mark.skip(reason="Use --recovery-eval --isolated-postgres"))
