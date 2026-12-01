#!/usr/bin/env python3
"""BUILD-APPKEY-RUN-ENDPOINTS-1130 [V:1.1.2] — workflow_runs.initiated_by_api_key_id.

One statement, idempotent:

    ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS initiated_by_api_key_id
        BIGINT  -> same shape as models.py
        (``Column(Integer, nullable=True)``, NO FK: the key may be long gone and
        the record must survive - the same rule as the neighbouring
        ``initiated_by_stack_id`` pair, so no ON DELETE SET NULL clause applies);
        a FRESH DB already has the column (``Base.metadata.create_all`` builds it
        from models.py), so this is a no-op there.

NO backfill: rows written before this step carry NULL and fall back to the only
identity the row already carries (``triggered_by_user_id`` == the key's backing
service user AND the run's workflow inside the App's ``allowed_workflow_ids`` -
see services/app_key_scope.run_started_by_key). Rows are history: never deleted,
never rewritten.

DRY-RUN by default; ``--commit`` applies. NEVER applied to the live DB by a lane
- the lead applies it (mod_migrate.py discovers this step by file STEM + sha256
and never re-runs a recorded step, so a NEW step name is required, never an edit
of an applied one).

Run inside the API container (the LEAD only):
    docker exec my_fastapi_app python3 \\
        migrations/20261130a_workflow_runs_initiated_by_api_key.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

_TABLE = "workflow_runs"

_STATEMENTS = [
    (
        f"{_TABLE} initiated_by_api_key_id — which API key started the run "
        "(BUILD-APPKEY-RUN-ENDPOINTS-1130, additive, no backfill)",
        f"""
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS initiated_by_api_key_id BIGINT;
""",
    ),
]


def _get_conn():
    """Raw DBAPI connection (autocommit) for the ALTER, exactly as the sibling
    steps (20261129a/b) get one: the API container's own engine, never a URL
    re-parse of our own."""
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
                   help="Apply the ALTER. Without this flag, dry-run only "
                        "(nothing executed).")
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
    print("workflow_runs.initiated_by_api_key_id ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
