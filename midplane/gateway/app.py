"""Mid-plane Gateway API v0.

The checked-in OpenAPI document is openapi/midplane-v0.yaml. Change this
module and regenerate that file together. CI rejects a drift.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from base64 import urlsafe_b64decode, urlsafe_b64encode
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, Query, Request
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from midplane.gateway.errors import APIError
from midplane.gateway.openapi_contract import apply_contract
from midplane.gateway.keys import hash_token, pepper_from_env
from midplane.gateway.limiter import RateLimiter
from midplane.gateway.store import GatewayStore, KeyRecord, RunRecord, utc_now
from midplane.agents.schema_agent import schema_task
from midplane.graph import retrieval_enabled_from_env, stream_review
from midplane.integrations.approvals import (
    ApprovalConflict,
    ApprovalForbidden,
    ApprovalQueue,
    approvals_enabled_from_env,
)
from midplane.integrations.clearance import parse_clearance_run, refuse_consent_warn_outside_test
from midplane.integrations.device_approval import refuse_device_binding_warn_outside_test
from midplane.integrations.nodeos import nodeos_enabled_from_env
from midplane.integrations.rail import cloud_event, rail_events_url
from midplane.ops.health import graph_summary, liveness, run_readiness
from midplane.ops.outbox import OpsOutbox
from midplane.retrieval.chain import ChainStep, HopTrace
from midplane.retrieval.service import RetrievalService
from midplane.retrieval.types import FilterError, RetrievalResult, validate_filters
from midplane.store import EpisodeStore, InvalidEpisodeCursor, open_store, resolve_database_url

logger = logging.getLogger(__name__)

API_DESCRIPTION = """
Mid-plane Gateway API v0. Paths live under /v1. This document's version is 0.1.0.

Authentication v0: `Authorization: Bearer <api key>` on every path except `GET /healthz`, `GET /v1/health`, `GET /v1/ready`, and `GET /v1/health/graph`.
Keys are scoped to a client id such as `ios-dev`. A key reads only the runs and episodes created with that key.

Errors use one shape: `{"error": {"code": string, "message": string, "request_id": string}}`.
Every response carries `X-Request-ID`. Clients may send that header; otherwise the server generates one.

Pagination: list bodies are `{"data": [...], "next_cursor": string | null, "limit": integer}`.
`limit` defaults to 50 and must be from 1 to 100. `cursor` is opaque. Send `next_cursor` back as `cursor` for the next page. An unknown cursor returns `invalid_cursor`.

Rate limiting v0 is per API key inside a single process. Authenticated responses include `RateLimit-Limit`, `RateLimit-Remaining`, and `RateLimit-Reset` (seconds until the window moves). Over the limit, the status is 429, the code is `rate_limited`, and the response also includes `Retry-After`.

Auth v1 is not built. The planned path is Sign in with Apple, then a short-lived JWT from this gateway. Bearer API keys stay available for service clients.

`POST /v1/runs` accepts `task_type` `code_review`, `schema_agent`, or `clearance`, or an `agent` name (`schema-agent` or `schema_agent`). `task_type` is an open enum: adding a value is not a breaking change. A code review requires `input.diff`. A schema agent run requires `input.goal` (or a non-default `input.instructions`). A clearance run requires `input.brief` and 1 to 8 known `input.agent_ids`.

`GET /v1/health` is liveness. `GET /v1/ready` is readiness. `GET /v1/health/graph` summarizes registered nodes and the trace fields on episodes.

`GET /v1/approvals` is the gated-step queue. It is off unless `MIDPLANE_APPROVALS` is set. `POST /v1/approvals/{approval_id}/decision` also requires an owner credential and fails closed when no verifier is configured. The queue records the decision. It does not execute the step.

`GET /v1/events` reads the local ops outbox. It does not call Rail. `POST /v1/retrieve` searches episode memory, schema and connector documents, or decision traces.
Episode and trace hits are limited to the API key's client. A chain spec hops across those stores inside this process.
The endpoint does not call a model.

This contract has no trading endpoints.
""".strip()

_bearer = HTTPBearer(auto_error=False, description="Bearer API key scoped to a client such as ios-dev.")


_TASK_TYPES = {"code_review", "schema_agent", "clearance"}
_AGENT_TASKS = {
    "schema_agent": "schema_agent",
    "schema-agent": "schema_agent",
    "code_review": "code_review",
    "code-review": "code_review",
}
_DEFAULT_INSTRUCTIONS = "Review this diff."


def resolve_run_target(task_type: str | None, agent: str | None) -> str:
    """Return code_review or schema_agent from a task type, an agent name, or both."""

    agent_key = (agent or "").strip().lower()
    from_agent = _AGENT_TASKS.get(agent_key) if agent_key else None
    if agent_key and from_agent is None:
        raise ValueError("agent must be code_review, code-review, schema_agent, or schema-agent")
    if task_type and from_agent and task_type != from_agent:
        raise ValueError("agent and task_type name different workers")
    resolved = task_type or from_agent
    if resolved is None:
        raise ValueError("task_type or agent is required")
    return resolved


def schema_goal_from_input(goal: str | None, instructions: str | None) -> str:
    text = (goal or "").strip()
    if text:
        return text
    fallback = (instructions or "").strip()
    if fallback and fallback != _DEFAULT_INSTRUCTIONS:
        return fallback
    return ""


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    diff: str | None = Field(
        default=None,
        description="Unified diff to review. Required when the task is code_review.",
    )
    repo: str = "local"
    instructions: str = _DEFAULT_INSTRUCTIONS
    goal: str | None = Field(
        default=None,
        description="Schema, connector, or integration question. Required when the task is schema_agent.",
    )
    allow_side_effects: bool = False
    allow_writes: bool = False
    brief: str | None = Field(default=None, description="Clearance brief. Required when task_type is clearance.")
    agent_ids: list[str] | None = Field(
        default=None,
        description="Clearance catalog ids, 1 to 8. Required when task_type is clearance.",
    )
    commit: str | None = Field(default=None, description="Optional Clearance commit message.")


class CreateRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_type: str | None = Field(
        default=None,
        description="Worker to run: code_review or schema_agent. Optional when agent is set. JSON null is allowed.",
    )

    @field_validator("task_type")
    @classmethod
    def known_task_type(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in _TASK_TYPES:
            raise ValueError("must be code_review, schema_agent, or clearance")
        return value
    agent: str | None = Field(
        default=None,
        max_length=100,
        description="Agent name. schema-agent selects the schema agent. Optional when task_type is set.",
    )
    input: RunInput
    client_ref: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def resolve_target(self) -> CreateRunRequest:
        self.task_type = resolve_run_target(self.task_type, self.agent)  # type: ignore[assignment]
        if self.task_type == "code_review" and not (self.input.diff or "").strip():
            raise ValueError("input.diff is required for code_review")
        if self.task_type == "schema_agent" and not schema_goal_from_input(self.input.goal, self.input.instructions):
            raise ValueError("input.goal is required for schema_agent")
        if self.task_type == "clearance":
            from midplane.integrations.clearance import ClearanceValidation, parse_clearance_run

            try:
                parsed = parse_clearance_run(self.input.brief, self.input.agent_ids, self.input.commit)
            except ClearanceValidation as exc:
                raise ValueError(str(exc)) from exc
            self.input.brief = parsed.brief
            self.input.agent_ids = list(parsed.agent_ids)
            self.input.commit = parsed.commit
        return self


class CreateRunResponse(BaseModel):
    run_id: str
    status: Literal["queued", "running", "succeeded", "failed", "not_executed"]


class RunStatusResponse(BaseModel):
    """Nullable fields are sent as JSON null and may also be omitted.

    result, episode_id, client_ref, and error use type [value, "null"] and are not required.
    """

    run_id: str
    status: Literal["queued", "running", "succeeded", "failed", "not_executed"]
    task_type: str
    result: dict | None = None
    episode_id: str | None = None
    client_ref: str | None = None
    error: str | None = None


class EpisodeResponse(BaseModel):
    episode_id: str
    source: str
    inputs: dict
    plan: dict
    tool_calls: list
    model_choices: list
    outputs: dict
    cost: dict
    latency_ms: int
    outcome: str
    quality_score: float
    score_version: str
    created_at: str
    trace: list


class EpisodeSummary(BaseModel):
    episode_id: str
    source: str
    outcome: str
    quality_score: float
    score_version: str
    created_at: str
    latency_ms: int


class EpisodePage(BaseModel):
    """next_cursor is JSON null when there is no next page. The key is sent. It may also be omitted."""

    data: list[EpisodeSummary]
    next_cursor: str | None = None
    limit: int


class Agent(BaseModel):
    """Stable roster row. `kind` is an open string so later rows can name clearance or nodeos."""

    id: str
    name: str
    title: str
    kind: str
    status: str


class AgentPage(BaseModel):
    """next_cursor is JSON null when there is no next page. The key is sent. It may also be omitted."""

    data: list[Agent]
    next_cursor: str | None = None
    limit: int


class HealthResponse(BaseModel):
    status: Literal["ok"]


class ReadyCheck(BaseModel):
    name: str
    status: Literal["pass", "fail", "skipped"]
    detail: str = ""


class ReadyResponse(BaseModel):
    status: Literal["ready"]
    checks: list[ReadyCheck]


class GraphRoute(BaseModel):
    name: str
    nodes: list[str]


class GraphHealthResponse(BaseModel):
    status: Literal["ok"]
    retrieval_enabled: bool
    approvals_enabled: bool
    nodeos_enabled: bool
    rail_emitter_enabled: bool
    nodes: list[str]
    routes: list[GraphRoute]
    trace_fields: list[str]


class ApprovalRecord(BaseModel):
    id: str
    kind: Literal["publish", "deploy", "post", "spend", "other"]
    requester: str
    run_id: str | None = None
    episode_id: str | None = None
    trace_id: str | None = None
    summary: str
    payload_digest: str
    status: Literal["pending", "approved", "rejected", "expired", "executed"]
    created_at: str
    expires_at: str
    decided_at: str | None = None


class ApprovalPage(BaseModel):
    data: list[ApprovalRecord]
    next_cursor: str | None = None
    limit: int


class ApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    reason: str | None = None
    digest: str | None = Field(
        default=None,
        description="Optional confirmation of the payload digest the owner is deciding.",
    )


class OpsEventPage(BaseModel):
    data: list[dict]
    next_cursor: str | None = None
    limit: int


class ChainStepRequest(BaseModel):
    """One hop. ``query`` defaults to the request query. ``use_previous`` appends the prior hit's name."""

    model_config = ConfigDict(extra="forbid")
    store: Literal["episodes", "schema", "traces"]
    query: str | None = None
    filters: dict | None = None
    top_k: int | None = Field(default=None, ge=1, le=50)
    use_previous: bool = False


class RetrieveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    store: Literal["episodes", "schema", "traces", "chain"]
    query: str = Field(min_length=1, max_length=4000)
    filters: dict | None = None
    top_k: int = Field(default=5, ge=1, le=50)
    chain: list[ChainStepRequest] | None = None


class ScoreBreakdownModel(BaseModel):
    """warning is JSON null when the hit is not a failure or a planned connector."""

    knn: float
    lexical: float
    field_match: float
    prior: float
    rerank: float
    final: float
    warning: str | None = None
    weights: dict
    terms: dict
    reranker: str


class RetrievalHitModel(BaseModel):
    """fusion_score is JSON null unless this hit came from a multi-hop chain."""

    doc_id: str
    store: str
    text: str
    score: float
    fusion_score: float | None = None
    metadata: dict
    breakdown: ScoreBreakdownModel


class HopModel(BaseModel):
    hop: int
    store: str
    query: str
    filters: dict
    doc_ids: list[str]
    dropped_duplicates: list[str]
    model_rewritten: bool


class RetrieveResponse(BaseModel):
    data: list[RetrievalHitModel]
    hops: list[HopModel]
    fused: bool
    truncated: bool


def load_roster() -> list[dict]:
    payload = json.loads(Path(__file__).with_name("roster.json").read_text())
    if not isinstance(payload, list):
        raise RuntimeError("roster.json must be a list")
    for item in payload:
        for key in ("id", "name", "title", "kind", "status"):
            if not str(item.get(key) or "").strip():
                raise RuntimeError(f"roster entry is missing {key}")
    return payload


def encode_cursor(value: str) -> str:
    return urlsafe_b64encode(value.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> str:
    padding = "=" * (-len(cursor) % 4)
    try:
        decoded = urlsafe_b64decode((cursor + padding).encode()).decode()
    except Exception as exc:
        raise APIError(400, "invalid_cursor", "The cursor is not valid.") from exc
    if not decoded:
        raise APIError(400, "invalid_cursor", "The cursor is not valid.")
    return decoded


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "req_unknown")


def _rate_headers(request: Request) -> dict[str, str]:
    limit = getattr(request.state, "rate_limit", None)
    if not limit:
        return {}
    return {
        "RateLimit-Limit": str(limit),
        "RateLimit-Remaining": str(getattr(request.state, "rate_remaining", 0)),
        "RateLimit-Reset": str(getattr(request.state, "rate_reset", 1)),
    }


def _error_response(request: Request, error: APIError) -> JSONResponse:
    headers = {"X-Request-ID": _request_id(request)}
    headers.update(_rate_headers(request))
    if error.status_code == 429:
        headers["Retry-After"] = headers.get("RateLimit-Reset", "60")
    return JSONResponse(status_code=error.status_code, content=error.body(_request_id(request)), headers=headers)


def _format_sse(event: dict) -> str:
    data = json.dumps(event["data"], separators=(",", ":"), sort_keys=True)
    return f"id: {event['id']}\nevent: {event['event']}\ndata: {data}\n\n"


def _record_event(gateway: GatewayStore, run_id: str, name: str, data: dict) -> None:
    current = gateway.get_run(run_id)
    previous = current.events if current is not None else []
    next_id = int(previous[-1]["id"]) + 1 if previous else 1
    gateway.append_event(run_id, {"id": next_id, "event": name, "data": data})


def _resume_after(events: list, header: str | None) -> int:
    """Return the last id the client has. Unknown ids replay from the start."""

    if header is None or not str(header).strip():
        return 0
    try:
        requested = int(str(header).strip())
    except ValueError:
        return 0
    known = {int(event["id"]) for event in events if isinstance(event, dict) and "id" in event}
    if requested in known:
        return requested
    return 0


def _run_body(record: RunRecord) -> RunStatusResponse:
    return RunStatusResponse(
        run_id=record.run_id,
        status=record.status,  # type: ignore[arg-type]
        result=record.result,
        episode_id=record.episode_id,
        task_type=record.task_type,
        client_ref=record.client_ref,
        error=record.error_message,
    )


def create_app(
    database_url: str | None = None,
    rate_limit_per_minute: int | None = None,
    pepper: str | None = None,
    episode_store: EpisodeStore | None = None,
    approval_verifier=None,
    approvals_enabled: bool | None = None,
    nodeos_enabled: bool | None = None,
) -> FastAPI:
    refuse_consent_warn_outside_test()
    refuse_device_binding_warn_outside_test()
    url = database_url if database_url is not None else resolve_database_url()
    limit = (
        rate_limit_per_minute
        if rate_limit_per_minute is not None
        else int(os.environ.get("MIDPLANE_RATE_LIMIT_PER_MINUTE", "60"))
    )
    key_pepper = pepper if pepper is not None else pepper_from_env()
    gateway = GatewayStore(url)
    episodes = episode_store if episode_store is not None else open_store(url)
    retrieval = RetrievalService(url, episodes)
    limiter = RateLimiter(limit)
    roster = load_roster()
    ops = OpsOutbox(url, events_url=rail_events_url())
    approvals_on = approvals_enabled_from_env() if approvals_enabled is None else approvals_enabled
    nodeos_on = nodeos_enabled_from_env() if nodeos_enabled is None else nodeos_enabled
    approvals = ApprovalQueue(url, enabled=approvals_on, ops=ops)
    retrieval_on = retrieval_enabled_from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        stop = threading.Event()
        if app.state.ops.events_url:
            def loop() -> None:
                while not stop.wait(1.0):
                    try:
                        app.state.ops.pump()
                    except Exception:
                        logger.info("ops pump failed")

            threading.Thread(target=loop, name="rail-ops-pump", daemon=True).start()
        yield
        stop.set()

    app = FastAPI(
        title="Mid-plane Gateway API",
        version="0.1.0",
        summary="v0 HTTP contract for iOS and other clients.",
        description=API_DESCRIPTION,
        servers=[{"url": "http://localhost:8000", "description": "Local"}],
        lifespan=lifespan,
    )
    app.state.gateway = gateway
    app.state.episodes = episodes
    app.state.retrieval = retrieval
    app.state.limiter = limiter
    app.state.pepper = key_pepper
    app.state.ops = ops
    app.state.approvals = approvals
    app.state.approval_verifier = approval_verifier
    app.state.approvals_enabled = approvals_on
    app.state.nodeos_enabled = nodeos_on
    app.state.retrieval_enabled = retrieval_on
    app.state.ops_status = {}

    def custom_openapi():
        if app.openapi_schema:
            return app.openapi_schema
        schema = FastAPI.openapi(app)
        app.openapi_schema = apply_contract(schema)
        return app.openapi_schema

    app.openapi = custom_openapi

    @app.middleware("http")
    async def request_ids(request: Request, call_next):
        incoming = request.headers.get("x-request-id")
        request.state.request_id = incoming.strip() if incoming and incoming.strip() else f"req_{uuid.uuid4().hex}"
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        for name, value in _rate_headers(request).items():
            response.headers[name] = value
        return response

    @app.exception_handler(APIError)
    async def api_error(_request: Request, exc: APIError):
        return _error_response(_request, exc)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        details = []
        for item in exc.errors():
            field = ".".join(str(piece) for piece in item.get("loc", []) if piece != "body") or "body"
            issue = str(item.get("msg", "Invalid request"))
            details.append({"field": field, "issue": issue})
        summary = "; ".join(f"{item['field']}: {item['issue']}" for item in details) or "Invalid request."
        return _error_response(
            request,
            APIError(422, "validation_error", summary, details=details or None),
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        codes = {
            400: "validation_error",
            401: "unauthorized",
            403: "unauthorized",
            404: "not_found",
            405: "method_not_allowed",
            422: "validation_error",
            429: "rate_limited",
        }
        detail = exc.detail if isinstance(exc.detail, str) else "The request failed."
        return _error_response(request, APIError(exc.status_code, codes.get(exc.status_code, "internal_error"), detail))

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        logger.exception("unhandled gateway error", exc_info=exc)
        return _error_response(request, APIError(500, "internal_error", "The request failed."))

    def require_key(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    ) -> KeyRecord:
        if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
            raise APIError(401, "unauthorized", "Missing or invalid API key.")
        record = gateway.find_active_key(hash_token(credentials.credentials, key_pepper))
        if record is None:
            raise APIError(401, "unauthorized", "Missing or invalid API key.")
        request.state.rate_limit = limiter.per_minute
        allowed, remaining, reset = limiter.check(record.key_id)
        request.state.rate_remaining = remaining
        request.state.rate_reset = reset
        if not allowed:
            raise APIError(429, "rate_limited", "Rate limit exceeded.")
        return record

    def _owned_run(run_id: str, key: KeyRecord) -> RunRecord:
        record = gateway.get_run(run_id)
        if record is None or record.client_id != key.client_id:
            raise APIError(404, "not_found", "Run not found.")
        return record

    def _emit(event_type: str, severity: str, subject: str, data: dict, episode_id: str | None = None, trace_id: str | None = None) -> None:
        ops.append(
            cloud_event(
                type=event_type,
                severity=severity,
                subject=subject,
                data=data,
                episode_id=episode_id,
                trace_id=trace_id,
            )
        )

    def _graph_kwargs() -> dict:
        return {
            "approvals": approvals,
            "approvals_enabled": approvals_on,
            "nodeos_enabled": nodeos_on,
            "ops": ops,
        }

    def _execute(run_id: str, payload: dict) -> None:
        gateway.mark_running(run_id)
        task_type = str(payload.get("task_type") or "code_review")
        observed = utc_now()
        _record_event(
            gateway,
            run_id,
            "run.started",
            {"run_id": run_id, "task_type": task_type, "at": observed},
        )
        _emit("midplane.run.started", "info", run_id, {"run_id": run_id, "task_type": task_type})
        worker_episodes = None
        try:
            worker_episodes = open_store(url)
            shared = _graph_kwargs()
            if task_type == "schema_agent":
                goal = schema_goal_from_input(payload.get("goal"), payload.get("instructions"))
                events = stream_review(
                    diff=payload.get("diff") or "",
                    repo=payload.get("repo") or "local",
                    instructions=goal,
                    run_id=run_id,
                    thread_id=run_id,
                    source="dev_guild",
                    role="schema_agent",
                    task=schema_task(
                        goal,
                        repo=payload.get("repo") or "local",
                        diff=payload.get("diff") or "",
                        constraints={
                            "allow_side_effects": bool(payload.get("allow_side_effects")),
                            "allow_writes": bool(payload.get("allow_writes")),
                        },
                    ),
                    store=worker_episodes,
                    **shared,
                )
            elif task_type == "clearance":
                parsed = parse_clearance_run(payload.get("brief"), payload.get("agent_ids"), payload.get("commit"))
                events = stream_review(
                    diff="",
                    repo=payload.get("repo") or "local",
                    instructions=parsed.brief,
                    run_id=run_id,
                    thread_id=run_id,
                    source="dev_guild",
                    role="clearance",
                    task={
                        "role": "clearance",
                        "brief": parsed.brief,
                        "agent_ids": list(parsed.agent_ids),
                        "commit": parsed.commit,
                        "instructions": parsed.brief,
                        "repo": payload.get("repo") or "local",
                        "diff": "",
                        "client_id": payload.get("client_id") or "local",
                    },
                    store=worker_episodes,
                    **shared,
                )
            else:
                events = stream_review(
                    diff=payload["diff"],
                    repo=payload.get("repo") or "local",
                    instructions=payload.get("instructions") or "Review this diff.",
                    run_id=run_id,
                    thread_id=run_id,
                    source="app",
                    role="code_review",
                    store=worker_episodes,
                    **shared,
                )
            for event in events:
                if event["type"] == "node":
                    at = utc_now()
                    _record_event(gateway, run_id, "node.started", {"node": event["node"], "at": at})
                    _record_event(
                        gateway,
                        run_id,
                        "node.completed",
                        {"node": event["node"], "status": "completed", "at": at},
                    )
                elif event["type"] == "done":
                    episode_id = event["episode_id"]
                    at = utc_now()
                    output = event.get("output") if isinstance(event.get("output"), dict) else {}
                    not_executed = event["outcome"] == "not_executed" or output.get("proposed_state") == "not_executed"
                    succeeded = event["outcome"] == "success" and not not_executed
                    if not_executed:
                        _record_event(
                            gateway,
                            run_id,
                            "run.not_executed",
                            {
                                "run_id": run_id,
                                "status": "not_executed",
                                "episode_id": episode_id,
                                "at": at,
                            },
                        )
                        _emit(
                            "midplane.run.not_executed",
                            "info",
                            run_id,
                            {"run_id": run_id, "status": "not_executed"},
                            episode_id=episode_id,
                        )
                        gateway.finish_run(
                            run_id,
                            status="not_executed",
                            result=output or None,
                            episode_id=episode_id,
                            error_message=None,
                        )
                    elif succeeded:
                        _record_event(
                            gateway,
                            run_id,
                            "run.completed",
                            {
                                "run_id": run_id,
                                "status": "succeeded",
                                "episode_id": episode_id,
                                "at": at,
                            },
                        )
                        if output.get("proposed_state") not in {"awaiting_approval", "skipped"}:
                            _emit(
                                "midplane.run.completed",
                                "info",
                                run_id,
                                {"run_id": run_id, "status": "succeeded"},
                                episode_id=episode_id,
                            )
                        gateway.finish_run(
                            run_id,
                            status="succeeded",
                            result=event["output"],
                            episode_id=episode_id,
                            error_message=None,
                        )
                    else:
                        _record_event(
                            gateway,
                            run_id,
                            "run.failed",
                            {
                                "run_id": run_id,
                                "status": "failed",
                                "episode_id": episode_id,
                                "error": "The graph run finished with outcome=error.",
                                "at": at,
                            },
                        )
                        _emit(
                            "midplane.run.failed",
                            "warn",
                            run_id,
                            {"run_id": run_id, "status": "failed"},
                            episode_id=episode_id,
                        )
                        gateway.finish_run(
                            run_id,
                            status="failed",
                            result=None,
                            episode_id=episode_id,
                            error_message="The graph run finished with outcome=error.",
                        )
        except Exception as exc:
            _record_event(
                gateway,
                run_id,
                "run.failed",
                {
                    "run_id": run_id,
                    "status": "failed",
                    "episode_id": None,
                    "error": str(exc),
                    "at": utc_now(),
                },
            )
            _emit(
                "midplane.run.failed",
                "warn",
                run_id,
                {"run_id": run_id, "status": "failed"},
            )
            gateway.finish_run(
                run_id,
                status="failed",
                result=None,
                episode_id=None,
                error_message=str(exc),
            )
        finally:
            if worker_episodes is not None:
                worker_episodes.close()

    def _note(slot: str, status: str, event_type: str, severity: str, subject: str, data: dict) -> None:
        if app.state.ops_status.get(slot) == status:
            return
        app.state.ops_status[slot] = status
        _emit(event_type, severity, subject, data)

    @app.get("/healthz", response_model=HealthResponse, tags=["health"])
    def healthz() -> HealthResponse:
        return HealthResponse(status="ok")

    @app.get("/v1/health", response_model=HealthResponse, tags=["health"])
    def health() -> HealthResponse:
        _note("health", "ok", "midplane.health.changed", "info", "gateway", {"status": "ok"})
        return HealthResponse(status="ok")

    @app.get("/v1/ready", response_model=ReadyResponse, tags=["health"])
    def ready() -> ReadyResponse:
        report = run_readiness(episodes, retrieval=retrieval, retrieval_enabled=retrieval_on)
        severity = "info" if report["status"] == "ready" else "critical"
        _note(
            "readiness",
            report["status"],
            "midplane.readiness.changed",
            severity,
            "gateway",
            {"status": report["status"]},
        )
        if report["status"] != "ready":
            raise APIError(
                503,
                "not_ready",
                "Readiness checks failed.",
                details=[{"field": item["name"], "issue": item["status"]} for item in report["checks"]],
            )
        return ReadyResponse(
            status="ready",
            checks=[ReadyCheck(**item) for item in report["checks"]],
        )

    @app.get("/v1/health/graph", response_model=GraphHealthResponse, tags=["health"])
    def health_graph() -> GraphHealthResponse:
        summary = graph_summary(
            retrieval_enabled=retrieval_on,
            approvals_enabled=approvals_on,
            nodeos_enabled=nodeos_on,
            rail_enabled=bool(ops.events_url),
        )
        return GraphHealthResponse(**summary)

    def _approval_model(record: dict) -> ApprovalRecord:
        return ApprovalRecord(
            id=record["id"],
            kind=record["kind"],
            requester=record["requester"],
            run_id=record["run_id"],
            episode_id=record["episode_id"],
            trace_id=record["trace_id"],
            summary=record["summary"],
            payload_digest=record["payload_digest"],
            status=record["status"],
            created_at=record["created_at"],
            expires_at=record["expires_at"],
            decided_at=record["decided_at"],
        )

    def _require_approvals() -> None:
        if not approvals_on:
            raise APIError(404, "approvals_disabled", "MIDPLANE_APPROVALS is off.")

    @app.get("/v1/approvals", response_model=ApprovalPage, tags=["approvals"])
    def list_approvals(
        status: Literal["pending", "approved", "rejected", "expired", "executed"] = "pending",
        limit: int = Query(default=50, ge=1, le=100),
        cursor: str | None = None,
        key: KeyRecord = Depends(require_key),
    ) -> ApprovalPage:
        _require_approvals()
        try:
            rows, nxt = approvals.list_approvals(client_id=key.client_id, status=status, cursor=cursor, limit=limit)
        except ValueError as exc:
            raise APIError(422, "validation_error", str(exc)) from exc
        return ApprovalPage(data=[_approval_model(item) for item in rows], next_cursor=nxt, limit=limit)

    @app.get("/v1/approvals/{approval_id}", response_model=ApprovalRecord, tags=["approvals"])
    def get_approval(approval_id: str, key: KeyRecord = Depends(require_key)) -> ApprovalRecord:
        _require_approvals()
        record = approvals.get(approval_id, key.client_id)
        if record is None:
            raise APIError(404, "not_found", "Approval not found.")
        return _approval_model(record)

    @app.post("/v1/approvals/{approval_id}/decision", response_model=ApprovalRecord, tags=["approvals"])
    def decide_approval(
        approval_id: str,
        body: ApprovalDecisionRequest,
        key: KeyRecord = Depends(require_key),
        owner_credential: str | None = Header(default=None, alias="X-Owner-Credential"),
    ) -> ApprovalRecord:
        _require_approvals()
        verifier = app.state.approval_verifier
        if verifier is None or not owner_credential:
            raise APIError(401, "owner_auth_required", "Owner verification is not configured. The decision was refused.")
        principal = verifier.verify(owner_credential, client_id=key.client_id)
        if principal is None:
            raise APIError(401, "owner_auth_required", "Owner credential was not accepted.")
        try:
            updated = approvals.decide(
                approval_id,
                decision=body.decision,
                principal=principal,
                reason=body.reason,
                digest=body.digest,
            )
        except ApprovalForbidden as exc:
            raise APIError(403, "agent_approval_rejected", str(exc)) from exc
        except ApprovalConflict as exc:
            status_code = 404 if exc.code == "not_found" else 409
            raise APIError(status_code, exc.code, str(exc)) from exc
        return _approval_model(updated)

    @app.get("/v1/events", response_model=OpsEventPage, tags=["ops"])
    def list_events(
        after: str | None = None,
        limit: int = Query(default=50, ge=1, le=100),
        _key: KeyRecord = Depends(require_key),
    ) -> OpsEventPage:
        rows, nxt = ops.list_after(after, limit)
        return OpsEventPage(data=rows, next_cursor=nxt, limit=limit)

    @app.post("/v1/runs", response_model=CreateRunResponse, status_code=201, tags=["runs"])
    def create_run(body: CreateRunRequest, key: KeyRecord = Depends(require_key)) -> CreateRunResponse:
        run_id = str(uuid.uuid4())
        payload = body.input.model_dump()
        payload["task_type"] = body.task_type
        payload["agent"] = body.agent
        payload["client_id"] = key.client_id
        gateway.insert_run(
            run_id=run_id,
            client_id=key.client_id,
            client_ref=body.client_ref,
            task_type=body.task_type,
            payload=payload,
        )
        threading.Thread(target=_execute, args=(run_id, payload), name=f"run-{run_id}", daemon=True).start()
        return CreateRunResponse(run_id=run_id, status="queued")

    @app.get("/v1/runs/{run_id}", response_model=RunStatusResponse, tags=["runs"])
    def get_run(run_id: str, key: KeyRecord = Depends(require_key)) -> RunStatusResponse:
        return _run_body(_owned_run(run_id, key))

    @app.get("/v1/runs/{run_id}/events", tags=["runs"])
    def run_events(
        run_id: str,
        key: KeyRecord = Depends(require_key),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ):
        _owned_run(run_id, key)

        def generate():
            record = gateway.get_run(run_id)
            seen = _resume_after(record.events if record is not None else [], last_event_id)
            deadline = time.monotonic() + 120
            while True:
                record = gateway.get_run(run_id)
                if record is None:
                    return
                for event in record.events:
                    if int(event["id"]) <= seen:
                        continue
                    yield _format_sse(event)
                    seen = int(event["id"])
                if record.status in {"succeeded", "failed", "not_executed"} and all(
                    int(event["id"]) <= seen for event in record.events
                ):
                    return
                if time.monotonic() > deadline:
                    return
                time.sleep(0.05)

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/v1/episodes", response_model=EpisodePage, tags=["episodes"])
    def list_episodes(
        source: Literal["dev_guild", "trading", "app"] | None = None,
        min_score: float | None = Query(default=None, ge=0, le=1),
        limit: int = Query(default=50, ge=1, le=100),
        cursor: str | None = None,
        key: KeyRecord = Depends(require_key),
    ) -> EpisodePage:
        try:
            page, next_cursor = episodes.list_episodes(
                source=source,
                min_score=min_score,
                run_ids=gateway.episode_ids_for_client(key.client_id),
                cursor=cursor,
                limit=limit,
            )
        except InvalidEpisodeCursor as exc:
            raise APIError(400, "invalid_cursor", "The cursor is not valid.") from exc
        return EpisodePage(
            data=[
                EpisodeSummary(
                    episode_id=item.run_id,
                    source=item.source,
                    outcome=item.outcome,
                    quality_score=item.quality_score,
                    score_version=item.score_version,
                    created_at=item.created_at,
                    latency_ms=item.latency_ms,
                )
                for item in page
            ],
            next_cursor=next_cursor,
            limit=limit,
        )

    @app.get("/v1/episodes/{episode_id}", response_model=EpisodeResponse, tags=["episodes"])
    def get_episode(episode_id: str, key: KeyRecord = Depends(require_key)) -> EpisodeResponse:
        owned = gateway.find_run_for_episode(episode_id, key.client_id)
        if owned is None:
            raise APIError(404, "not_found", "Episode not found.")
        episode = episodes.get(episode_id)
        if episode is None:
            raise APIError(404, "not_found", "Episode not found.")
        return EpisodeResponse(
            episode_id=episode.run_id,
            source=episode.source,
            inputs=episode.inputs,
            plan=episode.plan,
            tool_calls=episode.tool_calls,
            model_choices=episode.model_choices,
            outputs=episode.outputs,
            cost=episode.cost,
            latency_ms=episode.latency_ms,
            outcome=episode.outcome,
            quality_score=episode.quality_score,
            score_version=episode.score_version,
            created_at=episode.created_at,
            trace=episode.trace,
        )

    @app.get("/v1/agents", response_model=AgentPage, tags=["agents"])
    def list_agents(
        limit: int = Query(default=50, ge=1, le=100),
        cursor: str | None = None,
        _key: KeyRecord = Depends(require_key),
    ) -> AgentPage:
        start = 0
        if cursor is not None:
            name = decode_cursor(cursor)
            names = [item["name"] for item in roster]
            if name not in names:
                raise APIError(400, "invalid_cursor", "The cursor is not valid.")
            start = names.index(name) + 1
        window = roster[start : start + limit]
        next_cursor = encode_cursor(window[-1]["name"]) if len(roster) > start + limit and window else None
        return AgentPage(
            data=[Agent(**item) for item in window],
            next_cursor=next_cursor,
            limit=limit,
        )

    @app.post("/v1/retrieve", response_model=RetrieveResponse, tags=["retrieval"])
    def retrieve(body: RetrieveRequest, key: KeyRecord = Depends(require_key)) -> RetrieveResponse:
        """Search episode memory, schema and connectors, or decision traces.

        Episodes and traces are limited to this API key's client. Schema documents are shared.
        The chain spec does not call a model. There is no trading side effect.
        """

        if body.store == "chain" and not body.chain:
            raise APIError(422, "validation_error", "chain: required when store is chain")
        if body.store != "chain" and body.chain is not None:
            raise APIError(422, "validation_error", "chain: only valid when store is chain")
        owned = gateway.episode_ids_for_client(key.client_id)
        try:
            if body.store == "chain":
                steps = [
                    ChainStep(
                        store=step.store,
                        query=step.query,
                        filters=_scope_filters(step.store, _merge_filters(body.filters, step.filters), owned),
                        top_k=step.top_k or body.top_k,
                        use_previous=step.use_previous,
                    )
                    for step in body.chain or []
                ]
                with retrieval.memory.guard():
                    if any(step.store == "episodes" for step in steps):
                        retrieval.memory.reindex(episodes)
                    result = retrieval.chain.run(body.query, steps)
                return _retrieve_response(
                    result.hits,
                    result.hops,
                    fused=result.fused,
                    truncated=result.truncated,
                )
            filters = _scope_filters(body.store, body.filters, owned)
            with retrieval.memory.guard():
                if body.store == "episodes":
                    retrieval.memory.reindex(episodes)
                hits = _store_for(retrieval, body.store).retrieve(body.query, top_k=body.top_k, filters=filters)
            hop = HopTrace(
                hop=0,
                store=body.store,
                query=body.query,
                filters=filters,
                doc_ids=[hit.doc_id for hit in hits],
                dropped_duplicates=[],
                model_rewritten=False,
            )
            return _retrieve_response(hits, [hop], fused=False, truncated=False)
        except (FilterError, ValueError) as exc:
            raise APIError(422, "validation_error", str(exc)) from exc

    return app


def _merge_filters(base: dict | None, step: dict | None) -> dict:
    merged = dict(base or {})
    merged.update(step or {})
    return merged


def _scope_filters(store_name: str, filters: dict | None, owned_ids: list[str]) -> dict:
    """Episode and trace filters cannot name another client's run ids."""

    try:
        cleaned = validate_filters(filters)
    except FilterError as exc:
        raise APIError(422, "validation_error", str(exc)) from exc
    if store_name in {"episodes", "traces"}:
        allowed = set(owned_ids)
        if "run_ids" in cleaned:
            allowed &= set(cleaned["run_ids"])
        cleaned["run_ids"] = sorted(allowed)
    else:
        cleaned.pop("run_ids", None)
    return cleaned


def _store_for(retrieval: RetrievalService, name: str):
    stores = {
        "episodes": retrieval.memory,
        "schema": retrieval.schema,
        "traces": retrieval.traces,
    }
    try:
        return stores[name]
    except KeyError as exc:
        raise APIError(422, "validation_error", f"Unknown retrieval store: {name}") from exc


def _retrieve_response(
    hits: list[RetrievalResult],
    hops: list[HopTrace],
    *,
    fused: bool,
    truncated: bool,
) -> RetrieveResponse:
    return RetrieveResponse(
        data=[_hit_model(hit) for hit in hits],
        hops=[
            HopModel(
                hop=hop.hop,
                store=hop.store,
                query=hop.query,
                filters=dict(hop.filters),
                doc_ids=list(hop.doc_ids),
                dropped_duplicates=list(hop.dropped_duplicates),
                model_rewritten=hop.model_rewritten,
            )
            for hop in hops
        ],
        fused=fused,
        truncated=truncated,
    )


def _hit_model(hit: RetrievalResult) -> RetrievalHitModel:
    text = hit.text
    metadata = dict(hit.metadata)
    if len(text) > 2000:
        text = text[:2000]
        metadata["text_truncated"] = True
    return RetrievalHitModel(
        doc_id=hit.doc_id,
        store=hit.store,
        text=text,
        score=hit.score,
        fusion_score=hit.fusion_score,
        metadata=metadata,
        breakdown=ScoreBreakdownModel(**hit.breakdown.as_dict()),
    )
