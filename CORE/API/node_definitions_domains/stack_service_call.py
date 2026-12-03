"""BUILD-STACK-CALL-NODE-1129 — the "Stack Service Call" workflow node (Q1 of
DESIGN-STACK-CALL-NODE-AND-REPORTBACK-1129).

A built-in node that calls an HTTP service of a MOD-managed stack THROUGH MOD,
from inside a workflow run: the same thing
`GET|POST|PUT|PATCH|DELETE /v1/stacks/{id}/services/{svc}/call/{path}` does, but
with the RUN's identity, no container and no worker slot. It is NOT a webhook:
the Webhook POST node refuses private IPs on purpose and must not be reused or
loosened — this node never accepts a URL at all. Its only target is a tenant-pinned
stack row plus the port that row's compose_spec declares, so there is no private-IP
or SSRF carve-out beyond the stack-call route itself: the resolution, the tenant
pin (a stack of ANOTHER tenant is refused exactly like `get_owned_stack`: 404,
never 403) and the caps (64 MiB body / 5 s connect / 300 s read / 3600 s deadline)
all come from services/stack_call_shared.py, the module the route calls too.

In-process, not on a worker: services/workflow_orchestrator.py
`start_stack_service_call_node` mirrors `start_agent_node` — nothing is enqueued
to a worker, the call runs on a daemon thread with its own SessionLocal, and the
terminal write goes through `_agent_node_advance`, the same helper a worker
completion uses. The run's initiating user (`WorkflowRun.triggered_by_user_id`,
the authority the run acts under) is the principal: the call token is minted for
that user's tenant and the audit row names that user, tagged
`source="workflow_node"` + `run_id` + `node_id`. BUILD-DOROTHY6-PLATFORM-IDENTITY-113
changed ONE thing on that sentence: the node now DOES mint an OBO delegation token
and send `X-MOD-On-Behalf-Of` — but only for a stack that opted in
(`caller_identity_config.on_behalf_of`: `enabled` True AND a NON-EMPTY
`allowed_workflow_ids`) and only for the RUN's initiating user, the same DB row the
audit already names. A node has no inbound caller token to delegate, so the subject
comes from that row (`_obo_for_run_user`), never from a config field, a header or
`extra_variables`. A stack that did not opt in gets no token, no header and no
audit row — byte-identical to before. No token or secret is ever echoed into an
output or a log.
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

import models
from models import NodeDefinition
from services import stack_call_shared
from product_names import themed_logger
from fastapi import HTTPException

# FIX-NODE-SHARD1-1129: 'nodes' is NOT a PRODUCT_NAMES key (the OZ-G3 guard
#    AST-walks every themed_logger call site and requires a registered key). The
#    node calls a STACK service, so it uses the existing registered 'stacks' key,
#    the same key the stack_call route and its shared core already use; no new
#    product key is invented.
logger = themed_logger(__name__, 'stacks')

STACK_SERVICE_CALL_NODE_KIND = "stack_service_call"
PROCESS_TYPE = "CPU"
BATCH_MODE = "batch"
# The node buffers (a node output is not a stream), so the response cap is the
# node's own; over-cap and over-time are node FAILURES, never a silent
# truncation (design 1.4).
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# The node's request-body cap: the route's own 64 MiB, never larger.
MAX_REQUEST_BYTES = stack_call_shared.MAX_BODY_BYTES

NODE_DEFINITIONS: list = []
NODE_DEFINITIONS_BY_OP: dict = {}

# ---------------------------------------------------------------------------
# Spec
# ---------------------------------------------------------------------------

STACK_SERVICE_CALL_SPEC = {
    "name": "Stack Service Call",
    "description": (
        "Call an HTTP service of a MOD-managed stack through MOD, from inside "
        "the run. The target is a stack ID + service NAME, never a URL: the "
        "stack must belong to this tenant (another tenant's stack is refused "
        "with a not-found), the service must be one its compose_spec declares, "
        "the port comes only from that compose_spec, and a stack that is not "
        "running is refused. PATH is a path under the service (one leading "
        "slash is accepted and stripped, matching the route's own /call/{path} "
        "form; a second one, '..', an absolute URL, an '@' or a control char "
        "refuses the call - anything that could steer it off the resolved "
        "service is refused). BODY is sent as-is "
        "(64 MiB cap); QUERY_JSON adds query parameters. Outputs: `status` "
        "(upstream HTTP status), `body` (response text, 8 MiB cap), `json` "
        "(parsed body when it is JSON), `bytes`. The receipt is also stored as "
        "ONE first-class node output (`response.json`, masked + clamped the "
        "same way), so the run view and GET /v1/runs/{id}/result show it. A "
        "4xx/5xx from the service is "
        "returned as outputs, not as a crash; an unreachable or aborted "
        "upstream, an over-cap response or a call past the 300 s read / 3600 s "
        "deadline fails the node. The call is audited against the run's "
        "initiating user; no token or secret is ever echoed."
    ),
    "type": "Converter",
    # No container: the node runs in the API process (services/
    # workflow_orchestrator.py start_stack_service_call_node), the same posture
    # an `agent` node takes. The marker keeps the field non-null and says so.
    "executable_path": "in-process://stack-service-call",
    "process_type": PROCESS_TYPE,
    "node_kind": STACK_SERVICE_CALL_NODE_KIND,
    "batch_mode": BATCH_MODE,
    "input_schema": {
        "input_type": "json",
        "data": {
            "type": "json",
            "description": (
                "Optional file whose JSON is merged into the request body "
                "when BODY is empty."
            ),
        },
    },
    "output_schema": {
        "output_type": "json",
        "response": {
            "type": "json",
            "description": (
                "response.json - {ok, status, body, json, bytes, truncated}: "
                "the receipt stored as one first-class node output."
            ),
        },
    },
    "configuration_schema": {
        # The domain-primitive contract (tests/test_domain_primitives.py
        # test_contract_op_key): every domain module's spec carries exactly one
        # flat UPPER_CASE *_OP key. This node has one operation.
        "STACK_OP": {
            "type": "string",
            "default": "call",
            "description": (
                "Fixed for this node: selects the stack-service-call operation. "
                "Leave it as-is unless you have a reason to change it."
            ),
        },
        "extra_variables": {
            "STACK_ID": {
                "type": "string",
                "default": "",
                "description": "ID of the stack to call (this tenant's only).",
            },
            "SERVICE": {
                "type": "string",
                "default": "",
                "description": "Service name from the stack's compose_spec.",
            },
            "METHOD": {
                "type": "string",
                "default": "GET",
                "description": "HTTP method: GET, POST, PUT, PATCH or DELETE.",
            },
            "PATH": {
                "type": "string",
                "default": "",
                "description": (
                    "Path under the service, e.g. v1/health or /v1/health (one leading "
                    "slash is accepted and stripped, matching the route's own "
                    "/call/{path} form); a second one, '..', an absolute URL or an "
                    "'@' is refused."
                ),
            },
            "QUERY_JSON": {
                "type": "string",
                "default": "",
                "description": "Optional JSON object of query parameters.",
            },
            "BODY": {
                "type": "string",
                "default": "",
                "description": "Optional request body, sent as-is.",
            },
            "CONTENT_TYPE": {
                "type": "string",
                "default": "application/json",
                "description": "Content-Type for BODY.",
            },
        },
    },
    "accepted_formats": ["json", "txt", "csv", "xml"],
    "cost_in_credits": 1,
}

NODE_DEFINITIONS.append(STACK_SERVICE_CALL_SPEC)
NODE_DEFINITIONS_BY_OP["call"] = STACK_SERVICE_CALL_SPEC

RECONCILED_FIELDS = (
    "description",
    "executable_path",
    "input_schema",
    "output_schema",
    "configuration_schema",
    "accepted_formats",
    "cost_in_credits",
)


def register_stack_service_call(db: Session) -> int:
    """Register the stack-service-call node as a system node definition.

    Returns the number of NEW rows created. Idempotent by (name, tenant_id IS
    NULL): an existing system row has its schema/description/cost reconciled to
    this file, and is not counted as created.
    """
    if os.getenv("MOD_SEED_BUNDLED_NODES", "true").lower() not in (
        "true", "1", "yes"
    ):
        logger.info(
            "MOD_SEED_BUNDLED_NODES is false -- skipping stack_service_call "
            "domain-primitive seed"
        )
        return 0

    created = 0
    for spec in NODE_DEFINITIONS:
        existing = db.query(NodeDefinition).filter(
            NodeDefinition.name == spec["name"],
            NodeDefinition.tenant_id.is_(None),
        ).first()
        if existing:
            for field in RECONCILED_FIELDS:
                setattr(existing, field, spec[field])
            continue
        db.add(NodeDefinition(
            name=spec["name"],
            tenant_id=None,  # system node -- the whole system palette sees it
            description=spec["description"],
            type=spec["type"],
            executable_path=spec["executable_path"],
            process_type=spec["process_type"],
            node_kind=spec["node_kind"],
            batch_mode=spec["batch_mode"],
            input_schema=spec["input_schema"],
            output_schema=spec["output_schema"],
            configuration_schema=spec["configuration_schema"],
            accepted_formats=spec["accepted_formats"],
            cost_in_credits=spec["cost_in_credits"],
        ))
        created += 1
    return created


# ---------------------------------------------------------------------------
# In-process executor (no container, no worker task)
# ---------------------------------------------------------------------------


def _config_from(node_config: Any, node_input: Any = None) -> Dict[str, Any]:
    """Node config -> the call's arguments. Fail-closed: anything unusable is a
    node failure, never a guess. No header field exists at all, so a caller has
    no way to inject a header; the only authority MOD holds on this path is the
    call token it just minted."""
    cfg = node_config if isinstance(node_config, dict) else {}
    # FIX-NODE-CONFIG-SHAPE-1129 (proof F-3) — THREE config shapes, all accepted,
    # with the precedence the orchestrator itself uses (workflow_orchestrator.py:355
    # reads `data.get("extraVariables") or data.get("extra_variables")`, camelCase
    # FIRST, and _variable_names:305 walks ("extraVariables", "extra_variables")):
    #   1. flat top-level UPPER_CASE keys (the seed/graph form)          lowest
    #   2. snake-case bag `extra_variables` (the graph/DB form)
    #   3. camelCase bag `extraVariables` (what the Workflow Builder saves:
    #      hooks/useWorkflowApi.ts + node-config-panel.tsx write data.extraVariables)
    # A Builder-saved node used to fail `stack_call_node_missing_target` because
    # only shapes 1 and 2 were read. Highest shape wins on a name collision.
    def _bag(key):
        v = cfg.get(key)
        return v if isinstance(v, dict) else {}
    merged = {**{k: v for k, v in cfg.items()
                 if k in _CONFIG_KEYS and not isinstance(v, dict)},
              **_bag("extra_variables"), **_bag("extraVariables")}

    stack_raw = merged.get("STACK_ID", "")
    try:
        stack_id = int(str(stack_raw).strip())
    except (TypeError, ValueError):
        return {"error": "stack_call_node_missing_target"}
    service = str(merged.get("SERVICE") or "").strip()
    if not service or len(service) > 128:
        return {"error": "stack_call_node_missing_target"}
    method = str(merged.get("METHOD") or "GET").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        return {"error": "stack_call_node_bad_method"}

    query: list = []
    qraw = merged.get("QUERY_JSON") or ""
    if isinstance(qraw, dict):
        qobj = qraw
    elif str(qraw).strip():
        try:
            qobj = json.loads(str(qraw))
        except (TypeError, ValueError):
            return {"error": "stack_call_node_bad_query"}
        if not isinstance(qobj, dict):
            return {"error": "stack_call_node_bad_query"}
    else:
        qobj = {}
    for k, v in qobj.items():
        if not isinstance(k, str) or not isinstance(v, (str, int, float, bool)):
            return {"error": "stack_call_node_bad_query"}
        query.append((k, str(v)))

    body_raw = merged.get("BODY") or ""
    if isinstance(body_raw, (dict, list)):
        body_raw = json.dumps(body_raw)
    body = body_raw.encode("utf-8") if isinstance(body_raw, str) else b""
    if not body and isinstance(node_input, (dict, list)):
        body = json.dumps(node_input).encode("utf-8")
    if len(body) > MAX_REQUEST_BYTES:
        return {"error": "stack_call_node_body_too_large"}

    ctype = str(merged.get("CONTENT_TYPE") or "application/json").strip()
    headers = None
    if body:
        # F-4 (REVIEW-STACK-CALL-NODE-1129): httpx does NOT reject CR/LF inside a
        # header VALUE ("application/json\\r\\nX-Evil: 1" survives verbatim into
        # the request), so the ONLY header this node sets is validated here: no
        # control character at all (CR, LF, NUL, any other C0/C1 byte). A header
        # NAME can never come from the author, and the shared core's denylist
        # still strips every x-mod-*/x-on-behalf-of copy.
        if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in ctype) or len(ctype) > 200:
            return {"error": "stack_call_node_bad_content_type"}
        headers = {"Content-Type": ctype}
    # FIX-NODE-CONFIG-SHAPE-1129 (proof F-6) — the route's own URL reads
    # /v1/stacks/{id}/services/{svc}/call/{path}, so a user typing the natural
    # "/echo" in the Builder gets the route's 400 "Invalid call path". The NODE
    # strips EXACTLY ONE leading slash (so "/echo" == "echo"); a SECOND one
    # ("//echo") is left for _normalize_path, which refuses it — decided:
    # REFUSED, not collapsed, because "//..." is exactly the shape the guard
    # exists to reject (protocol-relative / off-service steering). Traversal
    # ("../x"), absolute URLs, "@", CRLF/control chars and encoded slashes stay
    # refused for both forms.
    node_path = str(merged.get("PATH") or "")
    if node_path.startswith("/"):
        node_path = node_path[1:]
    # A control character anywhere in the path would be smuggled into the URL
    # (httpx rejects it, but the node refuses it with its OWN code so the
    # failure is named, not an opaque InvalidURLError).
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in node_path):
        return {"error": "stack_call_node_bad_path"}
    return {"stack_id": stack_id, "service": service, "method": method,
            "path": node_path, "query": query,
            "body": body, "headers": headers}


_CONFIG_KEYS = ("STACK_ID", "SERVICE", "METHOD", "PATH", "QUERY_JSON", "BODY",
                "CONTENT_TYPE")


def _failure_for(exc) -> Dict[str, Any]:
    """Route semantics -> a node failure envelope. The node never invents a
    message: the detail is the route's own (404 not-found for another tenant's
    stack, 503 "Stack is not running", 502 "Stack service unreachable" /
    "upstream_aborted", 400 "Invalid call path", 413 "Request body too large")."""
    detail = getattr(exc, "detail", None) or "stack call refused"
    return {"status": "failed",
            "failure_reason": f"stack_call_refused_{int(getattr(exc, 'status_code', 500))}: {detail}"[:500]}


def run_stack_service_call_node(db: Session, *, tenant_id: Optional[int],
                                workflow_run_id: int, node_id: str,
                                node_config: Any, node_run_id: Optional[int] = None,
                                node_input: Any = None) -> Dict[str, Any]:
    """Run ONE stack-service-call node on ``db`` (the bg thread's session).

    Returns the envelope the orchestrator writes: ``{"status": "completed",
    "outputs": {...}}`` or ``{"status": "failed", "failure_reason": ...}``.
    Identity is the RUN's initiating user (``WorkflowRun.triggered_by_user_id``,
    the authority the run acts under) — never a service user and never a user
    named in the node config. The audit row is the route's own ``stack_call``
    event, tagged ``source="workflow_node"`` + ``run_id`` + ``node_id``.
    """
    from models import WorkflowRun, User, UserStatus
    run = db.get(WorkflowRun, workflow_run_id) if workflow_run_id is not None else None
    if run is None:
        return {"status": "failed", "failure_reason": "stack_call_run_not_found"}
    # F-1 (REVIEW-STACK-CALL-NODE-1129) — the identity guard is CODE, not a
    # docstring claim. A run with NO initiating user is refused; the user must
    # EXIST; and it must be ACTIVE — the same check dependencies.py applies to
    # route callers (`require_active_user`:496 and the api-key path:1673, which
    # also refuses an inactive SERVICE account). A service account / App backing
    # user (`is_service_account`) is refused here explicitly: this node acts with
    # the RUN's authority, so it must never run as a service user.
    user_id = getattr(run, "triggered_by_user_id", None)
    if not user_id:
        return {"status": "failed", "failure_reason": "stack_call_node_no_run_user"}
    user = db.get(User, user_id)
    if user is None:
        return {"status": "failed", "failure_reason": "stack_call_node_run_user_missing"}
    if getattr(user, "is_service_account", False):
        return {"status": "failed", "failure_reason": "stack_call_node_run_user_is_service"}
    if getattr(user, "status", None) != UserStatus.ACTIVE:
        return {"status": "failed", "failure_reason": "stack_call_node_run_user_not_active"}
    # F-6 (REVIEW-STACK-CALL-NODE-1129) — the run's tenant row and the user's
    # tenant are cross-checked; on a mismatch the call is REFUSED (a stale FK /
    # corrupted import must not mint a token, pin a stack or write an audit row
    # under a tenant the run does not belong to). The run's tenant is what the
    # pin, the mint and the audit use below (the user's own tenant equals it
    # here, so the shared core keeps taking the user row as the authority).
    run_tenant_id = getattr(run, "tenant_id", None)
    if run_tenant_id is None or user.tenant_id != run_tenant_id:
        return {"status": "failed", "failure_reason": "stack_call_node_run_user_tenant_mismatch"}

    args = _config_from(node_config, node_input)
    if "error" in args:
        return {"status": "failed", "failure_reason": args["error"]}

    try:
        _result = asyncio.run(
            stack_call_shared.call_stack(
                db=db, user=user, stack_id=args["stack_id"],
                service=args["service"], method=args["method"],
                path=args["path"], query=args["query"], body=args["body"],
                inbound_headers=args["headers"],
                max_response_bytes=MAX_RESPONSE_BYTES,
                # BUILD-DOROTHY6-PLATFORM-IDENTITY-113 — hand the stack the
                # platform-verified identity of the run: the OBO delegation
                # minted from THIS run's initiating user row (the same `user`
                # resolved and guarded above). The mint is opt-in gated and
                # never raises, so a stack that did not opt in sees exactly
                # today's bytes.
                obo_from_run_user=True,
                source="workflow_node", run_id=workflow_run_id, node_id=node_id,
            ))[2]
    except HTTPException as exc:
        return _failure_for(exc)
    except Exception as exc:  # noqa: BLE001 — the envelope owns the failure
        logger.warning(
            "stack-service-call node %s (run %s) failed: %s",
            node_id, workflow_run_id, type(exc).__name__)
        return {"status": "failed",
                "failure_reason": f"stack_call_node_error: {type(exc).__name__}"}

    text = _result["body"].decode("utf-8", errors="replace")
    parsed = None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = None
    outputs = {"ok": True, "status": int(_result["status"]),
               "body": text, "json": parsed,
               "bytes": len(_result["body"]), "truncated": False}
    # F-3 (REVIEW-STACK-CALL-NODE-1129) — the SAME clamp + exact-value secret mask
    # the WORKER path applies before it stores node outputs
    # (routers/worker_tasks.py report_task_complete:3862 ->
    # crud/node_run_cud.clamp_node_run_text + utils.secret_redaction.mask_exact_values
    # over services/secrets_service.masked_secret_values_for_run). An in-process node
    # never goes through that report, so without this a service echoing one of the
    # run's secrets would be persisted verbatim in NodeRun.outputs, and a body
    # between the node_run.content_max_chars cap and the 8 MiB read cap would land
    # unbounded. `truncated` says when the clamp actually cut.
    from utils.secret_redaction import mask_exact_values
    from crud.node_run_cud import clamp_node_run_text
    try:
        from services import secrets_service
        _vals = secrets_service.masked_secret_values_for_run(db, workflow_run_id)
    except Exception:  # noqa: BLE001 — masking degrades, never breaks the node
        _vals = []
    if _vals:
        outputs = mask_exact_values(outputs, _vals)
    try:
        from services import platform_settings as _ps
        _cap = _ps.get_setting("node_run.content_max_chars", db=db)
    except Exception:  # noqa: BLE001 — a settings miss means "no clamp"
        _cap = None
    if isinstance(_cap, int) and _cap > 0:
        _before = str(outputs.get("body") or "")
        outputs = clamp_node_run_text(outputs, _cap)
        # the clamp appends "…[truncated N chars]" when it cuts: compare the
        # pre-clamp length against the cap so `truncated` is exact, not inferred
        if len(_before) > _cap:
            outputs["truncated"] = True
    return {"status": "completed", "outputs": outputs}