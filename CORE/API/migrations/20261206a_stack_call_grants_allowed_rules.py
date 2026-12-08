#!/usr/bin/env python3
"""12-06.STACKCALL-PATH-GRANTS [V:1.1.4] — stack_call_grants.allowed_rules.

Optional path-level limits on a stack call grant. One nullable JSONB column:

    stack_call_grants.allowed_rules  JSONB NULL
        NULL / empty = the grant covers the WHOLE target stack (unchanged).
        Otherwise a list of {"service"?, "methods"?, "path"} rules.

Idempotent (ADD COLUMN IF NOT EXISTS); a fresh DB already has the column from
models.py create_all. DRY-RUN by default; ``--commit`` applies. NEVER applied
to the live DB by a lane - the lead applies it:
    docker exec my_fastapi_app python3 migrations/20261206a_stack_call_grants_allowed_rules.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

_TABLE = "stack_call_grants"

_STATEMENTS = [
    (
        f"{_TABLE}.allowed_rules column (optional path-level limits)",
        f"""
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS allowed_rules JSONB;
""",
    ),
]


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


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__.split("\n")[0], allow_abbrev=False)
    p.add_argument("--commit", action="store_true",
                   help="Apply the CREATE steps. Without this flag, "
                        "dry-run only (nothing executed).")
    args = p.parse_args()

    if not args.commit:
        for label, sql in _STATEMENTS:
            print(f"DRY  would: {label}")
            print(sql.rstrip())
        print(f"(dry-run; {len(_STATEMENTS)} statement(s), nothing executed; "
              "pass --commit to apply)")
        return 0

    conn = _get_conn()
    cur = conn.cursor()
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import _owner_role  # CE-MIGROLE-1: CE has no modTech role — owner at runtime
    set_role_ok = _owner_role.maybe_set_role(cur)
    for label, sql in _STATEMENTS:
        try:
            cur.execute(sql)
        except Exception as e:  # noqa: BLE001
            print(f"FAIL {label}: {e}")
            return 1
        print(f"OK   {label}")
    if set_role_ok:
        cur.execute("RESET ROLE")
    cur.close()
    conn.close()
    print("stack_call_grants.allowed_rules ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
