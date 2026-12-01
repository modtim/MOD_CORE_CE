#!/usr/bin/env python3
"""BUILD-REPORTBACK-PERSON-1129 — the report-back attribution columns.

BUILD-REPORTBACK-PERSON-1129 (design option c, owner-approved 11-29): a stack
starts a REPORT-BACK run hours after the person's 120 s OBO window lapsed.
MOD re-derives the person / stack / tenant from rows only the OBO run route
can write and stamps the new run with what it proved, so the record names the
person on whose behalf the service acted — while ``triggered_by_user_id`` on
that run stays the ACTING service user (owner OQ-5 = A: authority = who acted).

Two NEW NULLABLE columns on the EXISTING ``workflow_runs`` table — no new
table, so the BIGSERIAL-PK rule does not apply and no FK clause is needed
(both are plain ints, deliberately FK-free exactly like ``initiated_by_stack_id``
above: the person may be soft-deleted and the origin run may be long gone, and
the record must survive both).

Additive only, idempotent (ALTER ... ADD COLUMN IF NOT EXISTS), safe to re-run.
No backfill: existing runs keep NULL (they were never report-back runs).

Table:
    workflow_runs:
        report_back_origin_run_id   INTEGER, NULL   (the W1 this run reports)
        report_back_person_user_id  INTEGER, NULL   (the person W1 was started
                                                    for, re-derived at start)
    stack_obo_token_uses:
        report_back_uses            INTEGER NOT NULL DEFAULT 0
            (the BOUNDED second hop, owner OQ-4 = A: ONE report-back per
            (origin_run_id, workflow_id), enforced by one atomic UPDATE ...
            WHERE report_back_uses < 1 in routers/stack_obo.py — the same
            shape as the git broker's bounded contract replays. The burn row
            that already proves the OBO run-start happened is also the
            counter for what may be started against that handle, so no new
            table and no new column on workflow_runs is needed for it.)

DRY-RUN by default; ``--commit`` applies. NEVER applied to the live DB by a
lane — the lead applies it.

Run inside the API container (the LEAD only):
    docker exec my_fastapi_app python3 \\
        migrations/20261129c_report_back_person_columns.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

_TABLE = "workflow_runs"

_STATEMENTS = [
    (
        f"{_TABLE} report_back_origin_run_id — the origin run (W1) handle",
        f"""
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS report_back_origin_run_id
    INTEGER;
""",
    ),
    (
        f"{_TABLE} report_back_person_user_id — the re-derived person",
        f"""
ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS report_back_person_user_id
    INTEGER;
""",
    ),
    (
        "stack_obo_token_uses report_back_uses — the bounded second hop",
        """
ALTER TABLE stack_obo_token_uses ADD COLUMN IF NOT EXISTS report_back_uses
    INTEGER NOT NULL DEFAULT 0;
""",
    ),
    (
        "stack_obo_token_uses backfill report_back_uses (legacy rows)",
        """
UPDATE stack_obo_token_uses
    SET report_back_uses = 0
    WHERE report_back_uses IS NULL;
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
                   help="Apply the ALTER steps. Without this flag, "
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
    print("Report-back attribution columns ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
