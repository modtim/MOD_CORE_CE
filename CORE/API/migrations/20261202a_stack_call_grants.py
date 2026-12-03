#!/usr/bin/env python3
"""BUILD-INGRESS-STACKCALL-GRANTS-113 [V:1.1.3] — stack_call_grants.

Default-deny caller grants for through-MOD stack calls. One row = one declared
caller of ``stack_id``:

    caller_kind  'app' | 'stack' | 'member_keys'
    caller_id    App id / stack id; 0 for member_keys (any same-tenant member)
    tenant_id    pinned to the target stack's tenant at write time

Table:
    stack_call_grants:
        id           BIGSERIAL PRIMARY KEY
        tenant_id    INTEGER NOT NULL
        stack_id     INTEGER NOT NULL REFERENCES persistent_stacks(id)
                     ON DELETE CASCADE (grants die with their stack)
        caller_kind  VARCHAR(16) NOT NULL
        caller_id    INTEGER NOT NULL DEFAULT 0
        created_by   INTEGER NULL
        created_at   TIMESTAMP NOT NULL DEFAULT now()
        UNIQUE (stack_id, caller_kind, caller_id)

Idempotent (IF NOT EXISTS); a fresh DB already has the table from
models.py create_all. DRY-RUN by default; ``--commit`` applies. NEVER applied
to the live DB by a lane - the lead applies it:
    docker exec my_fastapi_app python3 migrations/20261202a_stack_call_grants.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

_TABLE = "stack_call_grants"

_STATEMENTS = [
    (
        f"{_TABLE} table (caller grants for through-MOD stack calls)",
        f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    id BIGSERIAL PRIMARY KEY,
    tenant_id INTEGER NOT NULL,
    stack_id INTEGER NOT NULL REFERENCES persistent_stacks(id) ON DELETE CASCADE,
    caller_kind VARCHAR(16) NOT NULL,
    caller_id INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER,
    created_at TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT stack_call_grants_one_per_caller
        UNIQUE (stack_id, caller_kind, caller_id)
);
""",
    ),
    (
        f"{_TABLE} index on (tenant_id)",
        f"""
CREATE INDEX IF NOT EXISTS ix_{_TABLE}_tenant_id ON {_TABLE} (tenant_id);
""",
    ),
    (
        f"{_TABLE} index on (stack_id)",
        f"""
CREATE INDEX IF NOT EXISTS ix_{_TABLE}_stack_id ON {_TABLE} (stack_id);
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
    print("stack_call_grants table ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
