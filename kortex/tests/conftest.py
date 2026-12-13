"""Tests use a throwaway database, kortex_test, on kortex-postgres.

They need the .env.postgres variables:
    uv run --env-file .env.postgres pytest
"""

import os
from decimal import Decimal

import psycopg
import pytest

from daemon.config import Settings, postgres_url_from_env

TEST_DB = "kortex_test"


@pytest.fixture(scope="session")
def database_url():
    if "POSTGRES_USER" not in os.environ:
        pytest.skip("needs kortex-postgres: uv run --env-file .env.postgres pytest")
    with psycopg.connect(postgres_url_from_env(), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DB}")
    yield postgres_url_from_env(TEST_DB)
    with psycopg.connect(postgres_url_from_env(), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")


@pytest.fixture
def clean_db(database_url):
    """An empty schema for each test; migrations run again on first use."""
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    return database_url


@pytest.fixture
def settings(clean_db):
    return Settings(database_url=clean_db, deep_daily_cap_usd=Decimal("1.00"))


@pytest.fixture
def anyio_backend():
    return "asyncio"
