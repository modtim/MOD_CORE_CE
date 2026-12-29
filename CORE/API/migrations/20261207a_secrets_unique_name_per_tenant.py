#!/usr/bin/env python3
"""12-07.SECRETS-UNIQUE-INDEX-NAME-PER-TENANT [V:1.1.5] - one LIVE secret per (tenant, name).

The service layer already answers 409 on a duplicate create (12-07.SECRETS-DUPLICATE-NAME-409,
e03f9b7884). This adds the database guarantee: a partial unique index

    uq_secrets_tenant_name_live ON secrets (tenant_id, name) WHERE deleted_at IS NULL

Soft-deleted rows are ignored (a deleted secret can be re-created or restored).

LEGACY DUPLICATES: a database that already holds two live rows with the same (tenant, name)
cannot take the index. This script therefore:
  * default (no flag)      DRY-RUN: prints the duplicate groups and the statements; changes nothing.
  * --commit               applies the index; if duplicates exist it STOPS (exit 3) and prints them.
  * --commit --dedupe      first soft-deletes the OLDER rows of each duplicate group
                           (policy NEWEST-LIVE-WINS: keep the row with the greatest created_at, then
                           the greatest id; ISO: soft state only, nothing is hard-deleted and no Vault
                           value is touched), then applies the index.
Idempotent (CREATE UNIQUE INDEX IF NOT EXISTS). A fresh DB already has the index from models.py.
NEVER applied to a live DB by a lane - the lead applies it:
    docker exec my_fastapi_app python3 migrations/20261207a_secrets_unique_name_per_tenant.py            # dry-run + report
    docker exec my_fastapi_app python3 migrations/20261207a_secrets_unique_name_per_tenant.py --commit --dedupe
"""
from __future__ import annotations

import argparse
import os
import sys

INDEX_NAME = "uq_secrets_tenant_name_live"

# Portable (PostgreSQL and SQLite >= 3.25) so the policy can be tested without a server.
DUPLICATE_GROUPS_SQL = """
SELECT tenant_id, name, COUNT(*) AS live_rows
FROM secrets
WHERE deleted_at IS NULL
GROUP BY tenant_id, name
HAVING COUNT(*) > 1
ORDER BY tenant_id, name
"""

# Rows to soft-delete: every live row except the newest of its (tenant, name) group.
DEDUPE_SQL = """
UPDATE secrets
SET deleted_at = CURRENT_TIMESTAMP
WHERE deleted_at IS NULL
  AND id IN (
    SELECT id FROM (
      SELECT id,
             ROW_NUMBER() OVER (
               PARTITION BY tenant_id, name
               ORDER BY created_at DESC, id DESC
             ) AS rn
      FROM secrets
      WHERE deleted_at IS NULL
    ) ranked
    WHERE rn > 1
  )
"""

CREATE_INDEX_SQL = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX_NAME} "
    "ON secrets (tenant_id, name) WHERE deleted_at IS NULL"
)


def _get_conn():
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    import database as _db  # type: ignore
    _db.initialize()
    eng = _db.get_engine()
    if eng is None:
        raise RuntimeError("Database engine is None; check Vault creds.")
    raw = eng.raw_connection()
    dbapi = (getattr(raw, "driver_connection", None)
             or getattr(raw, "connection", None) or raw)
    dbapi.autocommit = True
    return dbapi


def find_duplicates(cur) -> list[tuple]:
    cur.execute(DUPLICATE_GROUPS_SQL)
    return list(cur.fetchall())


def print_report(dups: list[tuple]) -> None:
    if not dups:
        print("duplicates: none (the unique index can be created as is)")
        return
    print(f"duplicates: {len(dups)} (tenant, name) group(s) hold more than one LIVE secret:")
    for tenant_id, name, n in dups:
        # names only, never values
        print(f"  tenant {tenant_id}  name {name!r}  live rows {n}")
    print("policy with --dedupe: keep the NEWEST row of each group, soft-delete the older ones "
          "(no hard delete, Vault values untouched)")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    p.add_argument("--commit", action="store_true",
                   help="Apply the index. Without this flag: dry-run (report only).")
    p.add_argument("--dedupe", action="store_true",
                   help="With --commit: soft-delete the older rows of duplicate groups first "
                        "(newest-live-wins).")
    args = p.parse_args(argv)

    print("STEP 1 report legacy duplicates")
    try:
        conn = _get_conn()
    except Exception as e:  # noqa: BLE001 - dry-run still prints the statements
        if args.commit:
            print(f"FAIL cannot connect: {e}")
            return 1
        print(f"(no database connection for the report: {e})")
        conn = None
    cur = conn.cursor() if conn is not None else None
    dups = find_duplicates(cur) if cur is not None else []
    if cur is not None:
        print_report(dups)

    if not args.commit:
        print("DRY  would (only with --commit --dedupe, only if duplicates exist):")
        print(DEDUPE_SQL.strip())
        print("DRY  would:")
        print(CREATE_INDEX_SQL)
        print("(dry-run; nothing executed; pass --commit to apply)")
        return 0

    if dups and not args.dedupe:
        print("STOP: legacy duplicates exist. Re-run with --commit --dedupe to keep the newest of each "
              "group and soft-delete the rest, or fix them by hand first.")
        return 3
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import _owner_role  # CE-MIGROLE-1: CE has no modTech role - owner at runtime
    set_role_ok = _owner_role.maybe_set_role(cur)
    try:
        if dups:
            cur.execute(DEDUPE_SQL)
            print(f"OK   soft-deleted older duplicates (rows affected: {cur.rowcount})")
        cur.execute(CREATE_INDEX_SQL)
        print(f"OK   {INDEX_NAME} ready")
    except Exception as e:  # noqa: BLE001
        print(f"FAIL {e}")
        return 1
    finally:
        if set_role_ok:
            cur.execute("RESET ROLE")
        cur.close()
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
