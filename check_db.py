import os

import psycopg
from dotenv import load_dotenv

load_dotenv()
database_url = os.getenv("DATABASE_URL")
if not database_url:
    raise RuntimeError("DATABASE_URL must be configured")

with psycopg.connect(database_url) as connection:
    counts = connection.execute(
        "SELECT table_type, COUNT(*) AS count FROM information_schema.tables "
        "WHERE table_schema = current_schema() GROUP BY table_type"
    ).fetchall()
    counts_by_type = {row[0]: row[1] for row in counts}
print(counts_by_type.get("BASE TABLE", 0), "tables,",
      counts_by_type.get("VIEW", 0), "views")
