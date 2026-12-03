#!/usr/bin/env python3
"""BUILD-LOG-PROTECTION-113 [V:1.1.3] — protect the conversation log at rest.

Owner owner 12-03 typed "Second": log EVERYTHING (full bodies) but protect the
conversation log at the SAME level as the data it can contain. This step gives
`llm_conversations` the columns that hold the protection:

    body_key_version  VARCHAR(64) NULL  (key id LABEL, e.g. 'tenant:7' — never
                        the key material)
    body_nonce        VARCHAR(32) NULL  (per-row AES-GCM nonce, base64)
    messages_ct       TEXT NULL         (AES-256-GCM envelope of `messages`)
    completion_ct     TEXT NULL         (AES-256-GCM envelope of `completion`)
    integrity_hash    VARCHAR(64) NULL  (per-tenant HMAC tamper chain, the
                        way permission_audit_logs chains — CMMC AU-9)
    previous_hash     VARCHAR(64) NULL  (the tenant's previous row's hash)
    marking           VARCHAR(64) NULL  (marking summary for the read gate)
    data_class        VARCHAR(32) NULL  (posture label, e.g. 'export_controlled')

Additive ONLY: the existing plaintext `messages` / `completion` columns stay
exactly as they are, so the already-applied step 20261202a_llm_conversations.py
is untouched and rows written before this step remain readable. NEW rows
write NULL there and keep their bodies in the *_ct envelopes
(services/log_protection.py seals them); the OLD rows are moved into envelopes
LAZILY by conversation_recording.encrypt_existing_rows — deliberately NOT by
this migration, which never reads or rewrites data (a migration that touches
every row of a live table is its own outage risk).

Index: (tenant_id, id) supports the per-tenant chain walk in
log_protection.verify_chain.

Idempotent: ALTER TABLE ... ADD COLUMN IF NOT EXISTS / CREATE INDEX IF NOT
EXISTS. No backfill, no data statements.

DRY-RUN by default; `--commit` applies. NEVER applied to the live DB by a lane
— the lead applies it (mod_migrate.py discovers this step by file STEM + sha256
and never re-runs a recorded step, so a NEW step name is required). Owner Tim's
yes is needed before it is applied anywhere (OPEN-QUESTIONS: 12-03 migration
apply). Run inside the API container (the LEAD only):
    docker exec my_fastapi_app python3 \\
        migrations/20261203a_llm_conversation_protection.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

_TABLE = "llm_conversations"

_STATEMENTS = [
    (
        f"{_TABLE} body-protection columns (envelope + chain + marking)",
        f"""
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS body_key_version VARCHAR(64);
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS body_nonce VARCHAR(32);
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS messages_ct TEXT;
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS completion_ct TEXT;
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS integrity_hash VARCHAR(64);
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS previous_hash VARCHAR(64);
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS marking VARCHAR(64);
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS data_class VARCHAR(32);
""",
    ),
    (
        f"{_TABLE} (tenant_id, id) — the per-tenant chain walk",
        f"""
CREATE INDEX IF NOT EXISTS ix_{_TABLE}_chain_walk
    ON {_TABLE} (tenant_id, id);
""",
    ),
]


def _get_conn():
    """Raw DBAPI connection (autocommit), exactly as the sibling steps
    (20261202a_llm_conversations, 20261129a/b) get one: the API container's
    own engine, never a URL re-parse of our own."""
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
                   help="Apply the DDL. Without this flag, dry-run only "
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
    print("llm_conversations protection columns ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
