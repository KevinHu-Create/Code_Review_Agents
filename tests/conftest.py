"""PostgreSQL integration fixtures; every test owns a disposable schema."""

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from github_ai_review.persistence import CheckpointStore

pytest_plugins = ["tests.support.recovery.plugin", "tests.support.business_eval"]


def pytest_addoption(parser):
    group = parser.getgroup("TD-Tech test isolation")
    group.addoption("--isolated-postgres", action="store_true", help="Create and clean up an owned PostgreSQL Docker container")
    group.addoption("--postgres-image", default="postgres:17-alpine", help="Locally available PostgreSQL image for isolated tests")


def pytest_collection_modifyitems(items):
    for item in items:
        layer = Path(str(item.path)).parent.name
        if layer in {"unit", "integration", "reliability"}:
            item.add_marker(getattr(pytest.mark, layer))


@pytest.fixture(scope="session")
def isolated_postgres(request):
    if not request.config.getoption("--isolated-postgres"):
        pytest.fail("Recovery eval requires --isolated-postgres; shared databases cannot be used")
    from tests.support.recovery.database import IsolatedPostgres
    with IsolatedPostgres(request.config.getoption("--postgres-image")) as database:
        yield database


@pytest.fixture(scope="session")
def postgres_url(request):
    if request.config.getoption("--isolated-postgres"):
        return request.getfixturevalue("isolated_postgres").url
    url = os.getenv("TEST_CHECKPOINT_DATABASE_URL")
    if not url:
        pytest.skip(
            "Set TEST_CHECKPOINT_DATABASE_URL to run PostgreSQL integration tests"
        )
    return url


@pytest.fixture
def postgres_schema(postgres_url):
    schema = "test_github_review_" + uuid.uuid4().hex
    yield schema
    # This exact randomly generated schema belongs solely to this test.
    with psycopg.connect(postgres_url) as connection:
        connection.execute(
            sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
        )


@pytest.fixture
def postgres_store(postgres_url, postgres_schema):
    with CheckpointStore(postgres_url, schema=postgres_schema) as store:
        yield store
