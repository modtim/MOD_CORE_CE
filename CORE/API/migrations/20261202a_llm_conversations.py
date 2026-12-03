#!/usr/bin/env python3
"""BUILD-LLM-CHAT-RECORDING-113 [V:1.1.3] — llm_conversations + attribution.

Owner owner 12-02: "all data going through MOD MUST be logged. PERIOD". This step
creates the table that holds the CONVERSATION itself (the request messages and
the model's reply), attributed to tenant + user + app + key id + stack.

Table llm_conversations:
    id                 BIGSERIAL PRIMARY KEY (never a DEFAULT max()-subquery
                       — Postgres rejects subqueries in DEFAULT)
    tenant_id          INTEGER NULL REFERENCES tenants(id)   ON DELETE SET NULL
    user_id            INTEGER NULL REFERENCES users(id)     ON DELETE SET NULL
    stack_id           INTEGER NULL REFERENCES persistent_stacks(id)
                       ON DELETE SET NULL  (every FK clause is two words)
    app_id             INTEGER NULL  (no FK: the `apps` table is not FK'd by
                       design — same rule as tenant_llm_calls.app_id)
    api_key_id         BIGINT NULL   (no FK: the key may be long gone; the
                       record survives. id ONLY — never key material)
    request_id         VARCHAR(128) NULL  (x-request-id correlation)
    model              VARCHAR(255) NOT NULL
    endpoint           VARCHAR(16)  NOT NULL DEFAULT 'chat'
    stream             BOOLEAN      NOT NULL DEFAULT false
    messages           JSONB NULL   (the request as sent; image parts reduced
                       to {type, detail, bytes, sha256} — a data: URI is
                       NEVER persisted)
    completion         JSONB NULL   (the reply; for stream:true the reassembled
                       SSE deltas)
    request_sha256     VARCHAR(64) NULL
    completion_sha256  VARCHAR(64) NULL
    prompt_tokens      INTEGER NOT NULL DEFAULT 0
    completion_tokens  INTEGER NOT NULL DEFAULT 0
    finish_reason      VARCHAR(16) NULL
    status             VARCHAR(16) NOT NULL DEFAULT 'success'
    truncated          BOOLEAN NOT NULL DEFAULT false
    size_bytes         BIGINT NOT NULL DEFAULT 0
    latency_ms         INTEGER NOT NULL DEFAULT 0
    created_at         TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
    deleted_at         TIMESTAMP WITH TIME ZONE NULL  (soft delete ONLY — ISO
                       27001; NO hard delete, NO append-only trigger: the
                       soft-delete stamp IS the DSAR/erasure path)

Also: tenant_llm_calls.api_key_id BIGINT (the same attribution on the existing
metering row, so the two tables agree on WHICH key made the call).

Indexes: (tenant_id, created_at DESC), (tenant_id, model), (user_id), (app_id),
(api_key_id), (request_id).

Idempotent: CREATE TABLE / CREATE INDEX IF NOT EXISTS, ALTER ... ADD COLUMN
IF NOT EXISTS. Additive only; no backfill (rows written before this step carry
NULL and stay readable).

DRY-RUN by default; `--commit` applies. NEVER applied to the live DB by a lane
— the lead applies it (mod_migrate.py discovers this step by file STEM + sha256
and never re-runs a recorded step, so a NEW step name is required).

Run inside the API container (the LEAD only):
    docker exec my_fastapi_app python3 \\
        migrations/20261202a_llm_conversations.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

_TABLE = "llm_conversations"

_STATEMENTS = [
    (
        f"{_TABLE} table (recorded model conversations)",
        f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    id BIGSERIAL PRIMARY KEY,
    tenant_id INTEGER NULL REFERENCES tenants (id) ON DELETE SET NULL,
    user_id INTEGER NULL REFERENCES users (id) ON DELETE SET NULL,
    stack_id INTEGER NULL REFERENCES persistent_stacks (id) ON DELETE SET NULL,
    app_id BIGINT NULL,
    api_key_id BIGINT NULL,
    request_id VARCHAR(128) NULL,
    model VARCHAR(255) NOT NULL,
    endpoint VARCHAR(16) NOT NULL DEFAULT 'chat',
    stream BOOLEAN NOT NULL DEFAULT false,
    messages JSONB NULL,
    completion JSONB NULL,
    request_sha256 VARCHAR(64) NULL,
    completion_sha256 VARCHAR(64) NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    finish_reason VARCHAR(16) NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'success',
    truncated BOOLEAN NOT NULL DEFAULT false,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    deleted_at TIMESTAMP WITH TIME ZONE NULL
);
""",
    ),
    (
        f"{_TABLE} (tenant_id, created_at DESC) — the tenant read route's scan",
        f"""
CREATE INDEX IF NOT EXISTS ix_{_TABLE}_tenant_created
    ON {_TABLE} (tenant_id, created_at DESC);
""",
    ),
    (
        f"{_TABLE} (tenant_id, model) — per-model filtering",
        f"""
CREATE INDEX IF NOT EXISTS ix_{_TABLE}_tenant_model
    ON {_TABLE} (tenant_id, model);
""",
    ),
    (
        f"{_TABLE} user_id / app_id / api_key_id / request_id lookups",
        f"""
CREATE INDEX IF NOT EXISTS ix_{_TABLE}_user
    ON {_TABLE} (user_id);
CREATE INDEX IF NOT EXISTS ix_{_TABLE}_app
    ON {_TABLE} (app_id);
CREATE INDEX IF NOT EXISTS ix_{_TABLE}_api_key
    ON {_TABLE} (api_key_id);
CREATE INDEX IF NOT EXISTS ix_{_TABLE}_request_id
    ON {_TABLE} (request_id);
""",
    ),
    (
        "tenant_llm_calls.api_key_id — same key attribution on the metering row",
        f"""
ALTER TABLE tenant_llm_calls ADD COLUMN IF NOT EXISTS api_key_id BIGINT;
""",
    ),
]


def _get_conn():
    """Raw DBAPI connection (autocommit), exactly as the sibling steps
    (20261129a/b, 20261130a) get one: the API container's own engine, never a
    URL re-parse of our own."""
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
    print("llm_conversations ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
