"""BUILD-LOG-PROTECTION-113 slice B — add 4 AuditAction labels to the `auditaction` enum.

Four members back the protected conversation log: CONVERSATION_BODIES_READ,
CONVERSATION_BODIES_READ_DENIED, CONVERSATION_READER_GRANTED and
CONVERSATION_READER_REVOKED. A database without them rejects the audit insert
(`invalid input value for enum auditaction`).

This migration carries each label as a LITERAL statement so the enum-sync
guard (CORE/API/tests/test_audit_action_enum_sync.py) can discover it. The
statements are written as `ALTER TYPE auditaction ADD VALUE IF NOT EXISTS
<label>`, so re-running is a no-op.

Labels are enum NAMES (uppercase), the form SQLAlchemy stores.
Rollback: none needed; enum labels cannot be removed once added and they are
harmless when unused.

DRY-RUN by default: prints the statements and executes nothing. Run inside
the API container with --commit (the lead applies; this file never does):
    docker exec my_fastapi_app python3 \\
        migrations/20261203b_llm_conversation_audit_actions.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys


# Must stay LITERAL statements, one per label (see the enum-sync regex).
ALTER_TYPE_STATEMENTS = [
    "ALTER TYPE auditaction ADD VALUE IF NOT EXISTS 'CONVERSATION_BODIES_READ'",
    "ALTER TYPE auditaction ADD VALUE IF NOT EXISTS 'CONVERSATION_BODIES_READ_DENIED'",
    "ALTER TYPE auditaction ADD VALUE IF NOT EXISTS 'CONVERSATION_READER_GRANTED'",
    "ALTER TYPE auditaction ADD VALUE IF NOT EXISTS 'CONVERSATION_READER_REVOKED'",
]


def _get_conn():
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    import database as _db  # type: ignore
    _db.initialize()
    eng = _db.get_engine()
    if eng is None:
        raise RuntimeError("Database engine is None; check Vault creds.")
    raw = eng.raw_connection()
    dbapi = (
        getattr(raw, "driver_connection", None)
        or getattr(raw, "connection", None)
        or raw
    )
    dbapi.autocommit = True
    return dbapi


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--commit", action="store_true")
    args = p.parse_args()
    if not args.commit:
        for stmt in ALTER_TYPE_STATEMENTS:
            print(f"{stmt};")
        print(f"(dry-run; {len(ALTER_TYPE_STATEMENTS)} statements, nothing executed;"
              " pass --commit to apply)")
        return 0
    conn = _get_conn()
    cur = conn.cursor()
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import _owner_role  # CE-MIGROLE-1: ALTER TYPE needs the owner role (CE has no modTech)
    set_role_ok = _owner_role.maybe_set_role(cur)
    added = 0
    for stmt in ALTER_TYPE_STATEMENTS:
        cur.execute(stmt)
        added += 1
    if set_role_ok:
        cur.execute("RESET ROLE")
    cur.close()
    print(f"auditaction enum: {added} value(s) ensured.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
