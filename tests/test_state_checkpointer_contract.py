"""LangGraph state and checkpointer contract v0."""

from __future__ import annotations

import operator
from pathlib import Path
from typing import Annotated, TypedDict

import pytest
import yaml
from langgraph.checkpoint.memory import MemorySaver

from midplane.checkpointer import (
    APPEND_ONLY_FIELDS,
    REQUIRED_STATE_FIELDS,
    SCHEMA_VERSION,
    CheckpointerConfigError,
    checkpointer_enabled_from_env,
    load_state_checkpointer_policy,
    parse_state_checkpointer_policy,
    resolve_checkpointer,
    scrub_checkpoint_payload,
    validate_state_contract,
)
from midplane.graph import GraphDeps, build_graph, run_review
from midplane.models import FakeModelProvider
from midplane.routing import DEFAULT_BUDGET, DEFAULT_ROUTE_TABLE, CostLatencyRoutingPolicy
from midplane.state import NODE_CONTRACTS, MidPlaneState
from midplane.store import SqliteEpisodeStore
from tests.conftest import SAMPLE_DIFF

ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "config" / "state_checkpointer_policy.yaml"
SPEC_PATH = ROOT / "docs" / "architecture" / "state-checkpointer-contract-v0.md"


class _MissingFieldState(TypedDict):
    thread_id: str
    source: str
    task: dict
    plan: dict
    route: dict
    model_choices: Annotated[list[dict], operator.add]
    tool_calls: Annotated[list[dict], operator.add]
    output: dict
    cost: dict
    latency_ms: int
    outcome: str | None
    quality_score: float | None
    score_version: str | None
    created_at: str | None
    trace: Annotated[list[dict], operator.add]
    error: str | None
    retrieval: dict


class _WrongReducerState(TypedDict):
    run_id: str
    thread_id: str
    source: str
    task: dict
    plan: dict
    route: dict
    model_choices: list[dict]
    tool_calls: Annotated[list[dict], operator.add]
    output: dict
    cost: dict
    latency_ms: int
    outcome: str | None
    quality_score: float | None
    score_version: str | None
    created_at: str | None
    trace: Annotated[list[dict], operator.add]
    error: str | None
    retrieval: dict


class _SupervisorWritesWithSecret(TypedDict):
    plan: dict
    trace: list
    latency_ms: int
    error: str | None
    outcome: str | None
    api_key: str


def _policy_document() -> dict:
    return yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8"))


def test_spec_and_policy_are_present_and_schema_valid():
    assert SPEC_PATH.is_file()
    spec = SPEC_PATH.read_text(encoding="utf-8")
    assert "RECONCILE with `langgraph_state_management.md`" in spec
    assert "MIDPLANE_CHECKPOINTER_ENABLED" in spec
    assert "operator.add" in spec
    for field in REQUIRED_STATE_FIELDS:
        assert f"`{field}`" in spec
    for node in NODE_CONTRACTS:
        assert f"`{node}`" in spec

    assert POLICY_PATH.is_file()
    document = _policy_document()
    policy = parse_state_checkpointer_policy(document)
    loaded = load_state_checkpointer_policy(POLICY_PATH)
    assert policy.schema_version == SCHEMA_VERSION
    assert loaded.schema_version == SCHEMA_VERSION
    assert policy.enabled is False
    assert policy.fail_closed is True
    assert policy.allowed_backends == ("memory", "sqlite", "postgres")
    assert policy.environments["production"].allow_memory is False
    assert policy.environments["production"].require_durable is True
    assert policy.retention.ttl_seconds == 86400
    assert policy.retention.min_ttl_seconds == 300
    assert policy.retention.max_ttl_seconds == 604800
    assert policy.namespace.keys == ("thread_id", "run_id")
    assert "api_key" in policy.secret_field_denylist
    assert policy.secret_field_patterns


def test_policy_rejects_enabled_true_and_unknown_keys():
    document = _policy_document()
    document["enabled"] = True
    with pytest.raises(CheckpointerConfigError, match="enabled must be false"):
        parse_state_checkpointer_policy(document)

    document = _policy_document()
    document["extra"] = "nope"
    with pytest.raises(CheckpointerConfigError, match="unknown policy keys"):
        parse_state_checkpointer_policy(document)


def test_flag_defaults_off_and_graph_keeps_memory_saver(monkeypatch):
    monkeypatch.delenv("MIDPLANE_CHECKPOINTER_ENABLED", raising=False)
    assert checkpointer_enabled_from_env() is False
    assert checkpointer_enabled_from_env({}) is False
    assert checkpointer_enabled_from_env({"MIDPLANE_CHECKPOINTER_ENABLED": ""}) is False
    assert checkpointer_enabled_from_env({"MIDPLANE_CHECKPOINTER_ENABLED": "off"}) is False
    assert checkpointer_enabled_from_env({"MIDPLANE_CHECKPOINTER_ENABLED": "true"}) is True

    resolution = resolve_checkpointer(env={})
    assert resolution.enabled is False
    assert resolution.backend == "memory"
    assert resolution.reason == "flag_off"
    assert isinstance(resolution.checkpointer, MemorySaver)

    store = SqliteEpisodeStore(":memory:")
    graph = build_graph(
        GraphDeps(
            provider=FakeModelProvider(),
            store=store,
            policy=CostLatencyRoutingPolicy(),
            route_table=DEFAULT_ROUTE_TABLE,
            budget=DEFAULT_BUDGET,
        )
    )
    result = run_review(
        SAMPLE_DIFF,
        store=store,
        provider=FakeModelProvider(),
        run_id="run-flag-off",
        thread_id="thread-flag-off",
    )
    snapshot = result.graph.get_state({"configurable": {"thread_id": "thread-flag-off"}})
    assert snapshot.values["run_id"] == "run-flag-off"
    assert isinstance(graph.checkpointer, MemorySaver)
    assert isinstance(result.graph.checkpointer, MemorySaver)


def test_flag_off_ignores_invalid_backend_and_missing_dsn():
    resolution = resolve_checkpointer(
        env={
            "MIDPLANE_CHECKPOINTER_ENABLED": "false",
            "MIDPLANE_CHECKPOINTER_BACKEND": "postgres",
            "MIDPLANE_ENV": "production",
        }
    )
    assert resolution.reason == "flag_off"
    assert isinstance(resolution.checkpointer, MemorySaver)


def test_validate_state_contract_passes_for_midplane_state():
    report = validate_state_contract()
    assert report.ok is True
    assert report.errors == ()
    assert report.fields == REQUIRED_STATE_FIELDS
    assert report.append_only == APPEND_ONLY_FIELDS
    assert "latency_ms" in report.last_write_wins
    assert "plan" in report.last_write_wins
    assert set(report.node_contracts) == set(NODE_CONTRACTS)
    assert set(report.fields) == set(MidPlaneState.__annotations__)


def test_validate_state_contract_fails_on_missing_field():
    report = validate_state_contract(state_cls=_MissingFieldState, node_contracts=NODE_CONTRACTS)
    assert report.ok is False
    assert any(error == "missing field: run_id" for error in report.errors)


def test_validate_state_contract_fails_on_wrong_reducer():
    report = validate_state_contract(state_cls=_WrongReducerState, node_contracts=NODE_CONTRACTS)
    assert report.ok is False
    assert any("wrong reducer: model_choices" in error for error in report.errors)


def test_validate_state_contract_fails_on_undeclared_node_write_key():
    contracts = {
        name: dict(value) for name, value in NODE_CONTRACTS.items()
    }
    contracts["supervisor"] = {
        "reads": NODE_CONTRACTS["supervisor"]["reads"],
        "writes": _SupervisorWritesWithSecret,
    }
    report = validate_state_contract(state_cls=MidPlaneState, node_contracts=contracts)
    assert report.ok is False
    assert any(error == "undeclared node writes key: supervisor.api_key" for error in report.errors)


def test_resolve_checkpointer_allows_memory_when_flag_on_in_test():
    resolution = resolve_checkpointer(
        env={
            "MIDPLANE_CHECKPOINTER_ENABLED": "1",
            "MIDPLANE_ENV": "test",
            "MIDPLANE_CHECKPOINTER_BACKEND": "memory",
        }
    )
    assert resolution.enabled is True
    assert resolution.backend == "memory"
    assert isinstance(resolution.checkpointer, MemorySaver)
    assert resolution.reason == "memory"


def test_resolve_checkpointer_fails_closed_on_unknown_backend():
    with pytest.raises(CheckpointerConfigError, match="unknown checkpointer backend: redis"):
        resolve_checkpointer(
            env={
                "MIDPLANE_CHECKPOINTER_ENABLED": "true",
                "MIDPLANE_ENV": "test",
                "MIDPLANE_CHECKPOINTER_BACKEND": "redis",
            }
        )


def test_resolve_checkpointer_fails_closed_when_postgres_dsn_missing():
    with pytest.raises(CheckpointerConfigError, match="postgres checkpointer requires MIDPLANE_CHECKPOINTER_DSN"):
        resolve_checkpointer(
            env={
                "MIDPLANE_CHECKPOINTER_ENABLED": "yes",
                "MIDPLANE_ENV": "local",
                "MIDPLANE_CHECKPOINTER_BACKEND": "postgres",
            }
        )


def test_resolve_checkpointer_fails_closed_when_sqlite_path_missing():
    with pytest.raises(CheckpointerConfigError, match="sqlite checkpointer requires MIDPLANE_CHECKPOINTER_PATH"):
        resolve_checkpointer(
            env={
                "MIDPLANE_CHECKPOINTER_ENABLED": "on",
                "MIDPLANE_ENV": "local",
                "MIDPLANE_CHECKPOINTER_BACKEND": "sqlite",
            }
        )


def test_resolve_checkpointer_fails_closed_when_memory_disallowed_in_prod():
    with pytest.raises(CheckpointerConfigError, match="memory checkpointer is disallowed in production"):
        resolve_checkpointer(
            env={
                "MIDPLANE_CHECKPOINTER_ENABLED": "true",
                "MIDPLANE_ENV": "production",
                "MIDPLANE_CHECKPOINTER_BACKEND": "memory",
            }
        )


def test_resolve_checkpointer_allows_production_memory_with_explicit_override():
    resolution = resolve_checkpointer(
        env={
            "MIDPLANE_CHECKPOINTER_ENABLED": "true",
            "MIDPLANE_ENV": "production",
            "MIDPLANE_CHECKPOINTER_BACKEND": "memory",
            "MIDPLANE_CHECKPOINTER_ALLOW_MEMORY": "true",
        }
    )
    assert resolution.backend == "memory"
    assert isinstance(resolution.checkpointer, MemorySaver)


def test_resolve_checkpointer_resolves_durable_backends_without_connecting():
    sqlite = resolve_checkpointer(
        env={
            "MIDPLANE_CHECKPOINTER_ENABLED": "true",
            "MIDPLANE_ENV": "local",
            "MIDPLANE_CHECKPOINTER_BACKEND": "sqlite",
            "MIDPLANE_CHECKPOINTER_PATH": "/tmp/midplane-checkpoints.sqlite",
        }
    )
    assert sqlite.backend == "sqlite"
    assert sqlite.path == "/tmp/midplane-checkpoints.sqlite"
    assert sqlite.checkpointer is None
    assert sqlite.reason == "sqlite_resolved"

    postgres = resolve_checkpointer(
        env={
            "MIDPLANE_CHECKPOINTER_ENABLED": "true",
            "MIDPLANE_ENV": "production",
            "MIDPLANE_CHECKPOINTER_BACKEND": "postgres",
            "MIDPLANE_CHECKPOINTER_DSN": "postgresql://midplane:midplane@127.0.0.1:1/midplane",
        }
    )
    assert postgres.backend == "postgres"
    assert postgres.dsn.startswith("postgresql://")
    assert postgres.checkpointer is None
    assert postgres.reason == "postgres_resolved"


def test_scrub_checkpoint_payload_redacts_secret_keys():
    payload = {
        "run_id": "run-1",
        "thread_id": "thread-1",
        "task": {
            "role": "code_review",
            "api_key": "sk-live-not-a-real-key",
            "nested": {"Authorization": "Bearer secret-token", "diff": "ok"},
        },
        "tool_calls": [
            {"name": "lookup", "broker_credentials": {"key": "abc"}, "result": "ok"}
        ],
        "output": {"summary": "fine", "password": "hunter2"},
        "trace": [{"node": "router", "token": "tok_live_example"}],
    }
    scrubbed = scrub_checkpoint_payload(payload)
    assert payload["task"]["api_key"] == "sk-live-not-a-real-key"
    assert scrubbed["run_id"] == "run-1"
    assert scrubbed["task"]["role"] == "code_review"
    assert scrubbed["task"]["api_key"] == "[REDACTED]"
    assert scrubbed["task"]["nested"]["Authorization"] == "[REDACTED]"
    assert scrubbed["task"]["nested"]["diff"] == "ok"
    assert scrubbed["tool_calls"][0]["broker_credentials"] == "[REDACTED]"
    assert scrubbed["tool_calls"][0]["result"] == "ok"
    assert scrubbed["output"]["password"] == "[REDACTED]"
    assert scrubbed["output"]["summary"] == "fine"
    assert scrubbed["trace"][0]["token"] == "[REDACTED]"
    assert scrubbed["trace"][0]["node"] == "router"
