"""Offline health, readiness, and the deterministic graph self-test."""

from __future__ import annotations

from midplane.connectors import load_connector_registry
from midplane.graph import ROUTED_NODES, build_graph, route_sequences
from midplane.models import FakeModelProvider
from midplane.routing import DEFAULT_BUDGET, DEFAULT_ROUTE_TABLE, CostLatencyRoutingPolicy
from midplane.schema_registry.build import load_schema_registry
from midplane.store import Episode, EpisodeStore, episode_timestamp


def liveness() -> dict:
    return {"status": "ok"}


def _check(name: str, ok: bool, detail: str = "", status: str | None = None) -> dict:
    if status is None:
        status = "pass" if ok else "fail"
    return {"name": name, "status": status, "detail": detail}


def compile_probe_graph(retrieval_enabled: bool):
    from midplane.graph import GraphDeps
    from midplane.store import SqliteEpisodeStore

    deps = GraphDeps(
        provider=FakeModelProvider(),
        store=SqliteEpisodeStore(":memory:"),
        policy=CostLatencyRoutingPolicy(),
        route_table=DEFAULT_ROUTE_TABLE,
        budget=DEFAULT_BUDGET,
        retrieval_enabled=retrieval_enabled,
    )
    return build_graph(deps)


def graph_summary(*, retrieval_enabled: bool, approvals_enabled: bool, nodeos_enabled: bool, rail_enabled: bool) -> dict:
    graph = compile_probe_graph(retrieval_enabled)
    nodes = sorted(str(name) for name in graph.nodes)
    return {
        "status": "ok",
        "retrieval_enabled": retrieval_enabled,
        "approvals_enabled": approvals_enabled,
        "nodeos_enabled": nodeos_enabled,
        "rail_emitter_enabled": rail_enabled,
        "nodes": nodes,
        "routes": [
            {"name": name, "nodes": steps}
            for name, steps in route_sequences(retrieval_enabled).items()
        ],
        "trace_fields": ["node", "event", "outcome", "latency_ms", "at"],
    }


def run_readiness(
    episode_store: EpisodeStore,
    *,
    retrieval=None,
    retrieval_enabled: bool = False,
) -> dict:
    checks: list[dict] = []
    try:
        graph = compile_probe_graph(retrieval_enabled)
        nodes = {str(name) for name in graph.nodes}
        checks.append(_check("graph_compiles", True))
        expected = set(ROUTED_NODES)
        if retrieval_enabled:
            expected.add("retrieve_context")
        missing = sorted(expected - nodes)
        checks.append(_check("routed_nodes_registered", not missing, ", ".join(missing)))
    except Exception as exc:
        checks.append(_check("graph_compiles", False, type(exc).__name__))
        checks.append(_check("routed_nodes_registered", False, "graph did not compile"))
    try:
        probe = Episode(
            run_id="readiness-probe",
            source="dev_guild",
            inputs={"role": "readiness"},
            plan={},
            tool_calls=[],
            model_choices=[],
            outputs={},
            cost={"input_tokens": 0, "output_tokens": 0, "total_usd": 0.0, "by_model": {}},
            latency_ms=0,
            outcome="success",
            quality_score=0.0,
            trace=[],
            score_version="readiness",
            created_at=episode_timestamp(),
        )
        episode_store.upsert(probe)
        loaded = episode_store.get("readiness-probe")
        checks.append(_check("episode_store_writable", loaded is not None and loaded.run_id == "readiness-probe"))
    except Exception as exc:
        checks.append(_check("episode_store_writable", False, type(exc).__name__))
    if not retrieval_enabled:
        checks.append(_check("retrieval_stores", True, "MIDPLANE_RETRIEVAL is off", status="skipped"))
    else:
        try:
            if retrieval is None:
                raise RuntimeError("retrieval service is missing")
            retrieval.memory.retrieve("readiness", top_k=1)
            retrieval.schema.retrieve("readiness", top_k=1)
            retrieval.traces.retrieve("readiness", top_k=1)
            checks.append(_check("retrieval_stores", True))
        except Exception as exc:
            checks.append(_check("retrieval_stores", False, type(exc).__name__))
    try:
        catalog = load_schema_registry()
        checks.append(_check("schema_registry", bool(catalog.entries)))
    except Exception as exc:
        checks.append(_check("schema_registry", False, type(exc).__name__))
    try:
        connectors = load_connector_registry()
        paper = all(item.real_money is False for item in connectors)
        checks.append(_check("connector_registry", bool(connectors) and paper, "" if paper else "real_money connector"))
    except Exception as exc:
        checks.append(_check("connector_registry", False, type(exc).__name__))
    ready = all(item["status"] in {"pass", "skipped"} for item in checks)
    return {"status": "ready" if ready else "not_ready", "checks": checks}


def run_self_test(store: EpisodeStore) -> list[dict]:
    """One fake-provider episode for each route. No network."""

    from midplane.graph import run_review

    provider = FakeModelProvider()
    specs = [
        (
            "code_review",
            False,
            {
                "diff": "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@\n+return 1\n",
                "role": "code_review",
            },
        ),
        (
            "schema_agent",
            False,
            {
                "diff": "",
                "role": "schema_agent",
                "task": {
                    "role": "schema_agent",
                    "goal": "Which schema documents the episode row?",
                    "instructions": "Which schema documents the episode row?",
                    "repo": "local",
                    "diff": "",
                },
            },
        ),
        (
            "clearance",
            False,
            {
                "diff": "",
                "role": "clearance",
                "approvals_enabled": False,
                "task": {
                    "role": "clearance",
                    "brief": "A one-page note.",
                    "agent_ids": ["perplexity", "napkin"],
                    "instructions": "A one-page note.",
                    "repo": "local",
                    "diff": "",
                },
            },
        ),
        (
            "code_review",
            True,
            {
                "diff": "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@\n+return 1\n",
                "role": "code_review",
            },
        ),
    ]
    reports = []
    for index, (name, retrieval, kwargs) in enumerate(specs):
        result = run_review(
            kwargs.pop("diff"),
            provider=provider,
            store=store,
            retrieval_enabled=retrieval,
            run_id=f"self-test-{name}-{index}",
            **kwargs,
        )
        ends = [event for event in result.episode.trace if isinstance(event, dict) and event.get("event") == "end"]
        nodes = [event.get("node") for event in ends]
        expected = route_sequences(retrieval)[name]
        expected_outcome = "not_executed" if name == "clearance" else "success"
        if result.episode.outcome != expected_outcome or nodes != expected:
            raise RuntimeError(f"{name} self-test nodes {nodes} outcome {result.episode.outcome}")
        for event in ends:
            if "latency_ms" not in event or "outcome" not in event:
                raise RuntimeError(f"{name} trace is missing timing or outcome")
        reports.append({"route": name, "retrieval": retrieval, "outcome": result.episode.outcome, "nodes": nodes})
    return reports
