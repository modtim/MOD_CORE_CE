"""12-03.APPS-MULTI-SERVICE-ROUTES PART 1/3 [V:1.1.4] — the routes column.

Owner owner 12-03: "keep 1 service for now and put in 3 for 1.1.4". Today an
App has exactly ONE ``stack_service`` + ONE ``stack_port``, so one App can
serve exactly one stack service. This step adds the data model for serving
several services of the same stack by PATH PREFIX:

    apps.routes  JSONB NULL   # [{"path_prefix": "/",   "service": "web", "port": 3000},
                                 {"path_prefix": "/api", "service": "api", "port": 8000}]

Semantics (services/app_routes.py is the single reader):
  * NULL or [] ⇒ legacy behaviour: the single '/' route comes from
    ``stack_service`` / ``stack_port``. NO existing row needs rewriting to
    keep working — that is why the column is nullable and why the backfill
    below is a convenience, not a requirement.
  * a non-empty list ⇒ the app's route table; exactly one entry must use
    path_prefix '/' (the app's root). Prefixes are matched longest-first,
    never by array order.
  * external-url apps ignore ``routes`` (they have no stack services).

Additive ONLY: no column is removed, renamed or retyped; the existing
one-service flow stays the default.

Idempotent / safe to re-run:
  * ALTER TABLE ... ADD COLUMN IF NOT EXISTS
  * the backfill UPDATE is guarded by ``routes IS NULL`` (plus the target_kind
    and NOT NULL checks), so a second run matches zero rows and a row someone
    already configured is never overwritten. No ``.astext`` anywhere.

LEAD APPLIES — not applied by the task agent (models.py is bind-mounted live;
applying belongs to the deploy step). mod_migrate.py discovers this step by
file STEM + sha256 and never re-runs a recorded step, so the new name is
required.

Dry run (default, no --commit): prints the SQL it would run and exits 0
without touching the database. Run inside the API container (the LEAD only):
    docker exec my_fastapi_app python3 \\
        migrations/20261204a_app_routes.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

_TABLES = ("apps",)

ADD_ROUTES_COLUMN_SQL = """
ALTER TABLE apps
    ADD COLUMN IF NOT EXISTS routes JSONB;
"""

# Backfill: give every existing stack-service app the single '/' route its
# legacy columns already describe. Guarded so it is a no-op on re-run and
# never touches a row that already carries a routes list, an external-url
# row, or a row whose service/port are not both set.
BACKFILL_SINGLE_ROUTE_SQL = """
UPDATE apps
   SET routes = jsonb_build_array(
           jsonb_build_object(
               'path_prefix', '/',
               'service', stack_service,
               'port', stack_port
           )
       )
 WHERE routes IS NULL
   AND target_kind = 'stack-service'
   AND stack_service IS NOT NULL
   AND stack_port IS NOT NULL;
"""

_STATEMENTS = [
    ("apps += routes", ADD_ROUTES_COLUMN_SQL),
    ("apps backfill single '/' route", BACKFILL_SINGLE_ROUTE_SQL),
]


def _get_conn():
    """Raw DBAPI connection (autocommit), exactly as the sibling steps
    (20261002_app_forward_auth, 20261203a_llm_conversation_protection) get
    one: the API container's own engine, never a URL re-parse of our own."""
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
        for label, sql in _STATEMENTS:
            print(f"-- {label}")
            print(sql)
        print("(dry-run; pass --commit to apply)")
        return 0

    conn = _get_conn()
    cur = conn.cursor()
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import _owner_role  # CE-MIGROLE-1: CE has no modTech role — resolve owner at runtime
    owner = _owner_role.owner_role(cur)
    set_role_ok = _owner_role.maybe_set_role(cur)
    for label, sql in _STATEMENTS:
        cur.execute(sql)
        print(f"WRITE  {label}")
    if set_role_ok:
        for t in _TABLES:
            try:
                cur.execute(f"ALTER TABLE {t} OWNER TO {owner}")
            except Exception as e:  # noqa: BLE001
                print(f"(ALTER TABLE {t} OWNER TO {owner} failed: {e})")
        cur.execute("RESET ROLE")
    cur.close()
    print("app routes column ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
