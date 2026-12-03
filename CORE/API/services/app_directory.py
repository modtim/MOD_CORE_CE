"""BUILD-DIRECTORY-API-113 [V:1.1.3] - tenant-pinned user directory for Apps.

Backs GET /v1/apps/directory/users/lookup and
GET /v1/apps/directory/users/{sub}/groups (routers/app_key_run_outputs.py).

Rules (the whole safety story, kept in one place):
  * Every read is pinned to the CALLER App's own tenant. A user of any other
    tenant, a soft-deleted or inactive user, and a user with no Keycloak id are
    all indistinguishable from an unknown one (the route answers 404 for each).
  * Output is minimal: the Keycloak `sub` (the id), a display name, and the
    email ONLY when the caller supplied that very email (an echo, so nothing
    new is disclosed). Groups are bare Keycloak group names. No attributes, no
    roles, no credentials, no MOD-internal ids.
  * The Keycloak read is a seam (`kc_user_group_names`) that tests mock.
"""
from __future__ import annotations

import logging
import re
from typing import List, Optional

import httpx
from sqlalchemy import func
from sqlalchemy.orm import Session

import models

logger = logging.getLogger(__name__)

_SUB_RE = re.compile(r"[A-Za-z0-9_\-]{1,64}")  # used with fullmatch (no "\n" tail)
_EMAIL_MAX = 255
NEUTRAL_DISPLAY_NAME = "User"
_MAX_GROUPS = 200


class DirectoryUnavailable(Exception):
    """Keycloak could not answer; the route maps this to 503."""


def valid_sub(sub: Optional[str]) -> bool:
    return bool(sub) and bool(_SUB_RE.fullmatch(sub))


def display_name_of(user: models.User) -> str:
    name = " ".join(p for p in ((user.first_name or "").strip(),
                                (user.last_name or "").strip()) if p)
    # F-4: never fall back to the username - it is often the email (external
    # invitations, platform admins), which a sub lookup must not disclose.
    return name or NEUTRAL_DISPLAY_NAME


def _live_tenant_user(q, tenant_id: int):
    return (q.filter(models.User.tenant_id == tenant_id,
                     models.User.deleted_at.is_(None),
                     models.User.status == models.UserStatus.ACTIVE,
                     models.User.keycloak_user_id.isnot(None)))


def find_user_by_sub(db: Session, tenant_id: int, sub: str):
    if not valid_sub(sub):
        return None
    # r5-lock-ok: read-only tenant-pinned directory lookup
    return _live_tenant_user(
        db.query(models.User).filter(models.User.keycloak_user_id == sub),
        tenant_id).first()


def find_user_by_email(db: Session, tenant_id: int, email: str):
    email = (email or "").strip()
    # F-7: a NUL byte makes Postgres raise; it can never match a real email.
    if not email or len(email) > _EMAIL_MAX or "\x00" in email:
        return None
    # r5-lock-ok: read-only tenant-pinned directory lookup
    return _live_tenant_user(
        db.query(models.User).filter(
            func.lower(models.User.email) == email.lower()),
        tenant_id).first()


def kc_user_group_names(kc_sub: str) -> List[str]:
    """Keycloak admin seam: bare group names for one user. Raises
    DirectoryUnavailable on any Keycloak trouble (never returns a guess)."""
    from keycloak_auth import keycloak_admin_client
    try:
        token = keycloak_admin_client._get_token()
        resp = httpx.get(
            f"{keycloak_admin_client.admin_api_url}/users/{kc_sub}/groups",
            headers={"Authorization": f"Bearer {token}"}, timeout=10)
        if resp.status_code != 200:
            raise DirectoryUnavailable(f"kc status {resp.status_code}")
        rows = resp.json()
    except DirectoryUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("app directory: keycloak group read failed: %s",
                       type(exc).__name__)
        raise DirectoryUnavailable("kc unreachable") from exc
    names = sorted({str(g.get("name")) for g in rows
                    if isinstance(g, dict) and g.get("name")})
    return names[:_MAX_GROUPS]
