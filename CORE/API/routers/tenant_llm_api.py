"""GX.S5 (launch-completion-megaplan Group X) — tenant LLM endpoint.

Routes (mounted under /v1 in main.py):
    POST /v1/llm/chat/completions    OpenAI-compatible chat completions
                                     (`stream: true` -> SSE passthrough;
                                     `messages[].content` may be a list of
                                     parts incl. `image_url` for vision).
    GET  /v1/llm/models              list the models this tenant can use.

Auth: `node_or_service_principal` — a run_task node token (X-API-Key, 30.4.7
"Stack model call" node) OR the existing Bearer token / scoped app key.
Tenant comes ONLY from the verified token or the authenticated user, never
from the request body. Business logic + the CE/Paid edition seam live in
services/tenant_llm_api.py.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Literal, Optional, Tuple, Union

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, RootModel
from sqlalchemy.orm import Session

import models
from dependencies import get_db
from utils.request_principal import run_owner_api_key_id
from utils.run_task_auth import node_or_service_principal, pin_run_task_tenant

# Terminal WorkflowRun statuses — mirrors routers/mcp_tools_router.py:216-220
# (the existing terminal-status set for WorkflowRun.status).
_LLM_RUN_TASK_TERMINAL_STATUSES = frozenset({
    models.TaskStatus.SUCCESS,
    models.TaskStatus.COMPLETED,
    models.TaskStatus.FAILED,
    models.TaskStatus.FAILURE,
})


def _recording_attrs(request: Request, principal) -> Tuple[Optional[int], Optional[str]]:
    """BUILD-LLM-CHAT-RECORDING-113 — (api_key_id, request_id) for the log row.

    The key id is read ONLY from what auth already recorded
    (`request.state.auth_api_key_id`, set by `require_bearer_or_api_key._mark`)
    via `utils.request_principal.run_owner_api_key_id` — never re-parsed from a
    header, so a client cannot claim another key. A run_task node token has no
    api_keys row, so it records NULL (its run id is already on the run). The
    request id is the caller's `x-request-id`, which is exactly what the
    audit_middleware row stores, so the two records cross-link.
    """
    key_id = run_owner_api_key_id(request)
    try:
        rid = (request.headers.get("x-request-id") or "").strip() or None
    except Exception:  # noqa: BLE001 — attribution must never break the call
        rid = None
    return key_id, rid


def _role_route(db: Session, tenant_id: int, request: Request,
                body: Dict[str, Any]) -> Dict[str, Any]:
    """CAP-9 (PAID hook): `model` naming one of the tenant's capacity roles
    (or an `X-MOD-Role` header) is rewritten to a replica's served model name.
    Import-guarded: the module is absent in CE and with no roles configured
    the body comes back untouched."""
    try:
        from services import capacity_routing
    except ImportError:
        return body
    return capacity_routing.route_body(
        db, tenant_id, body, request.headers.get("x-mod-role"))


def _include_state(db: Session, tenant_id: int, data: list) -> list:
    """`?include=state` (capacity-pools, paid layer): model state per entry;
    unchanged on CE / without the layer."""
    from utils.paid_import import optional_paid
    cap = optional_paid("services.capacity_llm_layer")
    return cap.add_state(db, tenant_id, data) if cap is not None else data


def _caller_app_id(principal) -> Optional[int]:
    """F-6: the app id bound to the caller's API key (app keys only)."""
    if isinstance(principal, dict):
        return principal.get("app_id")
    try:
        from utils.request_principal import get_app_id
        return get_app_id()
    except Exception:  # noqa: BLE001 — attribution must never break the call
        return None


def _extra_reply_headers(db: Session, tenant_id: int, model: Any) -> Dict[str, str]:
    """Optional reply headers from the capacity-pools layer (paid); {} on CE."""
    from utils.paid_import import optional_paid
    cap = optional_paid("services.capacity_llm_layer")
    return cap.reply_headers(db, tenant_id, model) if cap is not None else {}


def _alias_body(db: Session, tenant_id: int, body: dict) -> dict:
    """CAP-13 (paid, optional): resolve a tenant model alias ONCE, up front, so
    the X-MOD-Model-Version header (CAP-5) and the call itself use the same
    served target (one canary draw per request). Unchanged on CE / no alias."""
    from utils.paid_import import optional_paid
    mod = optional_paid("services.model_aliases")
    if mod is None or not body.get("model"):
        return body
    return mod.rewrite_body(db, tenant_id, body)[1]


def _apply_hints(db: Session, tenant_id: int, request: Request, body: dict,
                 endpoint: str, request_id, api_key_id) -> dict:
    """Optional X-MOD-Role / X-MOD-Priority hints (capacity-pools, paid layer);
    `body` unchanged on CE."""
    from utils.paid_import import optional_paid
    cap = optional_paid("services.capacity_llm_layer")
    if cap is None:
        return body
    return cap.apply_request_hints(db, tenant_id, request, body,
                                   endpoint=endpoint, request_id=request_id,
                                   api_key_id=api_key_id)


def _extras():
    """The paid per-call extras module (request id header, token headers, usage rows);
    None on CE and when absent: every use below is then a no-op."""
    from utils.paid_import import optional_paid
    return optional_paid("services.llm_call_extras")


def _extras_begin(request: Request, endpoint: str, body: dict, request_id) -> dict:
    """Start the per-request extras context (paid); {} reply headers on CE."""
    ex = _extras()
    if ex is None:
        return {}
    ex.begin(request, endpoint, body, request_id)
    return ex.request_id_header()


def _llm_caller(principal: Union[Dict[str, Any], models.User], db: Session) -> Tuple[int, Optional[int]]:
    """Resolve (tenant_id, user_id) for an LLM call from the verified principal.

    User principal -> (user.tenant_id, user.id), unchanged.
    run_task claims -> tenant ONLY from the verified token; the token's run (when
    present) must exist, belong to that tenant and be non-terminal, else 403.
    The token value is never echoed in any error detail.
    """
    if not isinstance(principal, dict):
        return principal.tenant_id, principal.id

    claims = principal
    tenant_id = int(claims["tenant_id"])
    run_id = claims.get("run_id")
    if run_id is not None:
        run = db.get(models.WorkflowRun, int(run_id))
        if run is None or run.status in _LLM_RUN_TASK_TERMINAL_STATUSES:
            raise HTTPException(
                status_code=403,
                detail="run_task token is not valid for this run.",
            )
        # Cross-tenant guard: the run's tenant (not the body) is the resource.
        pin_run_task_tenant(claims, tenant_id=run.tenant_id, run_id=run.id)
        return run.tenant_id, None
    pin_run_task_tenant(claims, tenant_id=tenant_id)
    return tenant_id, None

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/llm", tags=["Tenant LLM API"])


# ---------------------------------------------------------------------------
# OpenAI-compatible request shapes
# ---------------------------------------------------------------------------

class ImageUrlPart(BaseModel):
    url: str = Field(..., description="data: URI or https:// URL")
    detail: Optional[str] = None


class ContentPart(BaseModel):
    """One part of a multi-part `content` (text / image_url / ...)."""
    type: str
    text: Optional[str] = None
    image_url: Optional[ImageUrlPart] = None
    # unknown part types pass through untouched (forward-compatible).
    extra: Optional[Dict[str, Any]] = None


class ChatMessageIn(BaseModel):
    role: str
    content: Union[str, List[ContentPart], None] = None
    name: Optional[str] = None

    class Config:
        # Allow unknown extra fields (tool calls etc.) to pass through.
        extra = "allow"


class ChatCompletionRequest(BaseModel):
    model: str
    messages: List[ChatMessageIn]
    stream: bool = False
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    top_p: Optional[float] = None
    frequency_penalty: Optional[float] = None
    presence_penalty: Optional[float] = None
    stop: Optional[Union[str, List[str]]] = None
    n: Optional[int] = None
    seed: Optional[int] = None
    user: Optional[str] = None
    response_format: Optional[Dict[str, Any]] = None
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Optional[Any] = None
    stream_options: Optional[Dict[str, Any]] = None

    class Config:
        # Pass through any OpenAI fields we don't model (logit_bias,
        # logprobs, ...) straight to the backend.
        extra = "allow"


class ChatMessageOut(BaseModel):
    role: str
    content: Optional[str] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    reasoning: Optional[str] = None


class ChoiceOut(BaseModel):
    index: int
    message: ChatMessageOut
    finish_reason: Optional[str] = None

    class Config:
        extra = "allow"


class UsageOut(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChatCompletionOut(BaseModel):
    # Defaults on the identity fields so a slightly non-conforming backend
    # (e.g. a llama.cpp that omits `created`) still validates rather than 500.
    id: str = ""
    object: str = "chat.completion"
    created: int = 0
    model: str = ""
    choices: List[ChoiceOut] = Field(default_factory=list)
    usage: Optional[UsageOut] = None

    class Config:
        extra = "allow"


class EmbeddingRequest(BaseModel):
    """OpenAI-compatible embeddings request (BUILD-STACKCALL-MODEL-AUTH-AND-
    EMBEDDINGS-113). Unknown fields (`dimensions`, `user`, ...) pass through."""
    model: str
    input: Union[str, List[str], List[int], List[List[int]]]
    encoding_format: Optional[Literal["float", "base64"]] = None

    class Config:
        extra = "allow"


class EmbeddingItemOut(BaseModel):
    object: str = "embedding"
    index: int = 0
    embedding: Union[List[float], str] = Field(default_factory=list)

    class Config:
        extra = "allow"


class EmbeddingUsageOut(BaseModel):
    prompt_tokens: int = 0
    total_tokens: int = 0

    class Config:
        extra = "allow"


class EmbeddingOut(BaseModel):
    object: str = "list"
    data: List[EmbeddingItemOut] = Field(default_factory=list)
    model: str = ""
    usage: Optional[EmbeddingUsageOut] = None

    class Config:
        extra = "allow"


class RerankRequest(BaseModel):
    """TEI-style rerank request (LLM-RERANK-ROUTE). Unknown fields pass
    through to the backend."""
    model: str
    query: str
    documents: List[str]
    top_n: Optional[int] = None
    return_documents: Optional[bool] = None

    class Config:
        extra = "allow"


class RerankItemOut(BaseModel):
    index: int = 0
    relevance_score: float = 0.0
    document: Optional[Any] = None

    class Config:
        extra = "allow"


class RerankOut(RootModel[List[RerankItemOut]]):
    """The backend answers with a BARE JSON list; this keeps that list shape
    documented in the OpenAPI schema without wrapping it in an object."""


class ModelOut(BaseModel):
    id: str
    object: str = "model"
    owned_by: str = "mod"
    stack_id: Optional[int] = None
    stack_name: Optional[str] = None
    stack_status: Optional[str] = None
    status: Literal["running", "sleeping", "waking", "stopped"] = "stopped"
    keep_running: bool = False

    class Config:
        # Optional extra descriptive fields (added by an optional layer) pass
        # through; with none present the entry is exactly the fields above.
        extra = "allow"


class ModelListOut(BaseModel):
    object: str = "list"
    data: List[ModelOut]


@router.get("/models", response_model=ModelListOut)
def list_models(
    include: Optional[str] = Query(None, description="comma list; `state` adds model state (paid layer)"),
    db: Session = Depends(get_db),
    principal = Depends(node_or_service_principal),
):
    """The models this tenant can call (union of the tenant's stacks'
    served model names). Cross-tenant stacks are never visible.

    Accepts a run_task node token (X-API-Key) in addition to Bearer/app-key
    auth; the tenant is taken from the verified token, never the request."""
    from services import tenant_llm_api
    tenant_id, _user_id = _llm_caller(principal, db)
    data = tenant_llm_api.list_models(db, tenant_id)
    if include and "state" in [x.strip() for x in include.split(",")]:
        data = _include_state(db, tenant_id, data)
    return {"object": "list", "data": data}


@router.post("/chat/completions", response_model=ChatCompletionOut)
def chat_completions(
    payload: ChatCompletionRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    principal = Depends(node_or_service_principal),
):
    """OpenAI-compatible chat completion against one of the tenant's own
    model stacks.

    CE: single-model endpoint, size + rate limits. Paid (`usage_metering`
    capability): per-call usage metering + the monthly token quota.
    `stream: true` returns the backend's `text/event-stream` unchanged.
    """
    from services import tenant_llm_api

    # Forward the full body (incl. extra fields) as-is to the backend —
    # OpenAI compatibility means we don't drop anything the client sent.
    body = payload.model_dump(exclude_none=True)
    tenant_id, user_id = _llm_caller(principal, db)
    body = _role_route(db, tenant_id, request, body)
    tenant = tenant_llm_api.get_tenant(db, tenant_id)
    # BUILD-LLM-CHAT-RECORDING-113: the recording attribution, resolved once
    # per call from what auth already recorded (never from the body/headers).
    _api_key_id, _request_id = _recording_attrs(request, principal)
    body = _apply_hints(db, tenant_id, request, body, "chat",
                        _request_id, _api_key_id)
    body = _alias_body(db, tenant_id, body)
    _rid_hdr = _extras_begin(request, "chat", body, _request_id)

    if payload.stream:
        gen = tenant_llm_api.chat_completion_stream(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            app_id=_caller_app_id(principal),  # F-6: attribute to the caller's app
            tenant=tenant,
            body=body,
            api_key_id=_api_key_id,
            request_id=_request_id,
        )
        # Returning a Response makes FastAPI skip response_model validation —
        # the SSE stream passes through raw (declared response_model below
        # documents the NON-streaming shape for the docs).
        return StreamingResponse(
            gen,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache",
                     "X-Accel-Buffering": "no",
                     **_extra_reply_headers(db, tenant_id, body.get("model"))},
        )
    response.headers.update(_extra_reply_headers(db, tenant_id, body.get("model")))
    return tenant_llm_api.chat_completion(
        db,
        tenant_id=tenant_id,
        user_id=user_id,
        app_id=_caller_app_id(principal),  # F-6: preserve app attribution
        tenant=tenant,
        body=body,
        api_key_id=_api_key_id,
        request_id=_request_id,
    )


@router.post("/embeddings", response_model=EmbeddingOut)
def create_embeddings(
    payload: EmbeddingRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    principal = Depends(node_or_service_principal),
):
    """OpenAI-compatible embeddings against one of the tenant's own model
    stacks (llama.cpp / vLLM / TEI). Same auth, tenant pin, rate/size limits,
    model_auth key and audit/usage hooks as chat/completions; no streaming."""
    from services import tenant_llm_api
    body = payload.model_dump(exclude_none=True)
    tenant_id, user_id = _llm_caller(principal, db)
    body = _role_route(db, tenant_id, request, body)
    tenant = tenant_llm_api.get_tenant(db, tenant_id)
    _kid, _rid = _recording_attrs(request, principal)
    body = _apply_hints(db, tenant_id, request, body, "embeddings", _rid, _kid)
    body = _alias_body(db, tenant_id, body)
    response.headers.update(_extra_reply_headers(db, tenant_id, body.get("model")))
    response.headers.update(_extras_begin(request, "embeddings", body, _rid))
    result = tenant_llm_api.embeddings(
        db,
        tenant_id=tenant_id,
        user_id=user_id,
        app_id=_caller_app_id(principal),  # F-6: preserve app attribution
        tenant=tenant,
        body=body,
    )
    _ex = _extras()
    if _ex is not None and isinstance(result, dict):
        response.headers.update(_ex.reply_headers(result.get("usage")))
    return result




@router.post("/rerank", response_model=RerankOut,
             response_model_exclude_none=True)
def create_rerank(
    payload: RerankRequest,
    response: Response,
    request: Request,
    db: Session = Depends(get_db),
    principal = Depends(node_or_service_principal),
):
    """TEI-style rerank against one of the tenant's own model stacks. Same
    auth, tenant pin, rate/size limits, model_auth key and audit hooks as
    embeddings; the response is the backend's bare list of
    `{index, relevance_score[, document]}`."""
    from services import tenant_llm_api
    body = payload.model_dump(exclude_none=True)
    tenant_id, user_id = _llm_caller(principal, db)
    body = _role_route(db, tenant_id, request, body)
    tenant = tenant_llm_api.get_tenant(db, tenant_id)
    body = _alias_body(db, tenant_id, body)
    response.headers.update(_extra_reply_headers(db, tenant_id, body.get("model")))
    return tenant_llm_api.rerank(
        db,
        tenant_id=tenant_id,
        user_id=user_id,
        app_id=_caller_app_id(principal),  # F-6: preserve app attribution
        tenant=tenant,
        body=body,
    )


# CAP-12 [PAID]: certification + eval routes. The module is paid-only and
# absent from the CE cut; importing it guarded means CE is byte-for-byte the
# same behaviour (no such routes).
try:
    from routers import llm_certifications as _llm_certifications
    router.include_router(_llm_certifications.router)
except ImportError:
    pass
