"""JSON Schema documents derived from the live models."""

from __future__ import annotations

from midplane.integrations.clearance import CONSENT_DESK_ORDER, CONSENT_METHODS, CONSENT_MODALITIES
from midplane.integrations.rail import CONTRACT_VERSION, DATA_SCHEMA_URI, EVENT_TYPES, SEVERITIES
from midplane.retrieval.traces import DecisionTrace
from midplane.store import EPISODE_COLUMNS

_EPISODE_TYPES = {
    "run_id": "string",
    "source": "string",
    "inputs": "object",
    "plan": "object",
    "tool_calls": "array",
    "model_choices": "array",
    "outputs": "object",
    "cost": "object",
    "latency_ms": "integer",
    "outcome": "string",
    "quality_score": "number",
    "trace": "array",
    "score_version": "string",
    "created_at": "string",
}


def _object_schema(schema_id: str, title: str, properties: dict, required: list[str]) -> dict:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": schema_id,
        "title": title,
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
    }


def episode_record_schema() -> dict:
    properties = {
        name: {"type": _EPISODE_TYPES[name], "x-audience": "client"}
        for name in EPISODE_COLUMNS
    }
    properties["source"]["enum"] = ["dev_guild", "trading", "app"]
    properties["outcome"]["enum"] = ["success", "error", "not_executed"]
    return _object_schema(
        "https://schemas.midplane.local/episode-record/v0",
        "EpisodeRecord",
        properties,
        list(EPISODE_COLUMNS),
    )


def decision_trace_schema() -> dict:
    names = [field.name for field in DecisionTrace.__dataclass_fields__.values()]
    types = {
        "trace_id": "string",
        "agent": "string",
        "run_id": ["string", "null"],
        "episode_id": ["string", "null"],
        "decision_point": "string",
        "options": "array",
        "choice": "string",
        "rationale": "string",
        "outcome": "string",
        "outcome_score": ["number", "null"],
        "created_at": "string",
        "updated_at": "string",
    }
    properties = {}
    required = []
    for name in names:
        typ = types[name]
        nullable = isinstance(typ, list)
        properties[name] = {"type": typ, "x-audience": "internal"}
        if not nullable:
            required.append(name)
    properties["outcome"]["enum"] = ["success", "fail", "unknown"]
    return _object_schema(
        "https://schemas.midplane.local/decision-trace/v0",
        "DecisionTrace",
        properties,
        required,
    )


def ops_event_schema() -> dict:
    properties = {
        "specversion": {"type": "string", "const": "1.0"},
        "id": {"type": "string"},
        "type": {"type": "string", "enum": list(EVENT_TYPES), "x-enum-open": True},
        "source": {"type": "string"},
        "time": {"type": "string"},
        "severity": {"type": "string", "enum": list(SEVERITIES)},
        "subject": {"type": "string"},
        "data": {"type": "object"},
        "dataschema": {"type": "string", "const": DATA_SCHEMA_URI},
        "contractversion": {"type": "string", "const": CONTRACT_VERSION},
        "episodeid": {"type": "string"},
        "traceid": {"type": "string"},
    }
    required = [
        "specversion",
        "id",
        "type",
        "source",
        "time",
        "severity",
        "subject",
        "data",
        "dataschema",
        "contractversion",
    ]
    return _object_schema(
        DATA_SCHEMA_URI,
        "OpsEvent",
        properties,
        required,
    )


def consent_record_schema() -> dict:
    """Internal consent row. Training and export are const false."""

    properties = {
        "id": {"type": "string", "x-audience": "internal"},
        "subject_id": {"type": "string", "maxLength": 128, "x-audience": "internal"},
        "subject_role": {"type": "string", "x-audience": "internal"},
        "modality": {"type": "string", "enum": list(CONSENT_MODALITIES), "x-audience": "internal"},
        "allowed_desks": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string", "enum": list(CONSENT_DESK_ORDER)},
            "x-audience": "internal",
        },
        "allowed_uses": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string", "minLength": 1, "maxLength": 128},
            "x-audience": "internal",
        },
        "training_use": {"type": "boolean", "const": False, "x-audience": "internal"},
        "export_authorized": {"type": "boolean", "const": False, "x-audience": "internal"},
        "method": {"type": "string", "enum": list(CONSENT_METHODS), "x-audience": "internal"},
        "evidence_ref": {"type": "string", "maxLength": 256, "x-audience": "internal"},
        "evidence_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$", "x-audience": "internal"},
        "jurisdiction_hint": {"type": "string", "x-audience": "internal"},
        "consent_text_version": {"type": "string", "maxLength": 128, "x-audience": "internal"},
        "granted_at": {"type": "string", "x-audience": "internal"},
        "expires_at": {"type": ["string", "null"], "x-audience": "internal"},
        "revoked_at": {"type": ["string", "null"], "x-audience": "internal"},
        "supersedes_id": {"type": ["string", "null"], "x-audience": "internal"},
        "superseded_at": {"type": ["string", "null"], "x-audience": "internal"},
        "superseded_by_id": {"type": ["string", "null"], "x-audience": "internal"},
        "recorded_by_role": {"type": "string", "x-audience": "internal"},
        "created_at": {"type": "string", "x-audience": "internal"},
    }
    return _object_schema(
        "https://schemas.midplane.local/consent-record/v0",
        "ConsentRecord",
        properties,
        list(properties),
    )
