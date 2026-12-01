#!/usr/bin/env python3
"""BUILD-OBO-REFRESH-ROUTE-1129 — stack_obo_refreshes (OBO refresh ledger).

The refresh route (POST /v1/stacks/{id}/on-behalf-of/refresh, slice-4 router)
mints a FRESH 120 s OBO token from an OLD one that has already expired or is
about to. The ledger below is what makes that safe WITHOUT trusting the
tokens' own claims:

    UNIQUE(stack_id, old_jti)  -> ONE refresh per old token. A replay of the
        same old jti is refused (403), so a captured refresh response cannot
        extend a chain and a stolen token cannot be traded twice.
    chain_origin_iat           -> the ORIGINAL token's iat, carried forward
        row to row; the total chain window is measured from THIS, never from
        the newest token's iat (which would let a chain stretch forever).
    chain_depth                -> refreshes since that origin; capped by the
        admin-tunable setting stacks.obo.refresh_max_count (default 5).

Rows are history: never deleted. No FK at all (the jtis are opaque VARCHAR
keys, not ids, and the stack may be long gone while the record must survive
— same rule as stack_git_token_uses), so no ON DELETE SET NULL clause
applies here.

Table:
    stack_obo_refreshes:
        id                BIGSERIAL PRIMARY KEY (never a DEFAULT max()-
                        subquery — Postgres rejects subqueries in DEFAULT)
        tenant_id         INTEGER NOT NULL
        stack_id          INTEGER NOT NULL
        old_jti           VARCHAR(64) NOT NULL
        new_jti           VARCHAR(64) NOT NULL
        service           VARCHAR(64) NOT NULL
        sub               VARCHAR(128) NOT NULL
        chain_origin_iat  BIGINT NOT NULL
        chain_depth       INTEGER NOT NULL DEFAULT 1
        created_at        TIMESTAMP NOT NULL DEFAULT now()
        UNIQUE (stack_id, old_jti)

Idempotent: CREATE TABLE / CREATE UNIQUE INDEX IF NOT EXISTS; safe to re-run.
Additive only.

DRY-RUN by default; `--commit` applies. NEVER applied to the live DB by a
lane — the lead applies it.

Run inside the API container (the LEAD only):
    docker exec my_fastapi_app python3 \\
        migrations/20261129a_stack_obo_refreshes.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

_TABLE = "stack_obo_refreshes"

_STATEMENTS = [
    (
        f"{_TABLE} table (OBO refresh ledger)",
        f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    id BIGSERIAL PRIMARY KEY,
    tenant_id INTEGER NOT NULL,
    stack_id INTEGER NOT NULL,
    old_jti VARCHAR(64) NOT NULL,
    new_jti VARCHAR(64) NOT NULL,
    service VARCHAR(64) NOT NULL,
    sub VARCHAR(128) NOT NULL,
    chain_origin_iat BIGINT NOT NULL,
    chain_depth INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP NOT NULL DEFAULT now()
);
""",
    ),
    (
        f"{_TABLE} unique (stack_id, old_jti) — one refresh per old token",
        f"""
CREATE UNIQUE INDEX IF NOT EXISTS ix_{_TABLE}_stack_old_jti
    ON {_TABLE} (stack_id, old_jti);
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
    print("OBO refresh ledger table ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
