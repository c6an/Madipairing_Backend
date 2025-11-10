#!/usr/bin/env python3
"""
Ensure the target Postgres database exists, then run Alembic migrations.

Uses DATABASE_URL (postgresql+psycopg://USER:PASS@HOST:PORT/DBNAME).
If DBNAME doesn't exist, connects to the 'postgres' maintenance DB and creates it.
Then runs: alembic -c alembic.ini upgrade head
"""

from __future__ import annotations

import os
import subprocess
import sys
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy import create_engine


def ensure_db_exists(database_url: str) -> None:
    url = make_url(database_url)
    dbname = url.database
    if not dbname:
        print("[ensure-db] DATABASE_URL missing database name", file=sys.stderr)
        sys.exit(2)

    # Build admin URL pointing to maintenance DB 'postgres'
    admin_url = url.set(database="postgres")
    engine = create_engine(admin_url)
    try:
        with engine.connect() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname=:n"), {"n": dbname}
            ).scalar()
            if exists:
                print(f"[ensure-db] database '{dbname}' already exists")
            else:
                print(f"[ensure-db] creating database '{dbname}' …")
                # CREATE DATABASE must run outside transaction
                conn = conn.execution_options(isolation_level="AUTOCOMMIT")
                # Quote db name defensively
                safe = dbname.replace('"', '""')
                conn.exec_driver_sql(f'CREATE DATABASE "{safe}"')
                print("[ensure-db] create database done")
    finally:
        engine.dispose()


def run_alembic() -> None:
    print("[migrate] running alembic upgrade head …")
    try:
        subprocess.run([
            sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"
        ], check=True)
    except subprocess.CalledProcessError:
        # Handle multiple heads by upgrading all heads
        print("[migrate] 'head' failed (multiple heads?). Trying 'upgrade heads' …")
        subprocess.run([
            sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "heads"
        ], check=True)
    print("[migrate] done")


def main() -> int:
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        print("DATABASE_URL not set", file=sys.stderr)
        return 2
    ensure_db_exists(db_url)
    run_alembic()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
