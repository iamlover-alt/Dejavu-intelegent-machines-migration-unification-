"""Flag-off no-op, flag-on schema shape, and redaction for the run-metrics record."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from midplane.agents.schema_agent import run_schema_agent
from midplane.graph import run_review
from midplane.models import FakeModelProvider
from midplane.ops.observability import (
    ObservabilityError,
    build_run_metrics,
    observability_enabled_from_env,
    record_run,
    recorder,
    run_metrics_schema,
    validate_run_metrics,
)
from midplane.schema_registry.build import repo_root
from midplane.store import SqliteEpisodeStore
from tests.conftest import SAMPLE_DIFF

SNAPSHOT = repo_root() / "contracts" / "snapshots" / "run-metrics-v0.schema.json"
GOAL = "SECRET_GOAL explain the episode table"
FORBIDDEN = (
    "SECRET_PROMPT",
    "SECRET_BRIEF",
    "SECRET_HANDOFF",
    "SECRET_INSTRUCTIONS",
    "SECRET_TOOL",
    "SECRET_GOAL",
    "ada@example.com",
    "Ada Lovelace",
    "user-99",
    "sk-secret-token",
    "super-secret",
    "Bearer",
    "do-not-store-this-error",
)


@pytest.fixture(autouse=True)
def _reset_recorder():
    recorder().clear()
    yield
    recorder().clear()


def _snapshot_schema() -> dict:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def _payload() -> dict:
    return {
        "run_id": "run-obs-1",
        "thread_id": "thread-obs-1",
        "source": "dev_guild",
        "role": "code_review",
        "outcome": "success",
        "latency_ms": 12,
        "quality_score": 0.5,
        "cost": {
            "input_tokens": 10,
            "output_tokens": 4,
            "total_usd": 0.01,
            "by_model": {"fake-small": 0.01},
        },
        "trace": [
            {"node": "supervisor", "event": "end", "outcome": "success", "latency_ms": 1},
            {"node": "router", "event": "end", "outcome": "success", "latency_ms": 2},
            {
                "node": "code_review",
                "event": "end",
                "outcome": "success",
                "latency_ms": 8,
                "prompt": "SECRET_PROMPT",
                "brief": "SECRET_BRIEF",
                "handoff": "SECRET_HANDOFF",
            },
            {"node": "episode_writer", "event": "end", "outcome": "success", "latency_ms": 1},
        ],
        "model_choices": [
            {
                "kind": "attempt",
                "model_id": "fake-small",
                "role": "primary",
                "status": "success",
                "input_tokens": 10,
                "output_tokens": 4,
                "cost_usd": 0.01,
                "error": "do-not-store-this-error",
            }
        ],
        "tool_calls": [
            {"tool": "read_file", "args": {"body": "SECRET_TOOL"}, "status": "success"},
            {"name": "Not A Tool", "args": {"goal": "SECRET_GOAL"}},
        ],
        "approvals": [
            {
                "role": "owner",
                "name": "Ada Lovelace",
                "email": "ada@example.com",
                "approver_id": "user-99",
            }
        ],
        "prompt": "SECRET_PROMPT",
        "brief": "SECRET_BRIEF",
        "handoff": "SECRET_HANDOFF",
        "instructions": "SECRET_INSTRUCTIONS",
        "api_key": "sk-secret-token",
        "authorization": "Bearer super-secret",
    }


def test_flag_off_is_the_default_and_records_nothing():
    assert observability_enabled_from_env({}) is False
    assert observability_enabled_from_env({"MIDPLANE_OBSERVABILITY": "off"}) is False
    assert observability_enabled_from_env({"MIDPLANE_OBSERVABILITY": "0"}) is False
    for value in ("off", "0", "false", "no", ""):
        record = record_run(_payload(), env={"MIDPLANE_OBSERVABILITY": value})
        assert record is None
    assert recorder().snapshot() == []


def test_flag_on_record_matches_the_snapshot_schema():
    record = record_run(_payload(), env={"MIDPLANE_OBSERVABILITY": "on"})
    assert record is not None
    schema = _snapshot_schema()
    assert schema == run_metrics_schema()
    validate_run_metrics(record, schema)
    validate_run_metrics(json.loads(json.dumps(record)), schema)
    names = [span["name"] for span in record["spans"]]
    assert names[0] == "midplane.run"
    assert "midplane.node.code_review" in names
    assert "midplane.model_call" in names
    assert "midplane.tool_call" in names
    assert "midplane.approval" in names
    metric_names = [item["name"] for item in record["metrics"]]
    assert metric_names[:2] == ["midplane_run_total", "midplane_run_latency_ms"]
    assert "midplane_node_latency_ms" in metric_names
    assert "midplane_tokens_total" in metric_names
    assert "midplane_error_total" in metric_names
    assert record["cost_usd"] is None
    assert record["episode"]["cost_usd"] is None
    cost_metric = next(item for item in record["metrics"] if item["name"] == "midplane_run_cost")
    assert cost_metric["value"] is None
    assert cost_metric["unit"] == "usd"
    assert "run_id" not in cost_metric["labels"]
    assert record["input_tokens"] == 10
    assert record["output_tokens"] == 4
    assert record["tool_call_count"] == 1
    assert record["approver_roles"] == ["owner"]
    assert recorder().snapshot() == [record]


def test_redaction_drops_text_secrets_pii_and_keeps_the_role():
    record = record_run(_payload(), env={"MIDPLANE_OBSERVABILITY": "on"})
    assert record is not None
    blob = json.dumps(record)
    for secret in FORBIDDEN:
        assert secret not in blob
    approval = next(span for span in record["spans"] if span["name"] == "midplane.approval")
    assert approval["attributes"] == {"run_id": "run-obs-1", "approver_role": "owner"}
    assert "args" not in blob
    assert "prompt" not in record["spans"][0]["attributes"]
    model = next(span for span in record["spans"] if span["name"] == "midplane.model_call")
    assert model["attributes"]["cost_usd"] is None
    assert "error" not in model["attributes"]


def test_a_priced_decimal_string_is_kept_and_a_float_estimate_is_not():
    priced = _payload()
    priced["cost_usd"] = "0.00000002"
    record = build_run_metrics(priced)
    assert record["cost_usd"] == "0.00000002"
    assert record["episode"]["cost_usd"] == "0.00000002"
    estimate = _payload()
    estimate["cost_usd"] = 0.01
    assert build_run_metrics(estimate)["cost_usd"] is None


def test_validator_rejects_an_extra_field_and_a_short_cost():
    record = build_run_metrics(_payload())
    record["prompt"] = "SECRET_PROMPT"
    with pytest.raises(ObservabilityError):
        validate_run_metrics(record, _snapshot_schema())
    record.pop("prompt")
    record["cost_usd"] = "0.01"
    with pytest.raises(ObservabilityError):
        validate_run_metrics(record, _snapshot_schema())


def test_pii_in_the_run_id_is_not_stored():
    payload = _payload()
    payload["run_id"] = "ada@example.com"
    with pytest.raises(ObservabilityError):
        record_run(payload, env={"MIDPLANE_OBSERVABILITY": "on"})
    assert recorder().snapshot() == []


def test_flag_off_run_does_not_change_the_episode(store: SqliteEpisodeStore, monkeypatch):
    monkeypatch.delenv("MIDPLANE_OBSERVABILITY", raising=False)
    first = run_review(
        SAMPLE_DIFF,
        store=store,
        provider=FakeModelProvider(),
        run_id="run-off-unset",
        thread_id="thread-off-unset",
    )
    monkeypatch.setenv("MIDPLANE_OBSERVABILITY", "off")
    second = run_review(
        SAMPLE_DIFF,
        store=store,
        provider=FakeModelProvider(),
        run_id="run-off-explicit",
        thread_id="thread-off-explicit",
    )
    assert recorder().snapshot() == []
    assert "cost_usd" not in first.episode.cost
    assert "cost_usd" not in second.episode.cost
    assert first.episode.inputs["diff"] == SAMPLE_DIFF
    assert second.episode.inputs["diff"] == SAMPLE_DIFF
    assert first.episode.outcome == second.episode.outcome == "success"
    assert first.episode.cost["input_tokens"] == second.episode.cost["input_tokens"]
    assert [event["node"] for event in first.episode.trace if event.get("event") == "end"] == [
        event["node"] for event in second.episode.trace if event.get("event") == "end"
    ]


def test_flag_on_run_records_a_trace_without_the_goal_or_a_new_episode_field(
    store: SqliteEpisodeStore, monkeypatch
):
    monkeypatch.setenv("MIDPLANE_OBSERVABILITY", "on")
    result = run_schema_agent(
        GOAL,
        store=store,
        provider=FakeModelProvider(),
        run_id="run-on-schema",
        thread_id="thread-on-schema",
    )
    stored = recorder().snapshot()
    assert len(stored) == 1
    record = stored[0]
    validate_run_metrics(record, _snapshot_schema())
    blob = json.dumps(record)
    assert GOAL not in blob
    assert "SECRET_GOAL" not in blob
    assert record["cost_usd"] is None
    assert record["episode"]["trace_nodes"] == ["supervisor", "router", "schema_agent", "episode_writer"]
    assert record["tool_call_count"] >= 1
    assert "cost_usd" not in result.episode.cost
    assert result.episode.outputs["goal"] == GOAL
    assert result.episode.outcome == "success"
