"""Episode retention planning and pre-export redaction v0.

The contract is docs/architecture/episode-retention-redaction-v0.md.
MIDPLANE_RETENTION_REDACTION defaults off. Retention planning is dry-run only
and never deletes or mutates a database row. The sanitizer is pure and
fail-closed. It does not enable training exports and does not replace or
bypass the legal sign-off gate. PLACEHOLDER windows are not guessed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, Sequence

import yaml

SCHEMA_VERSION = "retention-policy/v0"
PLACEHOLDER = "PLACEHOLDER"
POLICY_VERSION_DEFAULT = "retention-redaction-v0"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
SOURCES = ("dev_guild", "trading", "app", "clearance")
RECORD_KINDS = ("checkpoint", "episode")
WINDOW_FIELDS = ("keep_days", "archive_after_days", "purge_after_days")
CLEARANCE_ALLOWLIST = (
    "run_id",
    "source",
    "created_at",
    "outcome",
    "quality_score",
    "score_version",
    "latency_ms",
    "cost",
    "step_digests",
    "desk_ids",
    "gate_states",
    "approval_outcomes",
)
DEFAULT_CONSENT_DESKS = frozenset(
    {"cleanup", "deepswap", "did", "eleven", "kling", "otter", "runway", "sadtalker"}
)
DEFAULT_BIOMETRIC_TERMS = frozenset(
    {"biometric", "face", "faces", "likeness", "recording", "recordings", "voice", "voices"}
)
_SECRET_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "password",
        "private_key",
        "secret",
        "session_id",
        "session_token",
        "set_cookie",
        "token",
        "access_token",
        "refresh_token",
        "auth_header",
    }
)
_TOP_LEVEL = frozenset(
    {"schema_version", "policy_version", "dry_run", "fail_closed", "sources", "redaction"}
)
_SOURCE_KEYS = frozenset({"checkpoint", "episode"})
_WINDOW_KEYS = frozenset(WINDOW_FIELDS)
_REDACTION_KEYS = frozenset(
    {"fail_closed", "clearance_allowlist", "consent_desks", "biometric_terms"}
)
_ROLE_TOKEN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PHONE = re.compile(
    r"(?<!\d)(?:\+?1[-.\s]?)?(?:\(?\d{3}\)?[-.\s]?)\d{3}[-.\s]?\d{4}(?!\d)"
)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+=/]+")
_AUTH_HEADER = re.compile(r"(?i)\bauthorization\s*[:=]\s*\S+")
_COOKIE = re.compile(r"(?i)\b(?:set-)?cookie\s*[:=]\s*[^\s;,]+")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_API_KEY = re.compile(
    r"\b(?:sk-|rk-|AKIA)[A-Za-z0-9_\-]{8,}\b|\bghp_[A-Za-z0-9]{20,}\b|\bxox[baprs]-[A-Za-z0-9-]{10,}\b"
)
_SESSION = re.compile(
    r"(?i)\b(?:session[_-]?token|session[_-]?id)\s*[:=]\s*\S+"
)
_ASSIGNED_SECRET = re.compile(
    r"(?i)\b(?:api[_-]?key|secret|password|private[_-]?key)\s*[:=]\s*\S+"
)

_PATTERN_ORDER = (
    ("private_key", _PRIVATE_KEY),
    ("bearer_token", _BEARER),
    ("auth_header", _AUTH_HEADER),
    ("cookie", _COOKIE),
    ("session_token", _SESSION),
    ("api_key", _API_KEY),
    ("secret", _ASSIGNED_SECRET),
    ("email", _EMAIL),
    ("ssn", _SSN),
    ("phone", _PHONE),
)


class RetentionPolicyError(ValueError):
    """The retention policy failed validation, or a planner input is unusable."""


@dataclass(frozen=True)
class RecordWindows:
    keep_days: int | str
    archive_after_days: int | str
    purge_after_days: int | str

    @property
    def confirmed(self) -> bool:
        return all(isinstance(getattr(self, name), int) for name in WINDOW_FIELDS)


@dataclass(frozen=True)
class SourcePolicy:
    checkpoint: RecordWindows
    episode: RecordWindows

    def windows_for(self, kind: str) -> RecordWindows:
        if kind == "checkpoint":
            return self.checkpoint
        if kind == "episode":
            return self.episode
        raise RetentionPolicyError(f"unknown record kind {kind}")


@dataclass(frozen=True)
class RedactionPolicy:
    fail_closed: bool
    clearance_allowlist: tuple[str, ...]
    consent_desks: frozenset[str]
    biometric_terms: frozenset[str]


@dataclass(frozen=True)
class RetentionPolicy:
    schema_version: str
    policy_version: str
    dry_run: bool
    fail_closed: bool
    sources: Mapping[str, SourcePolicy]
    redaction: RedactionPolicy


@dataclass(frozen=True)
class RetentionPlan:
    dry_run: bool
    policy_version: str
    keep: tuple[dict, ...]
    archive_eligible: tuple[dict, ...]
    purge_eligible: tuple[dict, ...]
    legal_hold: tuple[dict, ...]

    def to_dict(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "policy_version": self.policy_version,
            "keep": [dict(item) for item in self.keep],
            "archive_eligible": [dict(item) for item in self.archive_eligible],
            "purge_eligible": [dict(item) for item in self.purge_eligible],
            "legal_hold": [dict(item) for item in self.legal_hold],
        }


@dataclass(frozen=True)
class RedactionReport:
    policy_version: str
    fields_stripped: tuple[str, ...]
    patterns_redacted: Mapping[str, int]
    blocked_reasons: tuple[str, ...]
    input_sha256: str
    output_sha256: str

    def to_dict(self) -> dict:
        return {
            "policy_version": self.policy_version,
            "fields_stripped": list(self.fields_stripped),
            "patterns_redacted": dict(self.patterns_redacted),
            "blocked_reasons": list(self.blocked_reasons),
            "input_sha256": self.input_sha256,
            "output_sha256": self.output_sha256,
        }


@dataclass(frozen=True)
class SanitizeResult:
    sanitized: dict | None
    report: RedactionReport

    def to_dict(self) -> dict:
        return {"sanitized": self.sanitized, "report": self.report.to_dict()}


def retention_redaction_enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    """True only for MIDPLANE_RETENTION_REDACTION values 1, true, yes, or on.

    Comparison is case-insensitive after stripping. Missing and every other
    value leave the feature off.
    """

    source = os.environ if env is None else env
    raw = source.get("MIDPLANE_RETENTION_REDACTION", "")
    if raw is None:
        return False
    return str(raw).strip().lower() in _TRUTHY


def default_retention_policy_path() -> Path:
    return Path(__file__).resolve().parents[1] / "config" / "retention_policy.yaml"


def canonical_json(payload: object) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_canonical(payload: object) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def load_retention_policy(path: Path | str | None = None) -> RetentionPolicy:
    """Load and validate the retention policy. Default path is config/retention_policy.yaml."""

    source = Path(path) if path is not None else default_retention_policy_path()
    if not source.is_file():
        raise RetentionPolicyError(f"retention policy not found: {source}")
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise RetentionPolicyError(f"retention policy not readable: {source}") from exc
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RetentionPolicyError(f"retention policy is not valid YAML: {source}") from exc
    if not isinstance(document, Mapping):
        raise RetentionPolicyError("retention policy must be a mapping")
    return parse_retention_policy(document)


def parse_retention_policy(document: Mapping) -> RetentionPolicy:
    """Validate a retention-policy mapping. Does not read the filesystem."""

    if not isinstance(document, Mapping):
        raise RetentionPolicyError("retention policy must be a mapping")
    extra = set(document) - _TOP_LEVEL
    if extra:
        raise RetentionPolicyError(f"unknown retention policy fields: {sorted(extra)}")
    if document.get("schema_version") != SCHEMA_VERSION:
        raise RetentionPolicyError(f"schema_version must be {SCHEMA_VERSION}")
    policy_version = _token(document.get("policy_version"), "policy_version")
    dry_run = _bool(document.get("dry_run"), "dry_run")
    fail_closed = _bool(document.get("fail_closed"), "fail_closed")
    if dry_run is not True:
        raise RetentionPolicyError("dry_run must be true in v0")
    if fail_closed is not True:
        raise RetentionPolicyError("fail_closed must be true in v0")
    sources = _sources(document.get("sources"))
    redaction = _redaction(document.get("redaction"))
    return RetentionPolicy(
        schema_version=SCHEMA_VERSION,
        policy_version=policy_version,
        dry_run=True,
        fail_closed=True,
        sources=MappingProxyType(sources),
        redaction=redaction,
    )


def plan_retention(
    records: Sequence[Mapping],
    *,
    policy: RetentionPolicy | None = None,
    now: str | datetime | None = None,
) -> RetentionPlan:
    """Classify records into a dry-run RetentionPlan. Never mutates storage."""

    loaded = policy if policy is not None else load_retention_policy()
    if not isinstance(loaded, RetentionPolicy):
        raise RetentionPolicyError("policy must be a RetentionPolicy")
    if loaded.dry_run is not True:
        raise RetentionPolicyError("v0 retention planning is dry-run only")
    clock = _parse_timestamp(now) if now is not None else datetime.now(timezone.utc)
    if clock is None:
        raise RetentionPolicyError("now must be a UTC timestamp")
    buckets: dict[str, list[dict]] = {
        "keep": [],
        "archive_eligible": [],
        "purge_eligible": [],
        "legal_hold": [],
    }
    for record in records:
        classified = _classify_record(record, loaded, clock)
        buckets[classified["bucket"]].append(classified["item"])
    return RetentionPlan(
        dry_run=True,
        policy_version=loaded.policy_version,
        keep=tuple(buckets["keep"]),
        archive_eligible=tuple(buckets["archive_eligible"]),
        purge_eligible=tuple(buckets["purge_eligible"]),
        legal_hold=tuple(buckets["legal_hold"]),
    )


def strip_episode_for_export(
    episode: object,
    *,
    policy: RetentionPolicy | None = None,
) -> SanitizeResult:
    """Return a sanitized episode copy, or sanitized=None when fail-closed."""

    return EpisodeRedactor(policy).strip(episode)


class EpisodeRedactor:
    """Pure, deterministic, fail-closed pre-export sanitizer."""

    def __init__(self, policy: RetentionPolicy | None = None) -> None:
        self.policy = policy if policy is not None else load_retention_policy()
        if not isinstance(self.policy, RetentionPolicy):
            raise RetentionPolicyError("policy must be a RetentionPolicy")

    def strip(self, episode: object) -> SanitizeResult:
        payload = _episode_mapping(episode)
        input_hash = sha256_canonical(payload if payload is not None else episode)
        try:
            return self._strip(payload, input_hash)
        except Exception:
            report = RedactionReport(
                policy_version=self.policy.policy_version,
                fields_stripped=(),
                patterns_redacted=MappingProxyType({}),
                blocked_reasons=("sanitizer_error",),
                input_sha256=input_hash,
                output_sha256=sha256_canonical(None),
            )
            return SanitizeResult(sanitized=None, report=report)

    def _strip(self, payload: dict | None, input_hash: str) -> SanitizeResult:
        if payload is None or not _nonempty_str(payload.get("run_id")):
            return self._blocked(input_hash, ("invalid_episode",), ())
        if _touches_biometric_or_consent(payload, self.policy.redaction):
            return self._blocked(input_hash, ("consent_required",), ())

        counts: dict[str, int] = {}
        stripped: list[str] = []
        if _is_clearance_episode(payload):
            projected, dropped = _project_clearance(payload)
            stripped.extend(dropped)
            sanitized = _redact_value(projected, "", counts, stripped)
        else:
            sanitized = _redact_value(_copy_json(payload), "", counts, stripped)

        if not isinstance(sanitized, dict):
            return self._blocked(input_hash, ("sanitizer_error",), tuple(sorted(set(stripped))))

        report = RedactionReport(
            policy_version=self.policy.policy_version,
            fields_stripped=tuple(sorted(set(stripped))),
            patterns_redacted=MappingProxyType(dict(sorted(counts.items()))),
            blocked_reasons=(),
            input_sha256=input_hash,
            output_sha256=sha256_canonical(sanitized),
        )
        return SanitizeResult(sanitized=sanitized, report=report)

    def _blocked(
        self,
        input_hash: str,
        reasons: tuple[str, ...],
        fields_stripped: tuple[str, ...],
    ) -> SanitizeResult:
        report = RedactionReport(
            policy_version=self.policy.policy_version,
            fields_stripped=fields_stripped,
            patterns_redacted=MappingProxyType({}),
            blocked_reasons=tuple(sorted(reasons)),
            input_sha256=input_hash,
            output_sha256=sha256_canonical(None),
        )
        return SanitizeResult(sanitized=None, report=report)


def _classify_record(record: object, policy: RetentionPolicy, now: datetime) -> dict:
    if not isinstance(record, Mapping):
        item = {
            "kind": None,
            "source": None,
            "created_at": None,
            "reason": "fail_closed",
        }
        return {"bucket": "keep", "item": item}

    kind = record.get("kind")
    source = _record_source(record)
    created_raw = record.get("created_at")
    legal_hold = record.get("legal_hold") is True
    identity = _record_identity(record, kind if isinstance(kind, str) else None)
    item = {
        "kind": kind if isinstance(kind, str) else None,
        "source": source,
        "created_at": created_raw if isinstance(created_raw, str) else None,
        "reason": "fail_closed",
    }
    item.update(identity)

    if legal_hold:
        item["reason"] = "legal_hold"
        return {"bucket": "legal_hold", "item": item}

    if kind not in RECORD_KINDS or source not in SOURCES or not identity:
        item["reason"] = "fail_closed"
        return {"bucket": "keep", "item": item}

    created = _parse_timestamp(created_raw)
    if created is None:
        item["reason"] = "fail_closed"
        return {"bucket": "keep", "item": item}

    windows = policy.sources[source].windows_for(kind)
    if not windows.confirmed:
        item["reason"] = "window_unconfirmed"
        return {"bucket": "keep", "item": item}

    age_days = max(0, (now - created).days)
    keep_days = int(windows.keep_days)
    archive_after = int(windows.archive_after_days)
    purge_after = int(windows.purge_after_days)
    if age_days < keep_days:
        item["reason"] = "within_keep_window"
        return {"bucket": "keep", "item": item}
    if age_days >= purge_after:
        item["reason"] = "purge_window"
        return {"bucket": "purge_eligible", "item": item}
    if age_days >= archive_after:
        item["reason"] = "archive_window"
        return {"bucket": "archive_eligible", "item": item}
    item["reason"] = "within_keep_window"
    return {"bucket": "keep", "item": item}


def _record_source(record: Mapping) -> str | None:
    source = record.get("source")
    role = record.get("role") or record.get("task_type") or record.get("agent")
    if role == "clearance" or source == "clearance":
        return "clearance"
    if isinstance(source, str) and source in SOURCES:
        return source
    return source if isinstance(source, str) else None


def _record_identity(record: Mapping, kind: str | None) -> dict:
    if kind == "checkpoint":
        thread_id = record.get("thread_id")
        if _nonempty_str(thread_id):
            return {"thread_id": thread_id}
        return {}
    if kind == "episode":
        run_id = record.get("run_id")
        if _nonempty_str(run_id):
            return {"run_id": run_id}
        return {}
    return {}


def _episode_mapping(episode: object) -> dict | None:
    if isinstance(episode, Mapping):
        return _copy_json(dict(episode))
    if is_dataclass(episode) and not isinstance(episode, type):
        return _copy_json(asdict(episode))
    return None


def _copy_json(value: object) -> object:
    return json.loads(canonical_json(_jsonable(value)))


def _jsonable(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _is_clearance_episode(payload: Mapping) -> bool:
    if payload.get("source") == "clearance":
        return True
    if payload.get("task_type") == "clearance" or payload.get("role") == "clearance":
        return True
    inputs = payload.get("inputs")
    if isinstance(inputs, Mapping):
        if inputs.get("role") == "clearance" or inputs.get("agent") == "clearance":
            return True
        if inputs.get("task_type") == "clearance":
            return True
    plan = payload.get("plan")
    if isinstance(plan, Mapping) and (
        plan.get("agent") == "clearance" or plan.get("prompt_ref") == "clearance"
    ):
        return True
    outputs = payload.get("outputs")
    if isinstance(outputs, Mapping) and outputs.get("state_owner") == "clearance":
        return True
    return False


def _touches_biometric_or_consent(payload: Mapping, redaction: RedactionPolicy) -> bool:
    desks = redaction.consent_desks
    terms = redaction.biometric_terms
    for desk in _collect_desk_ids(payload):
        if desk in desks:
            return True
    return _contains_biometric_term(payload, terms)


def _collect_desk_ids(payload: Mapping) -> set[str]:
    found: set[str] = set()
    inputs = payload.get("inputs")
    if isinstance(inputs, Mapping):
        _add_ids(found, inputs.get("agent_ids"))
        _add_ids(found, inputs.get("desk_ids"))
    _add_ids(found, payload.get("desk_ids"))
    outputs = payload.get("outputs")
    if isinstance(outputs, Mapping):
        steps = outputs.get("steps")
        if isinstance(steps, list):
            for step in steps:
                if isinstance(step, Mapping) and isinstance(step.get("agent_id"), str):
                    found.add(step["agent_id"])
    trace = payload.get("trace")
    if isinstance(trace, list):
        for event in trace:
            if isinstance(event, Mapping) and isinstance(event.get("agent_id"), str):
                found.add(event["agent_id"])
    return found


def _add_ids(found: set[str], value: object) -> None:
    if isinstance(value, str) and value:
        found.add(value)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str) and item:
                found.add(item)


def _contains_biometric_term(value: object, terms: frozenset[str]) -> bool:
    if isinstance(value, str):
        lowered = value.lower()
        for term in terms:
            if re.search(rf"\b{re.escape(term)}\b", lowered):
                return True
        return False
    if isinstance(value, Mapping):
        return any(_contains_biometric_term(item, terms) for item in value.values()) or any(
            _contains_biometric_term(str(key), terms) for key in value
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_biometric_term(item, terms) for item in value)
    return False


def _project_clearance(payload: Mapping) -> tuple[dict, list[str]]:
    dropped = [
        key
        for key in sorted(payload)
        if key not in CLEARANCE_ALLOWLIST and key not in {"inputs", "plan", "outputs", "trace", "tool_calls", "model_choices"}
    ]
    for key in ("inputs", "plan", "tool_calls", "model_choices", "outputs", "trace"):
        if key in payload:
            dropped.append(key)
    projected = {
        "run_id": payload.get("run_id"),
        "source": payload.get("source"),
        "created_at": payload.get("created_at"),
        "outcome": payload.get("outcome"),
        "quality_score": payload.get("quality_score"),
        "score_version": payload.get("score_version"),
        "latency_ms": payload.get("latency_ms"),
        "cost": payload.get("cost") if isinstance(payload.get("cost"), Mapping) else {},
        "step_digests": _clearance_step_digests(payload),
        "desk_ids": sorted(_collect_desk_ids(payload)),
        "gate_states": _clearance_gate_states(payload),
        "approval_outcomes": _clearance_approval_outcomes(payload),
    }
    return projected, dropped


def _clearance_step_digests(payload: Mapping) -> list[str]:
    digests: list[str] = []
    seen: set[str] = set()

    def add(value: object) -> None:
        if isinstance(value, str) and _SHA256_HEX.fullmatch(value) and value not in seen:
            seen.add(value)
            digests.append(value)

    outputs = payload.get("outputs")
    if isinstance(outputs, Mapping):
        steps = outputs.get("steps")
        if isinstance(steps, list):
            for step in steps:
                if isinstance(step, Mapping):
                    add(step.get("handoff_digest"))
                    add(step.get("step_digest"))
        files = outputs.get("files")
        if isinstance(files, list):
            for item in files:
                if isinstance(item, Mapping):
                    add(item.get("content_digest"))
    trace = payload.get("trace")
    if isinstance(trace, list):
        for event in trace:
            if isinstance(event, Mapping):
                add(event.get("handoff_digest"))
                add(event.get("step_digest"))
    existing = payload.get("step_digests")
    if isinstance(existing, list):
        for item in existing:
            add(item)
    return digests


def _clearance_gate_states(payload: Mapping) -> dict:
    states: dict[str, object] = {}
    outputs = payload.get("outputs")
    if isinstance(outputs, Mapping):
        for key in ("gate_status", "proposed_state", "consent_mode"):
            if key in outputs and isinstance(outputs.get(key), (str, bool, int)):
                states[key] = outputs[key]
        steps = outputs.get("steps")
        if isinstance(steps, list):
            step_states = []
            for step in steps:
                if not isinstance(step, Mapping):
                    continue
                entry = {}
                if isinstance(step.get("agent_id"), str):
                    entry["desk_id"] = step["agent_id"]
                if isinstance(step.get("proposed_state"), str):
                    entry["proposed_state"] = step["proposed_state"]
                if isinstance(step.get("needs_consent"), bool):
                    entry["needs_consent"] = step["needs_consent"]
                if entry:
                    step_states.append(entry)
            if step_states:
                states["steps"] = step_states
    if isinstance(payload.get("gate_states"), Mapping):
        for key, value in payload["gate_states"].items():
            if key not in states:
                states[str(key)] = value
    return states


def _clearance_approval_outcomes(payload: Mapping) -> list[dict]:
    raw = payload.get("approval_outcomes")
    if raw is None and isinstance(payload.get("outputs"), Mapping):
        raw = payload["outputs"].get("approval_outcomes") or payload["outputs"].get("approvals")
    if not isinstance(raw, list):
        return []
    outcomes: list[dict] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        outcome = {
            "kind": item.get("kind") if isinstance(item.get("kind"), str) else None,
            "status": item.get("status") if isinstance(item.get("status"), str) else None,
            "decision": item.get("decision") if isinstance(item.get("decision"), str) else None,
            "approver": {"role": _approver_role(item.get("approver") or item.get("principal"))},
        }
        outcomes.append({key: value for key, value in outcome.items() if value is not None})
    return outcomes


def _approver_role(value: object) -> str:
    if isinstance(value, Mapping):
        role = value.get("role")
        if isinstance(role, str) and _ROLE_TOKEN.fullmatch(role):
            return role
        return "unknown"
    if isinstance(value, str) and _ROLE_TOKEN.fullmatch(value) and "@" not in value:
        return value
    return "unknown"


def _redact_value(
    value: object,
    path: str,
    counts: dict[str, int],
    stripped: list[str],
) -> object:
    if isinstance(value, Mapping):
        redacted: dict[str, object] = {}
        for key in sorted(value, key=lambda item: str(item)):
            key_text = str(key)
            child_path = f"{path}.{key_text}" if path else key_text
            if _is_secret_key(key_text):
                counts["secret_key"] = counts.get("secret_key", 0) + 1
                stripped.append(child_path)
                redacted[key_text] = "[REDACTED:secret_key]"
                continue
            redacted[key_text] = _redact_value(value[key], child_path, counts, stripped)
        return redacted
    if isinstance(value, list):
        return [
            _redact_value(item, f"{path}[{index}]", counts, stripped)
            for index, item in enumerate(value)
        ]
    if isinstance(value, str):
        return _redact_text(value, path, counts, stripped)
    return value


def _is_secret_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    return normalized in _SECRET_KEYS


def _redact_text(text: str, path: str, counts: dict[str, int], stripped: list[str]) -> str:
    redacted = text
    changed = False
    for label, pattern in _PATTERN_ORDER:
        matches = list(pattern.finditer(redacted))
        if not matches:
            continue
        counts[label] = counts.get(label, 0) + len(matches)
        redacted = pattern.sub(f"[REDACTED:{label}]", redacted)
        changed = True
    if changed and path:
        stripped.append(path)
    return redacted


def _sources(value: object) -> dict[str, SourcePolicy]:
    if not isinstance(value, Mapping):
        raise RetentionPolicyError("sources must be a mapping")
    extra = set(value) - set(SOURCES)
    if extra:
        raise RetentionPolicyError(f"unknown retention sources: {sorted(extra)}")
    missing = [name for name in SOURCES if name not in value]
    if missing:
        raise RetentionPolicyError("sources missing " + ", ".join(missing))
    parsed: dict[str, SourcePolicy] = {}
    for name in SOURCES:
        row = value[name]
        if not isinstance(row, Mapping):
            raise RetentionPolicyError(f"{name} source must be a mapping")
        unknown = set(row) - _SOURCE_KEYS
        if unknown:
            raise RetentionPolicyError(f"unknown {name} fields: {sorted(unknown)}")
        parsed[name] = SourcePolicy(
            checkpoint=_windows(row.get("checkpoint"), f"{name} checkpoint"),
            episode=_windows(row.get("episode"), f"{name} episode"),
        )
    return parsed


def _windows(value: object, label: str) -> RecordWindows:
    if not isinstance(value, Mapping):
        raise RetentionPolicyError(f"{label} must be a mapping")
    unknown = set(value) - _WINDOW_KEYS
    if unknown:
        raise RetentionPolicyError(f"unknown {label} fields: {sorted(unknown)}")
    missing = [name for name in WINDOW_FIELDS if name not in value]
    if missing:
        raise RetentionPolicyError(f"{label} missing " + ", ".join(missing))
    return RecordWindows(
        keep_days=_days_or_placeholder(value.get("keep_days"), f"{label} keep_days"),
        archive_after_days=_days_or_placeholder(
            value.get("archive_after_days"), f"{label} archive_after_days"
        ),
        purge_after_days=_days_or_placeholder(
            value.get("purge_after_days"), f"{label} purge_after_days"
        ),
    )


def _redaction(value: object) -> RedactionPolicy:
    if not isinstance(value, Mapping):
        raise RetentionPolicyError("redaction must be a mapping")
    unknown = set(value) - _REDACTION_KEYS
    if unknown:
        raise RetentionPolicyError(f"unknown redaction fields: {sorted(unknown)}")
    fail_closed = _bool(value.get("fail_closed"), "redaction fail_closed")
    if fail_closed is not True:
        raise RetentionPolicyError("redaction fail_closed must be true in v0")
    allowlist = _string_list(value.get("clearance_allowlist"), "clearance_allowlist")
    if tuple(allowlist) != CLEARANCE_ALLOWLIST:
        raise RetentionPolicyError("clearance_allowlist must match the v0 allowlist")
    desks = frozenset(_string_list(value.get("consent_desks"), "consent_desks"))
    if not DEFAULT_CONSENT_DESKS.issubset(desks):
        raise RetentionPolicyError("consent_desks must include the v0 consent-gated desks")
    terms = frozenset(_string_list(value.get("biometric_terms"), "biometric_terms"))
    if not DEFAULT_BIOMETRIC_TERMS.issubset(terms):
        raise RetentionPolicyError("biometric_terms must include the v0 biometric terms")
    return RedactionPolicy(
        fail_closed=True,
        clearance_allowlist=tuple(allowlist),
        consent_desks=desks,
        biometric_terms=terms,
    )


def _days_or_placeholder(value: object, label: str) -> int | str:
    if isinstance(value, str) and value.strip() == PLACEHOLDER:
        return PLACEHOLDER
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RetentionPolicyError(f"{label} must be an int >= 0 or {PLACEHOLDER}")
    return value


def _string_list(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise RetentionPolicyError(f"{label} must be a non-empty list")
    seen: list[str] = []
    for item in value:
        token = _token(item, label)
        if token in seen:
            raise RetentionPolicyError(f"{label} has a duplicate {token}")
        seen.append(token)
    return seen


def _token(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise RetentionPolicyError(f"{label} must be a non-empty string")
    return value


def _bool(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise RetentionPolicyError(f"{label} must be a bool")
    return value


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _parse_timestamp(value: object) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
