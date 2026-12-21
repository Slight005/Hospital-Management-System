import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent


def main():
    load_dotenv(ROOT / ".env")
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL must be configured in .env or the environment")

    schema = (ROOT / "schema.sql").read_text(encoding="utf-8")
    with psycopg.connect(database_url, autocommit=False) as connection:
        existing_tables = connection.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'"
        ).fetchone()[0]
        if existing_tables:
            raise RuntimeError(
                "The database is not empty. Automatic migration from an existing schema "
                "is not supported; initialize only a new Neon database."
            )
        connection.execute(schema, prepare=False)
    print("Neon PostgreSQL schema initialized.")


if __name__ == "__main__":
    main()
