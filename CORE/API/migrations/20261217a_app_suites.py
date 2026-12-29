#!/usr/bin/env python3
"""12-17.APP-SUITES — the app_suites + app_suite_members tables.

openspec change app-suites-and-packages (owner-approved 12-17; design.md §2).
A SUITE is a named, tenant-owned GROUP: the card is an attribute of the group
(owner 12-17 Q4), and the api-grammar lifecycle operations act on the same
membership record when that lane builds. CE + paid (owner 12-17: both
editions) — NOT in the paid-only registry.

    app_suites(id BIGSERIAL PK, tenant_id INT NOT NULL,
               name VARCHAR(200) NOT NULL, slug VARCHAR(200) NOT NULL,
               anchor_app_id INT NULL, description TEXT NULL,
               created_by_user_id INT NULL,
               created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               updated_at TIMESTAMPTZ NULL, deleted_at TIMESTAMPTZ NULL)

    app_suite_members(id BIGSERIAL PK, suite_id INT NOT NULL,
                      member_kind VARCHAR(16) NOT NULL      -- 'app' | 'stack'
                      member_id INT NOT NULL,               -- tenant-local id
                      role VARCHAR(16) NOT NULL DEFAULT 'dependency',
                                              -- core | dependency | data | integration
                      declared_by_user_id INT NULL, notes TEXT NULL,
                      confirmed_at TIMESTAMPTZ NULL,        -- ONLY a human stamps
                      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                      deleted_at TIMESTAMPTZ NULL)

Soft-delete only (ISO 27001): removes stamp deleted_at; nothing is ever
hard-deleted. No secret columns anywhere — membership stores ids and
tenant-local references only; the card resolves everything at read time.

Additive ONLY: two new tables, nothing existing is touched. Until this is
applied the suite routes answer 500 on the missing table (fail closed); no
other behaviour changes.

Idempotent / safe to re-run: CREATE TABLE / INDEX IF NOT EXISTS throughout.

LEAD APPLIES - not applied by the task agent. mod_migrate.py discovers this
step by file STEM + sha256 and never re-runs a recorded step.

Dry run (default, no --commit): prints the SQL and exits 0 without touching
the database. Apply (LEAD only, inside the API container):
    docker exec my_fastapi_app python3 \\
        migrations/20261217a_app_suites.py --commit
"""
from __future__ import annotations

import argparse
import os
import sys

_TABLES = ("app_suites", "app_suite_members")

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS app_suites (
    id                  BIGSERIAL PRIMARY KEY,
    tenant_id           INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name                VARCHAR(200) NOT NULL,
    slug                VARCHAR(200) NOT NULL,
    anchor_app_id       INTEGER REFERENCES apps(id),
    description         TEXT,
    created_by_user_id  INTEGER REFERENCES users(id),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ,
    deleted_at          TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS app_suite_members (
    id                    BIGSERIAL PRIMARY KEY,
    suite_id              INTEGER NOT NULL REFERENCES app_suites(id) ON DELETE CASCADE,
    member_kind           VARCHAR(16) NOT NULL,
    member_id             INTEGER NOT NULL,
    role                  VARCHAR(16) NOT NULL DEFAULT 'dependency',
    declared_by_user_id   INTEGER REFERENCES users(id),
    notes                 TEXT,
    confirmed_at          TIMESTAMPTZ,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at            TIMESTAMPTZ,
    CONSTRAINT ck_app_suite_members_kind
        CHECK (member_kind IN ('app', 'stack')),
    CONSTRAINT ck_app_suite_members_role
        CHECK (role IN ('core', 'dependency', 'data', 'integration'))
);
"""

CREATE_INDEX_SQL = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_app_suites_tenant_slug_live
    ON app_suites (tenant_id, slug) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_app_suites_tenant_id
    ON app_suites (tenant_id);
CREATE INDEX IF NOT EXISTS ix_app_suites_anchor_app_id
    ON app_suites (anchor_app_id);
CREATE INDEX IF NOT EXISTS ix_app_suites_deleted_at
    ON app_suites (deleted_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_app_suite_members_live
    ON app_suite_members (suite_id, member_kind, member_id)
    WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_app_suite_members_suite_id
    ON app_suite_members (suite_id);
CREATE INDEX IF NOT EXISTS ix_app_suite_members_deleted_at
    ON app_suite_members (deleted_at);
"""

_STATEMENTS = [
    ("create app_suites + app_suite_members", CREATE_TABLE_SQL),
    ("index app_suites + app_suite_members", CREATE_INDEX_SQL),
]


def _get_conn():
    """Raw DBAPI connection (autocommit), exactly as the sibling
    20261216a delegation step gets one: the API container's own engine,
    never a URL re-parse of our own."""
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
    print("app_suites + app_suite_members tables ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
