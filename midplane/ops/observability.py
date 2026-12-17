"""In-process traces and metrics. Off unless MIDPLANE_OBSERVABILITY is on.

No exporter and no network. With the flag off, ``observe_completed_run``
returns before it builds a record. The episode row is not modified here.
``cost_usd`` stays null unless the caller already has the priced decimal
string. The legacy float ``total_usd`` is not copied.

The contract is docs/architecture/observability-v0.md.
"""

from __future__ import annotations

import os
import re
import threading
from typing import Mapping

_ON = {"1", "true", "yes", "on"}
_SOURCES = ("dev_guild", "trading", "app")
_OUTCOMES = ("success", "error", "not_executed")
_NODES = (
    "supervisor",
    "router",
    "retrieve_context",
    "code_review",
    "schema_agent",
    "clearance",
    "episode_writer",
    "website",
)
_WORKERS = ("code_review", "schema_agent", "clearance", "website")
_SCHEMA_ID = "https://schemas.midplane.local/run-metrics/v0"
_COST_PATTERN = r"^(0|[1-9][0-9]*)\.[0-9]{8}$"
_ROLE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_OPAQUE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_COST = re.compile(_COST_PATTERN)
_SECRET = re.compile(r"(?i)(bearer\s|sk-|api[_-]?key|password)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

_SPAN_NAMES = (
    "midplane.run",
    *(f"midplane.node.{node}" for node in _NODES),
    "midplane.model_call",
    "midplane.tool_call",
    "midplane.approval",
)
_METRIC_NAMES = (
    "midplane_run_total",
    "midplane_run_latency_ms",
    "midplane_node_latency_ms",
    "midplane_tool_call_total",
    "midplane_model_call_total",
    "midplane_tokens_total",
    "midplane_error_total",
    "midplane_tool_error_total",
    "midplane_escalation_total",
    "midplane_quality_score",
    "midplane_run_cost",
)


class ObservabilityError(ValueError):
    """A record broke the run-metrics schema or the id rules."""


def observability_enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    """True only for on, 1, true, or yes. Unset and ``off`` are off."""

    source = os.environ if env is None else env
    return source.get("MIDPLANE_OBSERVABILITY", "off").strip().lower() in _ON


def _cost_usd_schema() -> dict:
    return {
        "anyOf": [
            {"type": "null"},
            {"type": "string", "pattern": _COST_PATTERN},
        ]
    }


def _attributes_schema() -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "run_id": {"type": "string"},
            "thread_id": {"type": "string"},
            "source": {"type": "string", "enum": list(_SOURCES)},
            "role": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,63}$"},
            "outcome": {"type": "string", "enum": list(_OUTCOMES)},
            "node": {"type": "string", "enum": list(_NODES)},
            "latency_ms": {"type": "integer", "minimum": 0},
            "model_id": {"type": "string"},
            "status": {"type": "string", "enum": list(_OUTCOMES)},
            "input_tokens": {"type": "integer", "minimum": 0},
            "output_tokens": {"type": "integer", "minimum": 0},
            "cached_tokens": {"type": "integer", "minimum": 0},
            "tool_name": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,63}$"},
            "approver_role": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,63}$"},
            "cost_usd": _cost_usd_schema(),
        },
    }


def _labels_schema() -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "source": {"type": "string", "enum": list(_SOURCES)},
            "role": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,63}$"},
            "outcome": {"type": "string", "enum": list(_OUTCOMES)},
            "node": {"type": "string", "enum": list(_NODES)},
            "direction": {"type": "string", "enum": ["input", "output", "cached"]},
        },
    }


def run_metrics_schema() -> dict:
    """Live run-metrics document. The snapshot must match this dict."""

    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": _SCHEMA_ID,
        "title": "RunMetrics",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "record",
            "version",
            "run_id",
            "thread_id",
            "source",
            "role",
            "outcome",
            "latency_ms",
            "tool_call_count",
            "error_count",
            "input_tokens",
            "output_tokens",
            "cached_tokens",
            "cost_usd",
            "approver_roles",
            "spans",
            "metrics",
            "episode",
        ],
        "properties": {
            "record": {"type": "string", "const": "run_metrics"},
            "version": {"type": "string", "const": "v0"},
            "run_id": {"type": "string", "minLength": 1},
            "thread_id": {"type": "string", "minLength": 1},
            "source": {"type": "string", "enum": list(_SOURCES)},
            "role": {"type": "string"},
            "outcome": {"type": "string", "enum": list(_OUTCOMES)},
            "latency_ms": {"type": "integer", "minimum": 0},
            "tool_call_count": {"type": "integer", "minimum": 0},
            "error_count": {"type": "integer", "minimum": 0},
            "input_tokens": {"type": "integer", "minimum": 0},
            "output_tokens": {"type": "integer", "minimum": 0},
            "cached_tokens": {"type": "integer", "minimum": 0},
            "cost_usd": _cost_usd_schema(),
            "approver_roles": {
                "type": "array",
                "items": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,63}$"},
            },
            "spans": {
                "type": "array",
                "items": {"$ref": "#/$defs/span"},
            },
            "metrics": {
                "type": "array",
                "items": {"$ref": "#/$defs/metric"},
            },
            "episode": {"$ref": "#/$defs/episode_fields"},
        },
        "$defs": {
            "span": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "span_id", "parent_span_id", "latency_ms", "attributes"],
                "properties": {
                    "name": {"type": "string", "enum": list(_SPAN_NAMES)},
                    "span_id": {"type": "string", "pattern": r"^span_[0-9]+$"},
                    "parent_span_id": {"type": ["string", "null"]},
                    "latency_ms": {"type": "integer", "minimum": 0},
                    "attributes": _attributes_schema(),
                },
            },
            "metric": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "kind", "unit", "value", "labels"],
                "properties": {
                    "name": {"type": "string", "enum": list(_METRIC_NAMES)},
                    "kind": {"type": "string", "enum": ["counter", "histogram"]},
                    "unit": {"type": "string", "enum": ["count", "ms", "tokens", "usd", "score"]},
                    "value": {
                        "anyOf": [
                            {"type": "null"},
                            {"type": "number"},
                            {"type": "string", "pattern": _COST_PATTERN},
                        ]
                    },
                    "labels": _labels_schema(),
                },
            },
            "episode_fields": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "run_id",
                    "latency_ms",
                    "outcome",
                    "quality_score",
                    "cost_usd",
                    "trace_nodes",
                ],
                "properties": {
                    "run_id": {"type": "string", "minLength": 1},
                    "latency_ms": {"type": "integer", "minimum": 0},
                    "outcome": {"type": "string", "enum": list(_OUTCOMES)},
                    "quality_score": {"type": ["number", "null"]},
                    "cost_usd": _cost_usd_schema(),
                    "trace_nodes": {"type": "array", "items": {"type": "string", "enum": list(_NODES)}},
                },
            },
        },
    }


def _type_ok(instance: object, typ: object) -> bool:
    if isinstance(typ, list):
        return any(_type_ok(instance, item) for item in typ)
    if typ == "null":
        return instance is None
    if typ == "string":
        return isinstance(instance, str)
    if typ == "integer":
        return isinstance(instance, int) and not isinstance(instance, bool)
    if typ == "number":
        return isinstance(instance, (int, float)) and not isinstance(instance, bool)
    if typ == "boolean":
        return isinstance(instance, bool)
    if typ == "array":
        return isinstance(instance, list)
    if typ == "object":
        return isinstance(instance, dict)
    return False


def _validate(instance: object, schema: dict, root: dict, errors: list[str], path: str) -> None:
    if "$ref" in schema:
        ref = str(schema["$ref"])
        name = ref.rsplit("/", 1)[-1]
        target = (root.get("$defs") or {}).get(name)
        if not isinstance(target, dict):
            errors.append(f"{path} missing {ref}")
            return
        _validate(instance, target, root, errors, path)
        return
    if "anyOf" in schema:
        for option in schema["anyOf"]:
            if not isinstance(option, dict):
                continue
            trial: list[str] = []
            _validate(instance, option, root, trial, path)
            if not trial:
                return
        errors.append(f"{path} matched no schema")
        return
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path} const")
        return
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path} enum")
        return
    if "type" in schema and not _type_ok(instance, schema["type"]):
        errors.append(f"{path} type")
        return
    if isinstance(instance, str):
        minimum = schema.get("minLength")
        if isinstance(minimum, int) and len(instance) < minimum:
            errors.append(f"{path} minLength")
        pattern = schema.get("pattern")
        if isinstance(pattern, str) and re.fullmatch(pattern, instance) is None:
            errors.append(f"{path} pattern")
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, (int, float)) and instance < minimum:
            errors.append(f"{path} minimum")
        if isinstance(maximum, (int, float)) and instance > maximum:
            errors.append(f"{path} maximum")
    if isinstance(instance, dict):
        props = schema.get("properties") or {}
        for name in schema.get("required") or []:
            if name not in instance:
                errors.append(f"{path}.{name} required")
        if schema.get("additionalProperties") is False:
            for name in instance:
                if name not in props:
                    errors.append(f"{path}.{name} additional")
        for name, value in instance.items():
            sub = props.get(name)
            if isinstance(sub, dict):
                _validate(value, sub, root, errors, f"{path}.{name}")
    if isinstance(instance, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(instance):
            _validate(item, schema["items"], root, errors, f"{path}[{index}]")


def validate_run_metrics(record: object, schema: dict | None = None) -> None:
    """Raise ``ObservabilityError`` when ``record`` breaks the schema."""

    document = schema if schema is not None else run_metrics_schema()
    errors: list[str] = []
    _validate(record, document, document, errors, "$")
    if errors:
        raise ObservabilityError("; ".join(errors))


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _role_id(value: object) -> str | None:
    if not isinstance(value, str) or _ROLE.fullmatch(value) is None:
        return None
    return value


def _opaque_id(value: object) -> str | None:
    if not isinstance(value, str) or _OPAQUE_ID.fullmatch(value) is None:
        return None
    if _SECRET.search(value) or _EMAIL.search(value):
        return None
    return value


def _priced(value: object) -> str | None:
    if isinstance(value, str) and _COST.fullmatch(value):
        return value
    return None


def _quality(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if 0 <= float(value) <= 1:
        return float(value)
    return None


def _leak_scan(value: object, path: str) -> None:
    if isinstance(value, str):
        if _EMAIL.search(value) or _SECRET.search(value):
            raise ObservabilityError(f"{path} failed redaction")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _leak_scan(item, f"{path}.{key}")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _leak_scan(item, f"{path}[{index}]")


class InProcessRecorder:
    """Process-local list. Not durable, and empty while the flag is off."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: list[dict] = []

    def add(self, record: dict) -> None:
        with self._lock:
            self._records.append(record)

    def clear(self) -> None:
        with self._lock:
            self._records.clear()

    def snapshot(self) -> list[dict]:
        with self._lock:
            return list(self._records)


_RECORDER = InProcessRecorder()


def recorder() -> InProcessRecorder:
    return _RECORDER


def _labels(**items: object) -> dict:
    labels = {}
    for key, value in items.items():
        if isinstance(value, str) and value:
            labels[key] = value
    return labels


def _attempts(model_choices: object) -> list[dict]:
    if not isinstance(model_choices, list):
        return []
    return [item for item in model_choices if isinstance(item, dict) and item.get("kind") == "attempt"]


def _token_total(cost: object, attempts: list[dict], key: str) -> int:
    if isinstance(cost, dict) and key in cost:
        return _count(cost.get(key))
    return sum(_count(item.get(key)) for item in attempts)


def build_run_metrics(payload: Mapping) -> dict:
    """Build one record from allowlisted fields. Extra keys are ignored."""

    run_id = _opaque_id(payload.get("run_id"))
    if run_id is None:
        raise ObservabilityError("run_id is not an opaque id")
    thread_raw = payload.get("thread_id")
    thread_id = _opaque_id(thread_raw) if thread_raw not in (None, "") else run_id
    if thread_id is None:
        raise ObservabilityError("thread_id is not an opaque id")
    source = payload.get("source")
    if source not in _SOURCES:
        raise ObservabilityError("source is not allowed")
    outcome = payload.get("outcome")
    if outcome not in _OUTCOMES:
        raise ObservabilityError("outcome is not allowed")
    role = _role_id(payload.get("role")) or ""
    latency_ms = _count(payload.get("latency_ms"))
    cost = payload.get("cost") if isinstance(payload.get("cost"), dict) else {}
    attempts = _attempts(payload.get("model_choices"))
    input_tokens = _token_total(cost, attempts, "input_tokens")
    output_tokens = _token_total(cost, attempts, "output_tokens")
    cached_tokens = _token_total(cost, attempts, "cached_tokens")
    cost_usd = _priced(payload.get("cost_usd"))
    if cost_usd is None:
        cost_usd = _priced(cost.get("cost_usd"))
    quality = _quality(payload.get("quality_score"))

    spans: list[dict] = []

    def add(name: str, parent: str | None, elapsed: int, attributes: dict) -> str:
        span_id = f"span_{len(spans)}"
        spans.append(
            {
                "name": name,
                "span_id": span_id,
                "parent_span_id": parent,
                "latency_ms": elapsed,
                "attributes": attributes,
            }
        )
        return span_id

    identity: dict = {"run_id": run_id, "source": source}
    if role:
        identity["role"] = role
    root_attributes = {
        "run_id": run_id,
        "thread_id": thread_id,
        "source": source,
        "outcome": outcome,
        "latency_ms": latency_ms,
        "cost_usd": cost_usd,
    }
    if role:
        root_attributes["role"] = role
    root_id = add("midplane.run", None, latency_ms, root_attributes)

    trace = payload.get("trace") if isinstance(payload.get("trace"), list) else []
    for event in trace:
        if not isinstance(event, dict) or event.get("event") != "end":
            continue
        node = event.get("node")
        if node not in _NODES:
            continue
        node_outcome = event.get("outcome") if event.get("outcome") in _OUTCOMES else outcome
        attributes = {
            **identity,
            "node": node,
            "outcome": node_outcome,
            "latency_ms": _count(event.get("latency_ms")),
        }
        add(f"midplane.node.{node}", root_id, attributes["latency_ms"], attributes)

    worker_parent = root_id
    for span in spans:
        node = span["attributes"].get("node")
        if node in _WORKERS:
            worker_parent = span["span_id"]

    model_spans = 0
    for attempt in attempts:
        model_id = _opaque_id(attempt.get("model_id"))
        if model_id is None:
            continue
        status = attempt.get("status") if attempt.get("status") in _OUTCOMES else "error"
        attributes = {
            "run_id": run_id,
            "model_id": model_id,
            "status": status,
            "input_tokens": _count(attempt.get("input_tokens")),
            "output_tokens": _count(attempt.get("output_tokens")),
            "cached_tokens": _count(attempt.get("cached_tokens")),
            "cost_usd": _priced(attempt.get("cost_usd")),
        }
        add("midplane.model_call", worker_parent, 0, attributes)
        model_spans += 1

    tool_errors = 0
    tool_calls = payload.get("tool_calls") if isinstance(payload.get("tool_calls"), list) else []
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        tool_name = _role_id(call.get("tool") if call.get("tool") is not None else call.get("name"))
        if tool_name is None:
            continue
        status = call.get("status") if call.get("status") in _OUTCOMES else "success"
        if status == "error":
            tool_errors += 1
        add(
            "midplane.tool_call",
            worker_parent,
            0,
            {"run_id": run_id, "tool_name": tool_name, "status": status},
        )

    approver_roles: list[str] = []
    approvals = payload.get("approvals") if isinstance(payload.get("approvals"), list) else []
    for item in approvals:
        if isinstance(item, str):
            kept = _role_id(item)
        elif isinstance(item, dict):
            kept = _role_id(item.get("approver_role") if item.get("approver_role") is not None else item.get("role"))
        else:
            kept = None
        if kept is None or kept in approver_roles:
            continue
        approver_roles.append(kept)
        add("midplane.approval", root_id, 0, {"run_id": run_id, "approver_role": kept})

    base = _labels(source=source, role=role, outcome=outcome)
    identity_labels = _labels(source=source, role=role)
    error_count = 1 if outcome == "error" else 0
    escalations = sum(1 for attempt in attempts if attempt.get("role") == "fallback")
    metrics = [
        {"name": "midplane_run_total", "kind": "counter", "unit": "count", "value": 1, "labels": dict(base)},
        {
            "name": "midplane_run_latency_ms",
            "kind": "histogram",
            "unit": "ms",
            "value": latency_ms,
            "labels": dict(base),
        },
    ]
    for span in spans:
        node = span["attributes"].get("node")
        if not isinstance(node, str):
            continue
        metrics.append(
            {
                "name": "midplane_node_latency_ms",
                "kind": "histogram",
                "unit": "ms",
                "value": span["latency_ms"],
                "labels": _labels(source=source, role=role, outcome=str(span["attributes"].get("outcome")), node=node),
            }
        )
    metrics.extend(
        [
            {
                "name": "midplane_tool_call_total",
                "kind": "counter",
                "unit": "count",
                "value": sum(1 for span in spans if span["name"] == "midplane.tool_call"),
                "labels": dict(identity_labels),
            },
            {
                "name": "midplane_model_call_total",
                "kind": "counter",
                "unit": "count",
                "value": model_spans,
                "labels": dict(identity_labels),
            },
            {
                "name": "midplane_tokens_total",
                "kind": "counter",
                "unit": "tokens",
                "value": input_tokens,
                "labels": _labels(source=source, role=role, direction="input"),
            },
            {
                "name": "midplane_tokens_total",
                "kind": "counter",
                "unit": "tokens",
                "value": output_tokens,
                "labels": _labels(source=source, role=role, direction="output"),
            },
            {
                "name": "midplane_tokens_total",
                "kind": "counter",
                "unit": "tokens",
                "value": cached_tokens,
                "labels": _labels(source=source, role=role, direction="cached"),
            },
            {
                "name": "midplane_error_total",
                "kind": "counter",
                "unit": "count",
                "value": error_count,
                "labels": dict(base),
            },
            {
                "name": "midplane_tool_error_total",
                "kind": "counter",
                "unit": "count",
                "value": tool_errors,
                "labels": dict(identity_labels),
            },
            {
                "name": "midplane_escalation_total",
                "kind": "counter",
                "unit": "count",
                "value": escalations,
                "labels": dict(identity_labels),
            },
            {
                "name": "midplane_quality_score",
                "kind": "histogram",
                "unit": "score",
                "value": quality,
                "labels": dict(base),
            },
            {
                "name": "midplane_run_cost",
                "kind": "histogram",
                "unit": "usd",
                "value": cost_usd,
                "labels": dict(base),
            },
        ]
    )
    trace_nodes = [str(span["attributes"]["node"]) for span in spans if "node" in span["attributes"]]
    record = {
        "record": "run_metrics",
        "version": "v0",
        "run_id": run_id,
        "thread_id": thread_id,
        "source": source,
        "role": role,
        "outcome": outcome,
        "latency_ms": latency_ms,
        "tool_call_count": sum(1 for span in spans if span["name"] == "midplane.tool_call"),
        "error_count": error_count,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
        "cost_usd": cost_usd,
        "approver_roles": approver_roles,
        "spans": spans,
        "metrics": metrics,
        "episode": {
            "run_id": run_id,
            "latency_ms": latency_ms,
            "outcome": outcome,
            "quality_score": quality,
            "cost_usd": cost_usd,
            "trace_nodes": trace_nodes,
        },
    }
    _leak_scan(record, "$")
    return record


def record_run(payload: Mapping, *, env: Mapping[str, str] | None = None) -> dict | None:
    """Store one record when the flag is on. Off returns None and stores nothing."""

    if not observability_enabled_from_env(env):
        return None
    record = build_run_metrics(payload)
    validate_run_metrics(record)
    recorder().add(record)
    return record


def observe_completed_run(
    *,
    run_id: str,
    thread_id: str,
    source: str,
    role: str,
    outcome: str,
    latency_ms: int,
    quality_score: object,
    cost: Mapping,
    trace: list,
    model_choices: list,
    tool_calls: list,
    approvals: list | None = None,
    env: Mapping[str, str] | None = None,
) -> dict | None:
    """Hook for ``episode_writer``. Off returns before the payload is built."""

    if not observability_enabled_from_env(env):
        return None
    payload = {
        "run_id": run_id,
        "thread_id": thread_id,
        "source": source,
        "role": role,
        "outcome": outcome,
        "latency_ms": latency_ms,
        "quality_score": quality_score,
        "cost": dict(cost),
        "cost_usd": cost.get("cost_usd") if isinstance(cost, Mapping) else None,
        "trace": trace,
        "model_choices": model_choices,
        "tool_calls": tool_calls,
        "approvals": list(approvals or []),
    }
    return record_run(payload, env=env)
