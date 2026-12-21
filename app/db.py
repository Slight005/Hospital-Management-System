from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from flask import current_app, g


def get_db():
    if "db" not in g:
        database_url = current_app.config["DATABASE_URL"]
        if not database_url:
            raise RuntimeError("DATABASE_URL must be configured")
        g.db = psycopg.connect(
            database_url,
            row_factory=dict_row,
            autocommit=False,
        )
    return g.db


def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        if exc is not None:
            db.rollback()
        db.close()


def fetch_all(sql, params=()):
    with get_db().cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def fetch_one(sql, params=()):
    with get_db().cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def execute(sql, params=()):
    """Run a single write and commit it."""
    db = get_db()
    with db.cursor() as cur:
        cur.execute(sql, params)
    db.commit()
    return cur.rowcount


@contextmanager
def transaction(sync_user=True):
    """Group several writes so they all save, or none do.

        with transaction() as cur:
            cur.execute(...)
            cur.execute(...)
    """
    db = get_db()
    cur = db.cursor()
    try:
        yield cur
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        cur.close()
