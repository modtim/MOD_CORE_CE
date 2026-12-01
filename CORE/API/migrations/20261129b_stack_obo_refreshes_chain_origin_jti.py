#!/usr/bin/env python3
"""FIX-OBO-REFRESH-REVIEW-1129 (I-5) — stack_obo_refreshes.chain_origin_jti.

A NEW step (never an edit of the already-pushed 20261129a): mod_migrate.py
records each step by file STEM + sha256 (``release_steps``) and NEVER re-runs a
recorded step — a changed checksum is a loud WARNING + SKIPPED. So an ALTER
added INSIDE 20261129a would never reach a DB that already ran it (the dev DB,
any install built between fb6b03aba6 and this fix): the refresh route 500s
there because the claim INSERT and ``_refresh_depth`` both name the column.
A NEW step name is discovered, recorded and applied once.

Two statements, both idempotent:

    ALTER TABLE ... ADD COLUMN IF NOT EXISTS chain_origin_jti VARCHAR(64)
        NOT NULL DEFAULT ''   -> same type/default as models.py
        (``Column(String(64), nullable=False, default="", server_default="")``);
        a FRESH DB already has the column (``Base.metadata.create_all`` builds it
        from models.py), so this is a no-op there.

    UPDATE ... WHERE chain_origin_jti IS NULL OR chain_origin_jti = ''
        SET chain_origin_jti = old_jti
        -> the N-8 backfill. Rows written BEFORE the ALTER read '' (falsy), and
        ``routers/stack_obo.py:_chain_origin_jti`` then returns the token's OWN
        jti, so the chain identity RESTARTS at every legacy link and
        ``_refresh_depth`` counts 0 — the ``stacks.obo.refresh_max_count`` cap
        stops applying to a chain already mid-flight (an over-grant bounded only
        by the window). ``old_jti`` is the right seed: it is the token THAT ROW
        consumed — the earliest identity the row can prove, never empty
        (NOT NULL), one value per link — so every legacy row carries a chain
        identity and the count cap keeps applying per link instead of resetting
        to 0. It is not the true chain origin for a mid-chain row (that jti
        predates the ledger's knowledge), which is the conservative direction:
        a legacy chain keeps counting, it never counts LESS than it did.

Rows are history: never deleted. No FK at all (the jtis are opaque VARCHAR keys,
not ids, and the stack may be long gone while the record must survive — same
rule as stack_git_token_uses), so no ON DELETE SET NULL clause applies.

DRY-RUN by default; ``--commit`` applies. NEVER applied to the live DB by a
lane — the lead applies it.

Run inside the API container (the LEAD only):
    docker exec my_fastapi_app python3 \\
        migrations/20261129b_stack_obo_refreshes_chain_origin_jti.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

_TABLE = "stack_obo_refreshes"

_STATEMENTS = [
    (
        f"{_TABLE} chain_origin_jti — the chain's identity (I-5, new step)",
        f"""
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS chain_origin_jti
    VARCHAR(64) NOT NULL DEFAULT '';
""",
    ),
    (
        f"{_TABLE} backfill chain_origin_jti from old_jti (N-8)",
        f"""
UPDATE {_TABLE}
    SET chain_origin_jti = old_jti
    WHERE chain_origin_jti IS NULL OR chain_origin_jti = '';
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
                   help="Apply the ALTER + backfill. Without this flag, "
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
    print("chain_origin_jti column + legacy backfill ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
