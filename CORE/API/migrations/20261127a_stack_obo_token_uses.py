#!/usr/bin/env python3
"""identity-slice-3 — stack_obo_token_uses + workflow_runs initiator columns.

Per STACK-CALL-CALLER-IDENTITY-DESIGN.md (sections 1b, 2b-5, 2b-7): when a
run is started through the on-behalf-of endpoint, the run row records WHICH
stack asked for it, and every OBO token USE is recorded so the jti is burned
(single effective use, design 1c-5).

Columns / table:
    workflow_runs.initiated_by_stack_id     INTEGER NULL  (no FK: the stack
                                                          may be long gone;
                                                          the record survives)
    workflow_runs.initiated_by_stack_service VARCHAR NULL
    stack_obo_token_uses:
        id                 BIGSERIAL PRIMARY KEY (never a DEFAULT max()-
                           subquery — Postgres rejects subqueries in DEFAULT)
        tenant_id          INTEGER NOT NULL
        stack_id           INTEGER NOT NULL
        jti                VARCHAR(64) NOT NULL
        request_hash       VARCHAR(64) NOT NULL
        workflow_run_id    INTEGER NULL REFERENCES workflow_runs (id)
                           ON DELETE SET NULL  (two words)
        created_at         TIMESTAMP DEFAULT now()
        UNIQUE (stack_id, jti)  — the single-use burn

Idempotent: ALTER TABLE ... ADD COLUMN IF NOT EXISTS / CREATE TABLE /
CREATE UNIQUE INDEX IF NOT EXISTS; safe to re-run. Additive only.

DRY-RUN by default; `--commit` applies. NEVER applied to the live DB by a
lane — the lead applies it.

Run inside the API container:
    docker exec my_fastapi_app python3 \\
        migrations/20261127a_stack_obo_token_uses.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

_TABLE = "stack_obo_token_uses"

_STATEMENTS = [
    (
        "workflow_runs.initiated_by_stack_id column",
        """
ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS
    initiated_by_stack_id INTEGER NULL;
""",
    ),
    (
        "workflow_runs.initiated_by_stack_service column",
        """
ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS
    initiated_by_stack_service VARCHAR NULL;
""",
    ),
    (
        f"{_TABLE} table (OBO token use / jti burn)",
        f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    id BIGSERIAL PRIMARY KEY,
    tenant_id INTEGER NOT NULL,
    stack_id INTEGER NOT NULL,
    jti VARCHAR(64) NOT NULL,
    request_hash VARCHAR(64) NOT NULL,
    workflow_run_id INTEGER NULL REFERENCES workflow_runs (id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL DEFAULT now()
);
""",
    ),
    (
        f"{_TABLE} unique (stack_id, jti) — single-use burn",
        f"""
CREATE UNIQUE INDEX IF NOT EXISTS ix_{_TABLE}_stack_jti
    ON {_TABLE} (stack_id, jti);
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
                   help="Apply the ALTER/CREATE steps. Without this flag, "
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
    print("identity-slice-3 ready: stack_obo_token_uses + initiator columns.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
