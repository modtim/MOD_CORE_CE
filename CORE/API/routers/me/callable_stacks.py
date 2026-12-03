"""BUILD-CALLABLE-STACKS-ENDPOINT-113 [V:1.1.3] - GET /v1/me/callable-stacks.

The stacks in the caller's own account that the caller may call through MOD
(``/v1/stacks/{id}/services/{svc}/call/...``). Same auth dependency as the
stack-call route (user token, user API key, app key, stack identity), NOT the
``stack:author`` gate that guards ``/v1/stacks``. See
services/callable_stacks.py for what is listed and what is never returned.

Mounted under /v1/me by routers/me/__init__.py (manifest api_allow row
``CORE/API/routers/me/*.py``, so this file ships in CE unchanged).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

import models
from dependencies import get_db, require_bearer_or_api_key
from services import callable_stacks as _svc

router = APIRouter()


@router.get("/callable-stacks", summary="List the stacks I may call through MOD")
def my_callable_stacks(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_bearer_or_api_key),
):
    """Stacks in your own account that expose an HTTP service you can call
    through MOD. In ``observe`` mode every such stack is listed with
    ``granted`` true/false (what ``enforce`` would do); in ``enforce`` mode
    only granted stacks appear. Each entry carries only id, name, status,
    the callable service names and ``granted``."""
    return _svc.list_callable(db, current_user, request)
