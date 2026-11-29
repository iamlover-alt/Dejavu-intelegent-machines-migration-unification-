from __future__ import annotations

from pathlib import Path

import yaml

from midplane.contracts.diff import Change, Report, compare_json_schema, compare_openapi
from midplane.gateway.app import load_roster


def _doc(paths: dict, schemas: dict | None = None) -> dict:
    return {
        "paths": paths,
        "components": {"schemas": schemas or {}},
    }


def _get(path: str, schema: dict, audience: str = "client") -> dict:
    return {
        "x-audience": audience,
        "get": {
            "responses": {"200": {"content": {"application/json": {"schema": schema}}}},
        },
    }


def test_removed_client_path_is_breaking():
    old = _doc({"/v1/health": _get("/v1/health", {"type": "object", "properties": {"status": {"type": "string"}}})})
    new = _doc({})
    report = compare_openapi(old, new)
    assert report.breaking
    assert report.breaking[0].kind == "path_removed"


def test_adding_a_task_type_value_is_not_breaking():
    def body(values: list[str]) -> dict:
        schema = {
            "type": "object",
            "properties": {
                "task_type": {"type": "string", "enum": values, "x-enum-open": True},
            },
        }
        return _doc(
            {
                "/v1/runs": {
                    "x-audience": "client",
                    "post": {
                        "requestBody": {"content": {"application/json": {"schema": schema}}},
                        "responses": {"201": {"content": {"application/json": {"schema": {"type": "object"}}}}},
                    },
                }
            }
        )

    report = compare_openapi(body(["code_review", "schema_agent"]), body(["code_review", "schema_agent", "clearance"]))
    assert report.breaking == []


def test_required_request_field_is_breaking_and_internal_paths_need_a_changelog():
    def request(required: list[str]) -> dict:
        schema = {
            "type": "object",
            "required": required,
            "properties": {"diff": {"type": "string"}, "note": {"type": "string"}},
        }
        return _doc(
            {
                "/v1/runs": {
                    "x-audience": "client",
                    "post": {"requestBody": {"content": {"application/json": {"schema": schema}}}, "responses": {}},
                }
            }
        )

    added = compare_openapi(request(["diff"]), request(["diff", "note"]))
    assert any(item.kind == "required_added" for item in added.breaking)

    old = _doc({"/v1/events": _get("/v1/events", {"type": "object", "properties": {"data": {"type": "array"}}}, "internal")})
    new = _doc({})
    internal = compare_openapi(old, new)
    assert internal.breaking == []
    assert internal.internal
    assert internal.accepted("") is False
    assert internal.accepted("changed /v1/events in this release") is True


def test_episode_field_removal_is_breaking():
    old = {
        "type": "object",
        "required": ["run_id", "outcome"],
        "properties": {"run_id": {"type": "string"}, "outcome": {"type": "string", "enum": ["success", "error"]}},
    }
    new = {
        "type": "object",
        "required": ["run_id"],
        "properties": {"run_id": {"type": "string"}},
    }
    report = compare_json_schema(old, new, path="episode-record", audience="client")
    assert any(item.kind == "field_removed" for item in report.breaking)
    narrowed = compare_json_schema(
        old,
        {
            "type": "object",
            "required": ["run_id", "outcome"],
            "properties": {"run_id": {"type": "string"}, "outcome": {"type": "string", "enum": ["success"]}},
        },
        path="episode-record",
        audience="client",
    )
    assert any(item.kind == "enum_removed" for item in narrowed.breaking)


def test_live_openapi_snapshot_matches_and_agents_have_identity(tmp_path):
    document = yaml.safe_load(Path("openapi/midplane-v0.yaml").read_text())
    snapshot = yaml.safe_load(Path("contracts/snapshots/openapi-v0.1.0.yaml").read_text())
    assert document == snapshot
    audiences = {path: item["x-audience"] for path, item in document["paths"].items()}
    assert set(audiences.values()) <= {"client", "internal"}
    assert audiences["/v1/agents"] == "client"
    assert document["components"]["schemas"]["Error"]["x-audience"] == "client"
    task = document["components"]["schemas"]["CreateRunRequest"]["properties"]["task_type"]
    assert task["x-enum-open"] is True
    assert task["x-task-type-values"] == ["code_review", "schema_agent", "clearance"]
    assert "enum" not in task
    roster = load_roster()
    assert all(item["id"] and item["kind"] and item["status"] for item in roster)
    config = Path("clients/swift/Sources/MidplaneGateway/openapi-generator-config.yaml").read_text()
    assert "Error: GatewayErrorEnvelope" in config


def test_report_lists_changes():
    report = Report(breaking=[Change("client", "/v1/health", "path_removed", "removed /v1/health")])
    assert report.accepted("mentions /v1/health") is False
