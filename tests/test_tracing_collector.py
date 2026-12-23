"""Tracing collector and span export contract v0."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from midplane.tracing_collector import (
    CONTRACT_VERSION,
    ExportResult,
    JsonlFileSink,
    NullSink,
    OtlpHttpSink,
    RunTraceEnvelope,
    SpanRecord,
    TracingCollector,
    TracingCollectorConfigError,
    TracingCollectorError,
    load_tracing_collector_config,
    sanitize_attributes,
    sanitize_envelope,
    to_otlp_json_payload,
)

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "tracing_collector.yaml"
SPEC_PATH = ROOT / "docs" / "architecture" / "tracing-collector-v0.md"
MODULE_PATH = ROOT / "midplane" / "tracing_collector.py"

TRACE_ID = "a" * 32
SPAN_ID = "b" * 16
PARENT_ID = "c" * 16
SECRET = "sk-live-secret-token-value"
AUTH_HEADER = "Bearer super-secret-otlp-token"


def _span(**overrides) -> SpanRecord:
    payload = {
        "name": "midplane.run",
        "trace_id": TRACE_ID,
        "span_id": SPAN_ID,
        "parent_span_id": None,
        "start_time_unix_nano": 1_000,
        "end_time_unix_nano": 2_000,
        "attributes": {
            "run_id": "run-trace-1",
            "source": "dev_guild",
            "outcome": "success",
            "latency_ms": 12,
        },
        "status": "OK",
    }
    payload.update(overrides)
    return SpanRecord(**payload)


def _envelope(**overrides) -> RunTraceEnvelope:
    payload = {
        "run_id": "run-trace-1",
        "spans": (_span(),),
        "source": "dev_guild",
    }
    payload.update(overrides)
    return RunTraceEnvelope(**payload)


def _enabled_config(tmp_path: Path, **overrides):
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    document["enabled"] = True
    document.update(overrides)
    path = tmp_path / "tracing_collector.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    env = {
        "MIDPLANE_TRACING_COLLECTOR_ENABLED": "on",
        "MIDPLANE_TRACING_SINK": document["sink"],
    }
    if document.get("jsonl_path"):
        env["MIDPLANE_TRACING_JSONL_PATH"] = str(document["jsonl_path"])
    if document.get("otlp_endpoint"):
        env["MIDPLANE_OTLP_ENDPOINT"] = str(document["otlp_endpoint"])
    if document.get("otlp_allow_insecure"):
        env["MIDPLANE_OTLP_ALLOW_INSECURE"] = "1"
    return load_tracing_collector_config(path, env=env)


class FakeTransport:
    def __init__(self, status: int = 200, error: Exception | None = None) -> None:
        self.status = status
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, url, *, body, headers, timeout):
        self.calls.append(
            {"url": url, "body": body, "headers": dict(headers), "timeout": timeout}
        )
        if self.error is not None:
            raise self.error
        return self.status


def test_checked_in_config_loads_disabled_with_no_secrets():
    raw = CONFIG_PATH.read_text(encoding="utf-8")
    document = yaml.safe_load(raw)
    config = load_tracing_collector_config(CONFIG_PATH, env={})

    assert document["contract_version"] == CONTRACT_VERSION
    assert document["enabled"] is False
    assert document["sink"] == "none"
    assert document["jsonl_path"] is None
    assert document["otlp_endpoint"] is None
    assert document["headers_env"] == {}
    assert config.enabled is False
    assert config.sink == "none"
    assert config.jsonl_path is None
    assert config.otlp_endpoint is None
    assert dict(config.headers_env) == {}
    lowered = raw.lower()
    for needle in ("sk-", "bearer ", "api_key:", "password:", "authorization:"):
        assert needle not in lowered
    spec = SPEC_PATH.read_text(encoding="utf-8")
    assert "Open Question #13" in spec
    assert "RECONCILE with `integration_guide.md`" in spec
    assert "MIDPLANE_TRACING_COLLECTOR_ENABLED" in spec


def test_module_does_not_import_graph_export_or_trading():
    source = MODULE_PATH.read_text(encoding="utf-8")
    for needle in (
        "midplane.graph",
        "midplane.export",
        "midplane.trading",
        "decision_traces",
        "midplane.retrieval.traces",
    ):
        assert needle not in source


@pytest.mark.parametrize("flag", [None, "", "off", "0", "false", "no", "maybe"])
def test_flag_off_values_are_noop(tmp_path, flag):
    jsonl_path = tmp_path / "spans.jsonl"
    transport = FakeTransport()
    env = {
        "MIDPLANE_TRACING_SINK": "jsonl_file",
        "MIDPLANE_TRACING_JSONL_PATH": str(jsonl_path),
        "MIDPLANE_OTLP_ENDPOINT": "https://collector.example:4318",
    }
    if flag is not None:
        env["MIDPLANE_TRACING_COLLECTOR_ENABLED"] = flag
    config = load_tracing_collector_config(CONFIG_PATH, env=env)
    collector = TracingCollector(config, transport=transport, env=env)
    result = collector.export(_envelope())

    assert config.enabled is False
    assert result.ok is True
    assert result.skipped is True
    assert result.exported == 0
    assert not jsonl_path.exists()
    assert transport.calls == []
    assert collector.exported_count == 0
    assert collector.error_count == 0


def test_flag_off_does_not_call_injected_sink(tmp_path):
    jsonl_path = tmp_path / "spans.jsonl"
    config = load_tracing_collector_config(CONFIG_PATH, env={})
    sink = JsonlFileSink(jsonl_path)
    collector = TracingCollector(config, sink=sink)
    result = collector.export(_envelope())
    assert result.skipped is True
    assert not jsonl_path.exists()


@pytest.mark.parametrize("flag", ["on", "1", "true", "yes", "TRUE"])
def test_flag_on_values_enable_export(tmp_path, flag):
    jsonl_path = tmp_path / "out.jsonl"
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    config = load_tracing_collector_config(
        path,
        env={
            "MIDPLANE_TRACING_COLLECTOR_ENABLED": flag,
            "MIDPLANE_TRACING_SINK": "jsonl_file",
            "MIDPLANE_TRACING_JSONL_PATH": str(jsonl_path),
        },
    )
    assert config.enabled is True
    collector = TracingCollector(config)
    result = collector.export(_envelope())
    assert result.ok is True
    assert result.exported == 1
    assert jsonl_path.is_file()


def test_invalid_sink_is_rejected_fail_closed(tmp_path):
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(TracingCollectorConfigError, match="invalid sink"):
        load_tracing_collector_config(
            path,
            env={"MIDPLANE_TRACING_SINK": "datadog"},
        )


def test_non_localhost_http_rejected_unless_insecure_allowed(tmp_path):
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    env = {
        "MIDPLANE_TRACING_SINK": "otlp_http",
        "MIDPLANE_OTLP_ENDPOINT": "http://collector.example:4318",
    }
    with pytest.raises(TracingCollectorConfigError, match="https"):
        load_tracing_collector_config(path, env=env)

    allowed = load_tracing_collector_config(
        path,
        env={**env, "MIDPLANE_OTLP_ALLOW_INSECURE": "1"},
    )
    assert allowed.otlp_allow_insecure is True
    assert allowed.otlp_endpoint == "http://collector.example:4318"


def test_localhost_http_otlp_endpoint_is_allowed(tmp_path):
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    config = load_tracing_collector_config(
        path,
        env={
            "MIDPLANE_TRACING_COLLECTOR_ENABLED": "on",
            "MIDPLANE_TRACING_SINK": "otlp_http",
            "MIDPLANE_OTLP_ENDPOINT": "http://127.0.0.1:4318",
        },
    )
    assert config.enabled is True
    assert config.otlp_endpoint == "http://127.0.0.1:4318"


def test_otlp_http_requires_endpoint_when_enabled(tmp_path):
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(TracingCollectorConfigError, match="otlp_endpoint"):
        load_tracing_collector_config(
            path,
            env={
                "MIDPLANE_TRACING_COLLECTOR_ENABLED": "on",
                "MIDPLANE_TRACING_SINK": "otlp_http",
            },
        )


def test_span_record_and_envelope_validate_ids():
    with pytest.raises(TracingCollectorError):
        _span(trace_id="not-hex")
    with pytest.raises(TracingCollectorError):
        _span(end_time_unix_nano=1)
    with pytest.raises(TracingCollectorError):
        RunTraceEnvelope(run_id="bad id", spans=(_span(),))


def test_sanitize_strips_disallowed_spans_and_sensitive_attributes():
    config = load_tracing_collector_config(CONFIG_PATH, env={})
    dirty = _span(
        attributes={
            "run_id": "run-trace-1",
            "prompt": "SECRET_PROMPT write the exploit",
            "completion": "SECRET_COMPLETION here is the answer",
            "api_key": SECRET,
            "authorization": AUTH_HEADER,
            "password": "hunter2",
            "brief": "CLEARANCE_BRIEF do the thing",
            "handoff": "CLEARANCE_HANDOFF payload",
            "face_embedding": "face-bytes",
            "voice_sample": "voice-bytes",
            "recording_url": "rec://clip",
            "likeness_id": "like-1",
            "email": "ada@example.com",
            "phone": "555-0100",
            "pii_name": "Ada Lovelace",
            "tool_args": {"path": "/etc/passwd"},
            "model_id": SECRET,
            "latency_ms": 9,
            "user_email": "ada@example.com",
        }
    )
    unknown = _span(name="midplane.node.unknown", span_id="d" * 16)
    envelope = _envelope(spans=(dirty, unknown))
    sanitized, dropped = sanitize_envelope(envelope, config)

    assert dropped == 1
    assert len(sanitized.spans) == 1
    attrs = dict(sanitized.spans[0].attributes)
    assert attrs["run_id"] == "run-trace-1"
    assert attrs["latency_ms"] == 9
    blob = json.dumps(attrs)
    for needle in (
        "SECRET_PROMPT",
        "SECRET_COMPLETION",
        SECRET,
        AUTH_HEADER,
        "hunter2",
        "CLEARANCE_BRIEF",
        "CLEARANCE_HANDOFF",
        "face-bytes",
        "voice-bytes",
        "ada@example.com",
        "Ada Lovelace",
        "/etc/passwd",
        "prompt",
        "brief",
        "handoff",
    ):
        assert needle not in blob
    assert "model_id" not in attrs


def test_sanitize_attributes_drops_secret_email_and_overlong_values():
    config = load_tracing_collector_config(CONFIG_PATH, env={})
    cleaned = sanitize_attributes(
        {
            "run_id": "run-trace-1",
            "model_id": "sk-abc123",
            "tool_name": "x" * 300,
            "error_type": "TimeoutError",
            "source": "dev_guild",
        },
        config,
    )
    assert cleaned == {
        "run_id": "run-trace-1",
        "error_type": "TimeoutError",
        "source": "dev_guild",
    }


def test_jsonl_sink_appends_deterministic_records(tmp_path):
    jsonl_path = tmp_path / "spans.jsonl"
    config = _enabled_config(tmp_path, sink="jsonl_file", jsonl_path=str(jsonl_path))
    collector = TracingCollector(config)
    first = collector.export(_envelope())
    second = collector.export(
        _envelope(
            spans=(
                _span(
                    name="midplane.node.router",
                    span_id="e" * 16,
                    parent_span_id=SPAN_ID,
                    attributes={"run_id": "run-trace-1", "node": "router", "latency_ms": 3},
                ),
            )
        )
    )
    lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    assert first.ok and second.ok
    assert len(lines) == 2
    records = [json.loads(line) for line in lines]
    assert records[0]["run_id"] == "run-trace-1"
    assert records[0]["spans"][0]["name"] == "midplane.run"
    assert records[1]["spans"][0]["name"] == "midplane.node.router"
    replay = json.dumps(records[0], sort_keys=True, separators=(",", ":"))
    assert lines[0] == replay
    assert collector.exported_count == 2


def test_otlp_payload_has_resource_spans_shape():
    payload = to_otlp_json_payload(_envelope(), service_name="dejavu-midplane")
    resource_spans = payload["resourceSpans"]
    assert len(resource_spans) == 1
    scope_spans = resource_spans[0]["scopeSpans"]
    spans = scope_spans[0]["spans"]
    assert spans[0]["name"] == "midplane.run"
    assert spans[0]["traceId"] == TRACE_ID
    assert spans[0]["spanId"] == SPAN_ID
    keys = {item["key"] for item in resource_spans[0]["resource"]["attributes"]}
    assert "service.name" in keys


def test_otlp_http_sink_uses_injected_transport_and_env_headers(tmp_path):
    transport = FakeTransport(status=200)
    env = {"MIDPLANE_OTLP_AUTH_HEADER": AUTH_HEADER}
    config = _enabled_config(
        tmp_path,
        sink="otlp_http",
        otlp_endpoint="https://collector.example:4318",
        headers_env={"Authorization": "MIDPLANE_OTLP_AUTH_HEADER"},
    )
    collector = TracingCollector(config, transport=transport, env=env)
    result = collector.export(_envelope())

    assert result == ExportResult(ok=True, exported=1, dropped=0, error=None, sink="otlp_http")
    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call["url"] == "https://collector.example:4318/v1/traces"
    assert call["timeout"] == 2.0
    assert call["headers"]["Authorization"] == AUTH_HEADER
    assert call["headers"]["Content-Type"] == "application/json"
    payload = json.loads(call["body"].decode("utf-8"))
    assert "resourceSpans" in payload
    assert payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["name"] == "midplane.run"
    assert collector.exported_count == 1


def test_otlp_http_sink_failure_does_not_raise_or_leak_headers(tmp_path):
    transport = FakeTransport(error=RuntimeError(f"upstream rejected {AUTH_HEADER}"))
    env = {"MIDPLANE_OTLP_AUTH_HEADER": AUTH_HEADER}
    sink = OtlpHttpSink(
        "https://collector.example:4318",
        timeout_seconds=2.0,
        allow_insecure=False,
        headers_env={"Authorization": "MIDPLANE_OTLP_AUTH_HEADER"},
        env=env,
        transport=transport,
    )
    result = sink.export(_envelope())
    assert result.ok is False
    assert result.sink == "otlp_http"
    assert result.error is not None
    assert AUTH_HEADER not in result.error
    assert SECRET not in (result.error or "")

    config = _enabled_config(
        tmp_path,
        sink="otlp_http",
        otlp_endpoint="https://collector.example:4318",
        headers_env={"Authorization": "MIDPLANE_OTLP_AUTH_HEADER"},
    )
    collector = TracingCollector(config, transport=transport, env=env)
    exported = collector.export(_envelope())
    assert exported.ok is False
    assert AUTH_HEADER not in (exported.error or "")
    assert collector.error_count == 1
    assert collector.exported_count == 0


def test_otlp_http_non_2xx_returns_error_result():
    transport = FakeTransport(status=503)
    sink = OtlpHttpSink(
        "https://collector.example:4318/v1/traces",
        timeout_seconds=2.0,
        allow_insecure=False,
        headers_env={},
        transport=transport,
    )
    result = sink.export(_envelope())
    assert result.ok is False
    assert "503" in (result.error or "")
    assert len(transport.calls) == 1


def test_collector_enforces_max_spans_and_tracks_counters(tmp_path):
    jsonl_path = tmp_path / "spans.jsonl"
    config = _enabled_config(
        tmp_path,
        sink="jsonl_file",
        jsonl_path=str(jsonl_path),
        max_spans_per_envelope=2,
    )
    spans = tuple(
        _span(span_id=f"{index:016x}", name="midplane.tool_call")
        for index in range(1, 5)
    )
    collector = TracingCollector(config)
    result = collector.export(_envelope(spans=spans))
    assert result.ok is True
    assert result.exported == 2
    assert result.dropped == 2
    assert collector.exported_count == 2
    assert collector.dropped_count == 2
    record = json.loads(jsonl_path.read_text(encoding="utf-8").splitlines()[0])
    assert len(record["spans"]) == 2


def test_null_sink_and_disabled_sink_none_are_noops():
    envelope = _envelope()
    assert NullSink().export(envelope).skipped is True
    config = load_tracing_collector_config(CONFIG_PATH, env={})
    collector = TracingCollector(config)
    result = collector.export(envelope)
    assert result.skipped is True
    assert collector.exported_count == 0


def test_headers_env_rejects_inline_secrets(tmp_path):
    document = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    document["headers_env"] = {"Authorization": AUTH_HEADER}
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(TracingCollectorConfigError, match="environment variable names"):
        load_tracing_collector_config(path, env={})
