"""V112-ROLE-VIEWS (owner 11-30, [V:1.1.2]) — the per-user UI VIEW preference.

GET /v1/me/ui-view   -> {"view": "user"|"devops"|"sysadmin", "source": ...}
PUT /v1/me/ui-view   -> body {"view": <one of the three>}; returns the new state.

A VIEW is a DISPLAY PREFERENCE ONLY. It never changes a server-side access
check: every endpoint keeps its own permission gate, and the sidebar/Settings
filter that reads this value only ever HIDES items the caller is already
allowed to see. Any authenticated user may pick any of the three views, admin
or not, and may change it at any time.

Storage reuses the EXISTING per-user JSONB settings table (models.UserSetting,
composite PK user_id+key, key ``ui_view_v1``) — the same mechanism GY.V2b
uses for ``export_control`` — so there is NO new column and NO migration.
With no saved row the answer is the USER default for everybody (new AND
existing accounts): SysAdmin must be picked on purpose.

Mounted under /v1/me by routers/me/__init__.py (manifest api_allow row
``CORE/API/routers/me/*.py``, so this file ships in CE unchanged).
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy.orm import Session

import models
from dependencies import get_db, get_current_user

router = APIRouter()

# The ONE server-side copy of the vocabulary. Dashboard/js/ui-view.js keeps
# the same three ids; tests pin both sides against each other.
UI_VIEW_KEY = "ui_view_v1"
VIEWS = ("user", "devops", "sysadmin")
DEFAULT_VIEW = "user"


class UiViewOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    view: str = DEFAULT_VIEW
    # 'saved' = the user picked it explicitly; 'default' = no preference row
    # yet (the USER default every user gets on first login).
    source: str = "default"


class UiViewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    view: str

    @field_validator("view")
    def _one_of_three(cls, v: str) -> str:  # noqa: N805 (pydantic v2 style)
        norm = str(v or "").strip().lower()
        if norm not in VIEWS:
            raise ValueError("view must be one of user, devops, sysadmin")
        return norm


def _read_view(db: Session, user_id: int) -> tuple:
    """Return (view, source) for a user. Never raises: a settings-read failure
    falls back to the USER default (a display preference, never an
    access boundary)."""
    try:
        row = db.query(models.UserSetting).filter(
            models.UserSetting.user_id == user_id,
            models.UserSetting.key == UI_VIEW_KEY,
        ).first()
    except Exception:  # pragma: no cover - defensive
        db.rollback()
        return (DEFAULT_VIEW, "default")
    if row is None or row.value is None:
        return (DEFAULT_VIEW, "default")
    raw = row.value if isinstance(row.value, str) else str(
        (row.value or {}).get("view", ""))
    norm = str(raw or "").strip().lower()
    if norm in VIEWS:
        return (norm, "saved")
    return (DEFAULT_VIEW, "default")


@router.get("/ui-view", response_model=UiViewOut)
def get_ui_view(db: Session = Depends(get_db),
                current_user: models.User = Depends(get_current_user)):
    """The caller's own view preference. Absent row = the USER default."""
    view, source = _read_view(db, current_user.id)
    return {"view": view, "source": source}


@router.put("/ui-view", response_model=UiViewOut)
def put_ui_view(payload: UiViewIn,
                db: Session = Depends(get_db),
                current_user: models.User = Depends(get_current_user)):
    """Save the caller's own view. Any user may pick any view (display only).

    Upserts the user's UserSetting row (key ui_view_v1). No audit row: this
    is a cosmetic preference, not an access change, and the
    permission model is untouched either way.
    """
    row = db.query(models.UserSetting).filter(
        models.UserSetting.user_id == current_user.id,
        models.UserSetting.key == UI_VIEW_KEY,
    ).first()
    if row is None:
        db.add(models.UserSetting(user_id=current_user.id,
                                  key=UI_VIEW_KEY,
                                  value={"view": payload.view}))
    else:
        row.value = {"view": payload.view}
    db.commit()
    return {"view": payload.view, "source": "saved"}
