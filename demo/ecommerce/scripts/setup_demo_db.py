#!/usr/bin/env python
"""Create/reuse a standalone demo database and apply selected migrations + seed.

This is only for interactive demo steps that need a real database (running the
repository, inspecting plans, or showing live-vs-migration schema drift).
TraceImpact's benchmark/check/gate/verify commands use their own isolated
``scratch`` databases and do not need this script.

Safety rules:
  * the maintenance DSN is only used to CREATE DATABASE (never dropped unless
    ``--recreate`` is passed);
  * the target database name must start with ``traceimpact_`` so it cannot point
    at a normal application database by accident;
  * migrations are applied only to that dedicated demo database.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

import psycopg2
from psycopg2 import sql as pg_sql

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "migrations"
SEED = ROOT / "seed.py"


def _replace_db(dsn: str, database: str) -> str:
    # Simple URL replacement is enough for the local PostgreSQL DSNs used by
    # the demo (postgresql://[user[:pass]@]host[:port]/db?params).
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, "/" + database, parts.query, parts.fragment))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--maintenance-db",
        default=os.environ.get("TRACEIMPACT_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or "postgresql://postgres:postgres@localhost:5432/postgres",
        help="DSN of a maintenance database on the server (role needs CREATEDB)",
    )
    parser.add_argument(
        "--database",
        default="traceimpact_ecommerce_demo",
        help="Dedicated demo database name (must start with traceimpact_)",
    )
    parser.add_argument("--recreate", action="store_true", help="Drop and recreate the demo database first")
    parser.add_argument(
        "--exclude-fix",
        action="store_true",
        help="Apply only 001 and 002 (regressed schema) instead of the fixed schema",
    )
    parser.add_argument(
        "--orders",
        type=int,
        default=int(os.environ.get("TRACEIMPACT_DATASET_SIZE", "4000")),
        help="Number of orders to seed",
    )
    args = parser.parse_args()

    if not args.database.startswith("traceimpact_"):
        raise SystemExit("Refusing: --database must start with 'traceimpact_' (use a dedicated demo database).")

    admin = psycopg2.connect(args.maintenance_db)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (args.database,))
            exists = cur.fetchone() is not None
            if exists and args.recreate:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid()",
                    (args.database,),
                )
                cur.execute(pg_sql.SQL("DROP DATABASE IF EXISTS {}").format(pg_sql.Identifier(args.database)))
                exists = False
            if not exists:
                cur.execute(pg_sql.SQL("CREATE DATABASE {}").format(pg_sql.Identifier(args.database)))
    finally:
        admin.close()

    demo_dsn = _replace_db(args.maintenance_db, args.database)
    conn = psycopg2.connect(demo_dsn)
    conn.autocommit = True
    try:
        files = sorted(MIGRATIONS.glob("*.sql"))
        if args.exclude_fix:
            files = [path for path in files if not path.name.startswith("003")]
        for path in files:
            with conn.cursor() as cur:
                cur.execute(path.read_text(encoding="utf-8"))
            print(f"applied {path.name}")
    finally:
        conn.close()

    env = os.environ.copy()
    env["TRACEIMPACT_DATABASE_URL"] = demo_dsn
    env["TRACEIMPACT_DATASET_SIZE"] = str(max(200, args.orders))
    subprocess.run([sys.executable, str(SEED)], env=env, check=True, cwd=str(ROOT))
    print(f"DEMO_DATABASE_URL={demo_dsn}")


if __name__ == "__main__":
    main()
