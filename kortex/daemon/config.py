"""Settings, read once from the environment.

The daemon runs with kortex/.env.kortex (the Anthropic key) and
kortex/.env.postgres (database credentials) loaded into its environment.
"""

import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from psycopg.conninfo import make_conninfo

KORTEX_DIR = Path(__file__).resolve().parent.parent
POSTGRES_HOST = "127.0.0.1"
POSTGRES_PORT = 5433


@dataclass(frozen=True)
class Settings:
    database_url: str
    deep_daily_cap_usd: Decimal
    migrations_dir: Path = KORTEX_DIR / "db" / "migrations"

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=os.environ.get("KORTEX_DATABASE_URL") or postgres_url_from_env(),
            deep_daily_cap_usd=Decimal(os.environ.get("KORTEX_DEEP_DAILY_CAP_USD", "1.00")),
        )


def postgres_url_from_env(dbname: str | None = None) -> str:
    """Connection string for kortex-postgres, from the variables in .env.postgres."""
    return make_conninfo(
        host=POSTGRES_HOST,
        port=POSTGRES_PORT,
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        dbname=dbname or os.environ["POSTGRES_DB"],
    )
