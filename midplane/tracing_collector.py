"""Tracing collector and span export v0.

The contract is docs/architecture/tracing-collector-v0.md.
MIDPLANE_TRACING_COLLECTOR_ENABLED defaults off and the sink defaults to
``none``. With the flag off, export writes no files and opens no sockets.
Collector failures never raise into the caller and never touch an episode
row. This module does not import the graph, decision traces, the exporter,
or the trading control path.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Mapping, Protocol, Sequence
from urllib.parse import urlparse

import yaml

CONTRACT_VERSION = "tracing-collector-v0"
DEFAULT_SERVICE_NAME = "dejavu-midplane"
MAX_ATTRIBUTE_VALUE_LENGTH = 256
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSEY = frozenset({"", "0", "false", "no", "off"})
SINKS = ("none", "jsonl_file", "otlp_http")
DEFAULT_SPAN_NAMES = (
    "midplane.run",
    "midplane.node.supervisor",
    "midplane.node.router",
    "midplane.node.retrieve_context",
    "midplane.node.code_review",
    "midplane.node.schema_agent",
    "midplane.node.clearance",
    "midplane.node.episode_writer",
    "midplane.node.website",
    "midplane.model_call",
    "midplane.tool_call",
    "midplane.approval",
)
DEFAULT_ATTRIBUTE_KEYS = (
    "run_id",
    "episode_id",
    "thread_id",
    "source",
    "task_type",
    "role",
    "outcome",
    "node",
    "model_id",
    "tool_name",
    "approver_role",
    "latency_ms",
    "status",
    "status_code",
    "error_type",
    "score_version",
    "cost_usd",
    "contract_version",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
)
DEFAULT_FORBIDDEN_KEY_PATTERNS = (
    "prompt",
    "completion",
    "secret",
    "token",
    "password",
    "authorization",
    "api_key",
    "brief",
    "handoff",
    "face",
    "voice",
    "recording",
    "likeness",
    "pii",
    "email",
    "phone",
)
_CONFIG_KEYS = frozenset(
    {
        "contract_version",
        "enabled",
        "sink",
        "sample_rate",
        "max_spans_per_envelope",
        "timeout_seconds",
        "jsonl_path",
        "otlp_endpoint",
        "otlp_allow_insecure",
        "headers_env",
        "allowed_span_names",
        "allowed_attribute_keys",
        "forbidden_key_patterns",
    }
)
_TRACE_ID = re.compile(r"^[0-9a-f]{32}$")
_SPAN_ID = re.compile(r"^[0-9a-f]{16}$")
_OPAQUE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SECRET_VALUE = re.compile(
    r"(?i)(bearer\s+\S+|sk-[A-Za-z0-9]|api[_-]?key|password|authorization\s*:)"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<!\w)(?:\+\d[\d\-\s().]{7,}\d|\d{3}[\-\s().]+\d{3}[\-\s().]+\d{4})(?!\w)")
_LOCALHOST = frozenset({"localhost", "127.0.0.1", "::1"})
_STATUS_CODES = {"UNSET": 0, "OK": 1, "ERROR": 2}

Transport = Callable[..., object]


class TracingCollectorConfigError(ValueError):
    """The tracing collector config failed validation."""


class TracingCollectorError(ValueError):
    """A span or envelope broke the tracing collector contract."""


@dataclass(frozen=True)
class TracingCollectorConfig:
    contract_version: str
    enabled: bool
    sink: str
    sample_rate: float
    max_spans_per_envelope: int
    timeout_seconds: float
    jsonl_path: str | None
    otlp_endpoint: str | None
    otlp_allow_insecure: bool
    headers_env: Mapping[str, str]
    allowed_span_names: tuple[str, ...]
    allowed_attribute_keys: tuple[str, ...]
    forbidden_key_patterns: tuple[str, ...]


@dataclass(frozen=True)
class SpanRecord:
    name: str
    trace_id: str
    span_id: str
    start_time_unix_nano: int
    end_time_unix_nano: int
    parent_span_id: str | None = None
    attributes: Mapping[str, object] = field(default_factory=dict)
    status: str = "UNSET"

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _require_nonempty(self.name, "name"))
        object.__setattr__(self, "trace_id", _require_trace_id(self.trace_id))
        object.__setattr__(self, "span_id", _require_span_id(self.span_id, "span_id"))
        if self.parent_span_id is not None:
            object.__setattr__(
                self,
                "parent_span_id",
                _require_span_id(self.parent_span_id, "parent_span_id"),
            )
        start = _require_nonneg_int(self.start_time_unix_nano, "start_time_unix_nano")
        end = _require_nonneg_int(self.end_time_unix_nano, "end_time_unix_nano")
        if end < start:
            raise TracingCollectorError("end_time_unix_nano must be >= start_time_unix_nano")
        object.__setattr__(self, "start_time_unix_nano", start)
        object.__setattr__(self, "end_time_unix_nano", end)
        if not isinstance(self.attributes, Mapping):
            raise TracingCollectorError("attributes must be a mapping")
        object.__setattr__(self, "attributes", dict(self.attributes))
        status = str(self.status or "UNSET").strip().upper()
        if status not in _STATUS_CODES:
            raise TracingCollectorError("status must be UNSET, OK, or ERROR")
        object.__setattr__(self, "status", status)


@dataclass(frozen=True)
class RunTraceEnvelope:
    run_id: str
    spans: tuple[SpanRecord, ...]
    contract_version: str = CONTRACT_VERSION
    source: str | None = None

    def __post_init__(self) -> None:
        run_id = _require_nonempty(self.run_id, "run_id")
        if not _OPAQUE_ID.fullmatch(run_id):
            raise TracingCollectorError("run_id must be an opaque id")
        object.__setattr__(self, "run_id", run_id)
        spans = tuple(self.spans)
        for span in spans:
            if not isinstance(span, SpanRecord):
                raise TracingCollectorError("spans must be SpanRecord values")
        object.__setattr__(self, "spans", spans)
        object.__setattr__(
            self,
            "contract_version",
            _require_nonempty(self.contract_version, "contract_version"),
        )
        if self.source is not None:
            object.__setattr__(self, "source", _require_nonempty(self.source, "source"))


@dataclass(frozen=True)
class ExportResult:
    ok: bool
    exported: int = 0
    dropped: int = 0
    error: str | None = None
    sink: str = "none"
    skipped: bool = False


class SpanSink(Protocol):
    def export(self, envelope: RunTraceEnvelope) -> ExportResult:
        """Export one sanitized envelope. Implementations must not raise."""


class NullSink:
    def export(self, envelope: RunTraceEnvelope) -> ExportResult:
        return ExportResult(ok=True, exported=0, dropped=0, sink="none", skipped=True)


class JsonlFileSink:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def export(self, envelope: RunTraceEnvelope) -> ExportResult:
        try:
            record = envelope_to_json_record(envelope)
            line = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            return ExportResult(ok=True, exported=len(envelope.spans), sink="jsonl_file")
        except Exception as exc:
            return ExportResult(
                ok=False,
                exported=0,
                dropped=len(envelope.spans),
                error=f"{type(exc).__name__}: jsonl export failed",
                sink="jsonl_file",
            )


class OtlpHttpSink:
    def __init__(
        self,
        endpoint: str,
        *,
        timeout_seconds: float,
        allow_insecure: bool,
        headers_env: Mapping[str, str],
        env: Mapping[str, str] | None = None,
        transport: Transport | None = None,
        service_name: str = DEFAULT_SERVICE_NAME,
    ) -> None:
        self.endpoint = validate_otlp_endpoint(endpoint, allow_insecure=allow_insecure)
        self.timeout_seconds = float(timeout_seconds)
        self.allow_insecure = bool(allow_insecure)
        self.headers_env = dict(headers_env)
        self.env = env
        self.transport = transport or urllib_transport
        self.service_name = service_name

    def export(self, envelope: RunTraceEnvelope) -> ExportResult:
        try:
            payload = to_otlp_json_payload(envelope, service_name=self.service_name)
            body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            headers.update(resolve_otlp_headers(self.headers_env, env=self.env))
            status = _transport_status(
                self.transport(
                    self.endpoint,
                    body=body,
                    headers=headers,
                    timeout=self.timeout_seconds,
                )
            )
            if status < 200 or status >= 300:
                return ExportResult(
                    ok=False,
                    exported=0,
                    dropped=len(envelope.spans),
                    error=f"otlp export failed with HTTP {status}",
                    sink="otlp_http",
                )
            return ExportResult(ok=True, exported=len(envelope.spans), sink="otlp_http")
        except Exception as exc:
            return ExportResult(
                ok=False,
                exported=0,
                dropped=len(envelope.spans),
                error=f"{type(exc).__name__}: otlp export failed",
                sink="otlp_http",
            )


class TracingCollector:
    def __init__(
        self,
        config: TracingCollectorConfig,
        *,
        sink: SpanSink | None = None,
        transport: Transport | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.config = config
        self.env = env
        self.exported_count = 0
        self.dropped_count = 0
        self.error_count = 0
        self.sink = sink if sink is not None else build_sink(config, transport=transport, env=env)

    def export(self, envelope: RunTraceEnvelope) -> ExportResult:
        try:
            return self._export(envelope)
        except Exception as exc:
            self.error_count += 1
            return ExportResult(
                ok=False,
                exported=0,
                dropped=0,
                error=f"{type(exc).__name__}: collector export failed",
                sink=self.config.sink,
            )

    def _export(self, envelope: RunTraceEnvelope) -> ExportResult:
        if not self.config.enabled:
            return ExportResult(
                ok=True,
                exported=0,
                dropped=0,
                sink=self.config.sink,
                skipped=True,
            )
        if self.config.sink == "none":
            return ExportResult(ok=True, exported=0, dropped=0, sink="none", skipped=True)
        if not _sampled(envelope.run_id, self.config.sample_rate):
            dropped = len(envelope.spans)
            self.dropped_count += dropped
            return ExportResult(ok=True, exported=0, dropped=dropped, sink=self.config.sink, skipped=True)

        sanitized, dropped = sanitize_envelope(envelope, self.config)
        if len(sanitized.spans) > self.config.max_spans_per_envelope:
            extra = len(sanitized.spans) - self.config.max_spans_per_envelope
            sanitized = replace(
                sanitized,
                spans=sanitized.spans[: self.config.max_spans_per_envelope],
            )
            dropped += extra
        self.dropped_count += dropped
        if not sanitized.spans:
            return ExportResult(ok=True, exported=0, dropped=dropped, sink=self.config.sink)

        result = self.sink.export(sanitized)
        if result.ok:
            self.exported_count += result.exported
            self.dropped_count += result.dropped
            return ExportResult(
                ok=True,
                exported=result.exported,
                dropped=dropped + result.dropped,
                sink=result.sink,
            )
        self.error_count += 1
        self.dropped_count += result.dropped or len(sanitized.spans)
        return ExportResult(
            ok=False,
            exported=0,
            dropped=dropped + (result.dropped or len(sanitized.spans)),
            error=result.error,
            sink=result.sink,
        )


def default_config_path() -> Path:
    return Path(__file__).resolve().parents[1] / "config" / "tracing_collector.yaml"


def tracing_collector_enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    raw = source.get("MIDPLANE_TRACING_COLLECTOR_ENABLED")
    if raw is None:
        return False
    return raw.strip().lower() in _TRUTHY


def load_tracing_collector_config(
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> TracingCollectorConfig:
    config_path = Path(path) if path is not None else default_config_path()
    try:
        document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise TracingCollectorConfigError(f"unable to read tracing collector config: {exc}") from exc
    except yaml.YAMLError as exc:
        raise TracingCollectorConfigError(f"invalid tracing collector YAML: {exc}") from exc
    if not isinstance(document, dict):
        raise TracingCollectorConfigError("tracing collector config must be a mapping")
    unknown = sorted(set(document) - _CONFIG_KEYS)
    if unknown:
        raise TracingCollectorConfigError("unknown config keys: " + ", ".join(unknown))

    source = os.environ if env is None else env
    enabled = _as_bool(document.get("enabled", False), "enabled")
    flag = source.get("MIDPLANE_TRACING_COLLECTOR_ENABLED")
    if flag is not None and str(flag).strip() != "":
        enabled = str(flag).strip().lower() in _TRUTHY

    sink = str(document.get("sink", "none") or "none").strip()
    env_sink = source.get("MIDPLANE_TRACING_SINK")
    if env_sink is not None and str(env_sink).strip() != "":
        sink = str(env_sink).strip()
    if sink not in SINKS:
        raise TracingCollectorConfigError(
            f"invalid sink {sink!r}; expected one of {', '.join(SINKS)}"
        )

    jsonl_path = _optional_str(document.get("jsonl_path"), "jsonl_path")
    env_jsonl = source.get("MIDPLANE_TRACING_JSONL_PATH")
    if env_jsonl is not None and str(env_jsonl).strip() != "":
        jsonl_path = str(env_jsonl).strip()

    otlp_endpoint = _optional_str(document.get("otlp_endpoint"), "otlp_endpoint")
    env_endpoint = source.get("MIDPLANE_OTLP_ENDPOINT")
    if env_endpoint is not None and str(env_endpoint).strip() != "":
        otlp_endpoint = str(env_endpoint).strip()

    allow_insecure = _as_bool(document.get("otlp_allow_insecure", False), "otlp_allow_insecure")
    env_insecure = source.get("MIDPLANE_OTLP_ALLOW_INSECURE")
    if env_insecure is not None and str(env_insecure).strip() != "":
        allow_insecure = str(env_insecure).strip().lower() in _TRUTHY

    headers_env = _headers_env(document.get("headers_env", {}))
    allowed_span_names = _string_tuple(
        document.get("allowed_span_names", DEFAULT_SPAN_NAMES),
        "allowed_span_names",
    )
    allowed_attribute_keys = _string_tuple(
        document.get("allowed_attribute_keys", DEFAULT_ATTRIBUTE_KEYS),
        "allowed_attribute_keys",
    )
    forbidden_key_patterns = _string_tuple(
        document.get("forbidden_key_patterns", DEFAULT_FORBIDDEN_KEY_PATTERNS),
        "forbidden_key_patterns",
    )
    missing_forbidden = [
        pattern for pattern in DEFAULT_FORBIDDEN_KEY_PATTERNS if pattern not in forbidden_key_patterns
    ]
    if missing_forbidden:
        raise TracingCollectorConfigError(
            "forbidden_key_patterns must include " + ", ".join(missing_forbidden)
        )

    contract_version = str(document.get("contract_version", "")).strip()
    if contract_version != CONTRACT_VERSION:
        raise TracingCollectorConfigError(f"contract_version must be {CONTRACT_VERSION}")

    sample_rate = _as_float(document.get("sample_rate", 1.0), "sample_rate")
    if sample_rate < 0.0 or sample_rate > 1.0:
        raise TracingCollectorConfigError("sample_rate must be in [0, 1]")
    max_spans = _as_int(document.get("max_spans_per_envelope", 256), "max_spans_per_envelope")
    if max_spans < 1:
        raise TracingCollectorConfigError("max_spans_per_envelope must be >= 1")
    timeout_seconds = _as_float(document.get("timeout_seconds", 2.0), "timeout_seconds")
    if timeout_seconds <= 0.0 or timeout_seconds > 30.0:
        raise TracingCollectorConfigError("timeout_seconds must be in (0, 30]")

    if otlp_endpoint is not None:
        validate_otlp_endpoint(otlp_endpoint, allow_insecure=allow_insecure)

    if enabled and sink == "jsonl_file" and not jsonl_path:
        raise TracingCollectorConfigError("jsonl_path is required when sink is jsonl_file")
    if enabled and sink == "otlp_http" and not otlp_endpoint:
        raise TracingCollectorConfigError("otlp_endpoint is required when sink is otlp_http")

    return TracingCollectorConfig(
        contract_version=contract_version,
        enabled=enabled,
        sink=sink,
        sample_rate=sample_rate,
        max_spans_per_envelope=max_spans,
        timeout_seconds=timeout_seconds,
        jsonl_path=jsonl_path,
        otlp_endpoint=otlp_endpoint,
        otlp_allow_insecure=allow_insecure,
        headers_env=headers_env,
        allowed_span_names=allowed_span_names,
        allowed_attribute_keys=allowed_attribute_keys,
        forbidden_key_patterns=forbidden_key_patterns,
    )


def build_sink(
    config: TracingCollectorConfig,
    *,
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
) -> SpanSink:
    if not config.enabled or config.sink == "none":
        return NullSink()
    if config.sink == "jsonl_file":
        if not config.jsonl_path:
            return NullSink()
        return JsonlFileSink(config.jsonl_path)
    if config.sink == "otlp_http":
        if not config.otlp_endpoint:
            return NullSink()
        return OtlpHttpSink(
            config.otlp_endpoint,
            timeout_seconds=config.timeout_seconds,
            allow_insecure=config.otlp_allow_insecure,
            headers_env=config.headers_env,
            env=env,
            transport=transport,
        )
    return NullSink()


def sanitize_attributes(
    attrs: Mapping[str, object] | None,
    config: TracingCollectorConfig,
) -> dict[str, object]:
    if not attrs:
        return {}
    allowed = set(config.allowed_attribute_keys)
    cleaned: dict[str, object] = {}
    for raw_key, raw_value in attrs.items():
        key = str(raw_key)
        if _key_forbidden(key, config.forbidden_key_patterns):
            continue
        if key not in allowed:
            continue
        value = _sanitize_value(raw_value)
        if value is None:
            continue
        cleaned[key] = value
    return cleaned


def sanitize_envelope(
    envelope: RunTraceEnvelope,
    config: TracingCollectorConfig,
) -> tuple[RunTraceEnvelope, int]:
    allowed_names = set(config.allowed_span_names)
    kept: list[SpanRecord] = []
    dropped = 0
    for span in envelope.spans:
        if span.name not in allowed_names:
            dropped += 1
            continue
        kept.append(replace(span, attributes=sanitize_attributes(span.attributes, config)))
    sanitized = replace(
        envelope,
        spans=tuple(kept),
        contract_version=config.contract_version,
    )
    return sanitized, dropped


def envelope_to_json_record(envelope: RunTraceEnvelope) -> dict[str, object]:
    return {
        "contract_version": envelope.contract_version,
        "run_id": envelope.run_id,
        "source": envelope.source,
        "spans": [
            {
                "name": span.name,
                "trace_id": span.trace_id,
                "span_id": span.span_id,
                "parent_span_id": span.parent_span_id,
                "start_time_unix_nano": span.start_time_unix_nano,
                "end_time_unix_nano": span.end_time_unix_nano,
                "status": span.status,
                "attributes": dict(span.attributes),
            }
            for span in envelope.spans
        ],
    }


def to_otlp_json_payload(
    envelope: RunTraceEnvelope,
    service_name: str = DEFAULT_SERVICE_NAME,
) -> dict[str, object]:
    spans = []
    for span in envelope.spans:
        item: dict[str, object] = {
            "traceId": span.trace_id,
            "spanId": span.span_id,
            "name": span.name,
            "kind": 1,
            "startTimeUnixNano": str(span.start_time_unix_nano),
            "endTimeUnixNano": str(span.end_time_unix_nano),
            "attributes": [_otlp_attribute(key, value) for key, value in span.attributes.items()],
            "status": {"code": _STATUS_CODES[span.status]},
        }
        if span.parent_span_id:
            item["parentSpanId"] = span.parent_span_id
        spans.append(item)
    resource_attrs = [
        {"key": "service.name", "value": {"stringValue": service_name}},
        {"key": "midplane.contract_version", "value": {"stringValue": envelope.contract_version}},
        {"key": "midplane.run_id", "value": {"stringValue": envelope.run_id}},
    ]
    if envelope.source:
        resource_attrs.append({"key": "midplane.source", "value": {"stringValue": envelope.source}})
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": resource_attrs},
                "scopeSpans": [
                    {
                        "scope": {
                            "name": "dejavu.midplane.tracing",
                            "version": envelope.contract_version,
                        },
                        "spans": spans,
                    }
                ],
            }
        ]
    }


def validate_otlp_endpoint(endpoint: str, *, allow_insecure: bool) -> str:
    parsed = urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise TracingCollectorConfigError("otlp_endpoint must be an http(s) URL")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host not in _LOCALHOST and not allow_insecure:
        raise TracingCollectorConfigError(
            "non-localhost otlp_endpoint must use https unless MIDPLANE_OTLP_ALLOW_INSECURE=1"
        )
    path = parsed.path or ""
    if path in {"", "/"}:
        endpoint = endpoint.rstrip("/") + "/v1/traces"
    elif not path.rstrip("/").endswith("/v1/traces"):
        endpoint = endpoint.rstrip("/") + "/v1/traces"
    return endpoint


def resolve_otlp_headers(
    headers_env: Mapping[str, str],
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    source = os.environ if env is None else env
    resolved: dict[str, str] = {}
    for header_name, env_name in headers_env.items():
        value = source.get(env_name)
        if value is None or str(value) == "":
            continue
        resolved[str(header_name)] = str(value)
    return resolved


def urllib_transport(
    url: str,
    *,
    body: bytes,
    headers: Mapping[str, str],
    timeout: float,
) -> int:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def _transport_status(result: object) -> int:
    if isinstance(result, bool):
        raise TracingCollectorError("transport returned a boolean")
    if isinstance(result, int):
        return result
    if isinstance(result, tuple) and result:
        return int(result[0])
    status = getattr(result, "status_code", None)
    if status is None:
        status = getattr(result, "status", None)
    if status is None:
        raise TracingCollectorError("transport returned no status")
    return int(status)


def _otlp_attribute(key: str, value: object) -> dict[str, object]:
    if isinstance(value, bool):
        encoded: dict[str, object] = {"boolValue": value}
    elif isinstance(value, int):
        encoded = {"intValue": str(value)}
    elif isinstance(value, float):
        encoded = {"doubleValue": value}
    else:
        encoded = {"stringValue": str(value)}
    return {"key": key, "value": encoded}


def _sampled(run_id: str, sample_rate: float) -> bool:
    if sample_rate >= 1.0:
        return True
    if sample_rate <= 0.0:
        return False
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    bucket = int(digest[:8], 16) / 0xFFFFFFFF
    return bucket < sample_rate


def _key_forbidden(key: str, patterns: Sequence[str]) -> bool:
    lowered = key.lower()
    return any(pattern.lower() in lowered for pattern in patterns)


def _sanitize_value(value: object) -> object | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        if value != value or value in {float("inf"), float("-inf")}:
            return None
        return value
    text = str(value)
    if len(text) > MAX_ATTRIBUTE_VALUE_LENGTH:
        return None
    if _SECRET_VALUE.search(text) or _EMAIL.search(text) or _PHONE.search(text):
        return None
    return text if not isinstance(value, str) else value


def _headers_env(value: object) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TracingCollectorConfigError("headers_env must be a mapping")
    resolved: dict[str, str] = {}
    for raw_key, raw_value in value.items():
        header = str(raw_key).strip()
        env_name = str(raw_value).strip()
        if not header or not env_name:
            raise TracingCollectorConfigError("headers_env entries must be non-empty")
        if _SECRET_VALUE.search(env_name) or " " in env_name or env_name.lower().startswith("bearer"):
            raise TracingCollectorConfigError(
                "headers_env values must be environment variable names, not secrets"
            )
        resolved[header] = env_name
    return resolved


def _string_tuple(value: object, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not value:
        raise TracingCollectorConfigError(f"{field_name} must be a non-empty list")
    items: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = str(item).strip()
        if not text:
            raise TracingCollectorConfigError(f"{field_name} entries must be non-empty")
        if text in seen:
            raise TracingCollectorConfigError(f"{field_name} entries must be unique")
        seen.add(text)
        items.append(text)
    return tuple(items)


def _optional_str(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TracingCollectorConfigError(f"{field_name} must be a string or null")
    text = value.strip()
    return text or None


def _as_bool(value: object, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    raise TracingCollectorConfigError(f"{field_name} must be a boolean")


def _as_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TracingCollectorConfigError(f"{field_name} must be an integer")
    return value


def _as_float(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TracingCollectorConfigError(f"{field_name} must be a number")
    return float(value)


def _require_nonempty(value: object, field_name: str) -> str:
    text = str(value).strip() if value is not None else ""
    if not text:
        raise TracingCollectorError(f"{field_name} must be a non-empty string")
    return text


def _require_trace_id(value: object) -> str:
    text = str(value).strip().lower()
    if not _TRACE_ID.fullmatch(text):
        raise TracingCollectorError("trace_id must be 32 lowercase hex characters")
    return text


def _require_span_id(value: object, field_name: str) -> str:
    text = str(value).strip().lower()
    if not _SPAN_ID.fullmatch(text):
        raise TracingCollectorError(f"{field_name} must be 16 lowercase hex characters")
    return text


def _require_nonneg_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TracingCollectorError(f"{field_name} must be a non-negative integer")
    return value
