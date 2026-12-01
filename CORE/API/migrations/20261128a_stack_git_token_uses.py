#!/usr/bin/env python3
"""GIT-BROKER-TOKEN-1128 — stack_git_token_uses (git token jti use-gate).

Per the brokered-git-credentials CONTRACT (C5, owner Tim 11-28 option B2):
every mod-stack-git-v1 token's jti gets ONE row here with per-phase USE
counters. Git protocol v2 makes a clone THREE HTTP calls (info/refs, ls-refs
POST, fetch POST) and a large push may add a probe POST, so the burn is
COUNTER-BOUNDED, not single-use: the broker's consume_git_token_use runs ONE
atomic UPDATE ... WHERE <phase>_uses < limit (limits are module constants
GIT_TOKEN_MAX_INFO_REFS_USES=2 / GIT_TOKEN_MAX_RPC_USES=6, not settings).
Rows are history: never deleted.

Table:
    stack_git_token_uses:
        id              BIGSERIAL PRIMARY KEY (never a DEFAULT max()-
                        subquery — Postgres rejects subqueries in DEFAULT)
        tenant_id       INTEGER NOT NULL
        stack_id        INTEGER NOT NULL
        jti             VARCHAR(64) NOT NULL
        alias           VARCHAR(32) NOT NULL
        op              VARCHAR(8) NOT NULL
        info_refs_uses  INTEGER NOT NULL DEFAULT 0
        rpc_uses        INTEGER NOT NULL DEFAULT 0
        created_at      TIMESTAMP NOT NULL DEFAULT now()
        last_used_at    TIMESTAMP NULL
        UNIQUE (stack_id, jti)

No FK at all (the stack may be long gone; the record survives), so no ON
DELETE clause is needed here.

Idempotent: CREATE TABLE / CREATE UNIQUE INDEX IF NOT EXISTS; safe to re-run.
Additive only.

DRY-RUN by default; `--commit` applies. NEVER applied to the live DB by a
lane — the lead applies it.

Run inside the API container (the LEAD only):
    docker exec my_fastapi_app python3 \\
        migrations/20261128a_stack_git_token_uses.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

_TABLE = "stack_git_token_uses"

_STATEMENTS = [
    (
        f"{_TABLE} table (git token jti use-gate counters)",
        f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    id BIGSERIAL PRIMARY KEY,
    tenant_id INTEGER NOT NULL,
    stack_id INTEGER NOT NULL,
    jti VARCHAR(64) NOT NULL,
    alias VARCHAR(32) NOT NULL,
    op VARCHAR(8) NOT NULL,
    info_refs_uses INTEGER NOT NULL DEFAULT 0,
    rpc_uses INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP NOT NULL DEFAULT now(),
    last_used_at TIMESTAMP NULL
);
""",
    ),
    (
        f"{_TABLE} unique (stack_id, jti) — one gate row per token",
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
    print("git-broker token use-gate table ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
