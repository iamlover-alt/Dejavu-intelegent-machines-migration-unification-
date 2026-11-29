from __future__ import annotations

from fastapi.testclient import TestClient

from midplane.gateway.app import create_app
from midplane.gateway.keys import mint_key
from midplane.ops.health import run_self_test
from midplane.store import SqliteEpisodeStore

PEPPER = "test-pepper"


def test_liveness_and_readiness_need_no_key(tmp_path):
    database = f"sqlite:///{tmp_path / 'gateway.sqlite'}"
    app = create_app(database_url=database, pepper=PEPPER)
    client = TestClient(app)
    try:
        health = client.get("/v1/health")
        ready = client.get("/v1/ready")
        graph = client.get("/v1/health/graph")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"
        names = {item["name"] for item in ready.json()["checks"]}
        assert names >= {
            "graph_compiles",
            "routed_nodes_registered",
            "episode_store_writable",
            "retrieval_stores",
            "schema_registry",
            "connector_registry",
        }
        assert graph.status_code == 200
        body = graph.json()
        assert "clearance" in body["nodes"]
        assert body["trace_fields"] == ["node", "event", "outcome", "latency_ms", "at"]
        assert body["rail_emitter_enabled"] is False
        assert graph.json()["routes"]
    finally:
        app.state.gateway.close()
        app.state.episodes.close()
        app.state.retrieval.close()
        app.state.ops.close()
        app.state.approvals.close()


def test_health_and_readiness_events_emit_only_on_transition(tmp_path):
    database = f"sqlite:///{tmp_path / 'gateway.sqlite'}"
    app = create_app(database_url=database, pepper=PEPPER)
    client = TestClient(app)
    token, _record = mint_key(app.state.gateway, "ios-dev", PEPPER)
    try:
        for _ in range(3):
            assert client.get("/v1/health").status_code == 200
            assert client.get("/v1/ready").status_code == 200
        response = client.get("/v1/events", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        types = [item["type"] for item in response.json()["data"]]
        assert types.count("midplane.health.changed") == 1
        assert types.count("midplane.readiness.changed") == 1
    finally:
        app.state.gateway.close()
        app.state.episodes.close()
        app.state.retrieval.close()
        app.state.ops.close()
        app.state.approvals.close()


def test_self_test_covers_each_route_with_the_fake_provider(tmp_path):
    store = SqliteEpisodeStore(str(tmp_path / "episodes.sqlite"))
    try:
        reports = run_self_test(store)
    finally:
        store.close()
    assert [item["route"] for item in reports] == ["code_review", "schema_agent", "clearance", "code_review"]
    assert reports[-1]["retrieval"] is True
    assert "retrieve_context" in reports[-1]["nodes"]
    assert [item["outcome"] for item in reports] == ["success", "success", "not_executed", "success"]


def test_episode_trace_records_node_outcome(tmp_path):
    store = SqliteEpisodeStore(str(tmp_path / "episodes.sqlite"))
    try:
        run_self_test(store)
        episode = store.get("self-test-code_review-0")
    finally:
        store.close()
    assert episode is not None
    ends = [event for event in episode.trace if event.get("event") == "end"]
    assert ends
    assert all(isinstance(event["latency_ms"], int) and event["outcome"] == "success" for event in ends)
