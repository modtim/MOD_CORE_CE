#!/usr/bin/env python3
"""12-10.AUDIT-FLUSH-VARCHAR-100 [V:1.1.5] - widen audit_events.event_name to VARCHAR(255).

The audit middleware stores "<METHOD>:<url path>" in audit_events.event_name. The column was
VARCHAR(100), so any request whose path pushed the name past 100 characters failed the insert,
and (before the per-row fallback) took the whole 50-row batch with it.

On PostgreSQL, widening a VARCHAR is a metadata-only change (no table rewrite); the index on the
column is kept. Nothing else is touched.

    ALTER TABLE audit_events ALTER COLUMN event_name TYPE VARCHAR(255);

Idempotent / safe to re-run: the step only alters when the current length is below 255
(information_schema check); a table or column that is missing is reported and skipped.
Downgrade is intentionally not provided (narrowing would fail on any row longer than 100).

LEAD APPLIES - not applied by the task agent. mod_migrate.py discovers this step by file STEM +
sha256 and never re-runs a recorded step.

Dry run (default, no --commit): prints the statement and exits 0. Apply (LEAD only):
    docker exec my_fastapi_app python3 \\
        migrations/20261210a_audit_event_name_255.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

TARGET_LEN = 255

LENGTH_SQL = (
    "SELECT character_maximum_length FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'audit_events' "
    "AND column_name = 'event_name'"
)
ALTER_SQL = f"ALTER TABLE audit_events ALTER COLUMN event_name TYPE VARCHAR({TARGET_LEN})"

_STATEMENTS = [("widen audit_events.event_name", ALTER_SQL)]


def needs_widening(current_len) -> bool:
    """True when the column exists and is a VARCHAR shorter than the target.

    `None` means the column is missing or already unbounded (TEXT): nothing to do.
    """
    if current_len is None:
        return False
    return int(current_len) < TARGET_LEN


def _get_conn():
    """Raw DBAPI connection (autocommit), same as the sibling steps."""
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


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    p.add_argument("--commit", action="store_true",
                   help="Apply the change. Without this flag: dry-run (prints the SQL only).")
    args = p.parse_args(argv)

    if not args.commit:
        for label, sql in _STATEMENTS:
            print(f"-- {label}")
            print(sql + ";")
        print("(dry-run; pass --commit to apply)")
        return 0

    conn = _get_conn()
    cur = conn.cursor()
    cur.execute(LENGTH_SQL)
    row = cur.fetchone()
    current = row[0] if row else None
    if not needs_widening(current):
        print(f"SKIP   audit_events.event_name (current length {current!r}; nothing to widen)")
        cur.close()
        return 0

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import _owner_role  # CE-MIGROLE-1: resolve owner at runtime
    set_role_ok = _owner_role.maybe_set_role(cur)
    for label, sql in _STATEMENTS:
        cur.execute(sql)
        print(f"WRITE  {label} ({current} -> {TARGET_LEN})")
    if set_role_ok:
        cur.execute("RESET ROLE")
    cur.close()
    print("audit_events.event_name is VARCHAR(255).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
