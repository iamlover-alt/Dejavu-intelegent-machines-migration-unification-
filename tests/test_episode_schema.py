"""Episode schema apply, writer payload shape, and contract drift."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import fields
from pathlib import Path
from typing import get_type_hints

import yaml

from midplane.episode_schema import (
    apply_episode_schema,
    canonical_cost,
    episode_payload,
    load_example,
    parse_episode_schema,
    parsed_schema,
    payload_shape_errors,
    schema_sql,
)
from midplane.gateway.app import EpisodeResponse, EpisodeSummary
from midplane.graph import run_review
from midplane.models import FakeModelProvider
from midplane.store import EPISODE_COLUMNS, Episode
from tests.conftest import SAMPLE_DIFF

_JSON_KIND = {
    "text": "string",
    "integer": "integer",
    "double precision": "number",
}


def _index_names(conn: sqlite3.Connection) -> list[str]:
    return sorted(
        row[1]
        for row in conn.execute("pragma index_list(episodes)")
        if not str(row[1]).startswith("sqlite_autoindex")
    )


def _declared_columns(conn: sqlite3.Connection) -> list[tuple[str, str, int]]:
    return [(row[1], str(row[2]).lower(), int(row[3]) or int(row[5])) for row in conn.execute("pragma table_info(episodes)")]


def test_schema_applies_on_a_fresh_sqlite_database_and_is_idempotent():
    conn = sqlite3.connect(":memory:")
    apply_episode_schema(conn, "sqlite")
    columns = _declared_columns(conn)
    assert [name for name, _, _ in columns] == list(EPISODE_COLUMNS)
    assert all(not_null for _, _, not_null in columns)
    kinds = {name: kind for name, kind, _ in columns}
    assert kinds["inputs"] == "text"
    assert kinds["quality_score"] == "real"
    assert kinds["latency_ms"] == "integer"
    assert kinds["created_at"] == "text"
    indexes = _index_names(conn)
    apply_episode_schema(conn, "sqlite")
    assert _index_names(conn) == indexes
    assert _declared_columns(conn) == columns
    conn.execute(
        """
        insert into episodes (
          run_id, source, inputs, plan, tool_calls, model_choices, outputs, cost,
          latency_ms, outcome, quality_score, trace, score_version, created_at
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "kept",
            "dev_guild",
            "{}",
            "{}",
            "[]",
            "[]",
            "{}",
            "{}",
            1,
            "not_executed",
            0.0,
            "[]",
            "heuristic-v0",
            "2026-11-21T12:00:00.000000Z",
        ),
    )
    conn.commit()
    apply_episode_schema(conn, "sqlite")
    row = conn.execute("select outcome, created_at from episodes where run_id = 'kept'").fetchone()
    assert row == ("not_executed", "2026-11-21T12:00:00.000000Z")
    try:
        conn.execute(
            """
            insert into episodes (
              run_id, source, inputs, plan, tool_calls, model_choices, outputs, cost,
              latency_ms, outcome, quality_score, trace, score_version, created_at
            ) values ('bad', 'other', '{}', '{}', '[]', '[]', '{}', '{}', 0, 'success', 0.0, '[]', 'heuristic-v0', '')
            """
        )
    except sqlite3.IntegrityError:
        rejected = True
    else:
        rejected = False
    assert rejected


def test_schema_upgrades_a_first_slice_table_without_dropping_rows():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        create table episodes (
          run_id text primary key,
          source text not null,
          inputs text not null,
          plan text not null,
          tool_calls text not null,
          model_choices text not null,
          outputs text not null,
          cost text not null,
          latency_ms integer not null,
          outcome text not null,
          quality_score real not null,
          trace text not null
        )
        """
    )
    conn.execute(
        """
        insert into episodes (
          run_id, source, inputs, plan, tool_calls, model_choices, outputs, cost,
          latency_ms, outcome, quality_score, trace
        ) values ('old', 'app', '{}', '{}', '[]', '[]', '{}', '{}', 3, 'success', 0.5, '[]')
        """
    )
    conn.commit()
    apply_episode_schema(conn, "sqlite")
    apply_episode_schema(conn, "sqlite")
    row = conn.execute(
        "select run_id, source, quality_score, score_version, created_at from episodes where run_id = 'old'"
    ).fetchone()
    assert row == ("old", "app", 0.5, "stub-v0", "")
    assert [name for name, _, _ in _declared_columns(conn)] == list(EPISODE_COLUMNS)
    assert _index_names(conn) == [
        "episodes_created_at_run_id_idx",
        "episodes_source_created_at_idx",
        "episodes_source_quality_score_idx",
    ]


def test_episode_writer_round_trips_and_matches_the_example_shape(store):
    success = run_review(SAMPLE_DIFF, store=store, run_id="run-shape")
    payload = episode_payload(success.episode)
    assert payload_shape_errors(payload) == []
    assert payload["score_version"] == "heuristic-v0"
    assert payload["source"] == "dev_guild"
    assert store.get("run-shape") is not None
    assert episode_payload(store.get("run-shape")) == payload

    provider = FakeModelProvider(fail_models={"fake-small", "fake-large"})
    failed = run_review(SAMPLE_DIFF, store=store, provider=provider, run_id="run-shape-error")
    failed_payload = episode_payload(failed.episode)
    assert payload_shape_errors(failed_payload) == []
    assert failed_payload["outcome"] == "error"
    assert episode_payload(store.get("run-shape-error")) == failed_payload
    assert canonical_cost({}) == {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_usd": 0.0,
        "by_model": {},
    }
    assert set(canonical_cost({"total_usd": 0.2, "extra": 1})) == {
        "input_tokens",
        "output_tokens",
        "total_usd",
        "by_model",
    }


def test_sql_example_and_models_do_not_drift():
    canonical = parsed_schema()
    historical = parse_episode_schema(
        Path("migrations/001_episodes.sql").read_text(encoding="utf-8")
        + "\n"
        + Path("migrations/003_episode_indexes.sql").read_text(encoding="utf-8")
    )
    names = [column.name for column in canonical.columns]
    assert canonical.conflicts == ()
    assert historical.conflicts == ()
    assert historical.columns == canonical.columns
    assert historical.indexes == canonical.indexes
    assert historical.enums == canonical.enums
    assert names == list(EPISODE_COLUMNS)
    assert [field.name for field in fields(Episode)] == names
    assert all(column.nullable is False for column in canonical.columns)
    assert canonical.enums["source"] == ("dev_guild", "trading", "app")
    assert canonical.enums["outcome"] == ("success", "error", "not_executed")
    assert "jsonb" in schema_sql()
    assert "double precision" in schema_sql()

    example = load_example()
    assert list(example) == names
    assert payload_shape_errors(example) == []
    assert example["score_version"] == "heuristic-v0"
    hints = get_type_hints(Episode)
    for column in canonical.columns:
        value = example[column.name]
        if column.sql_type == "jsonb":
            assert isinstance(value, (dict, list))
            assert hints[column.name] in {dict, list}
            assert isinstance(value, hints[column.name])
        else:
            assert _json_kind(value) == _JSON_KIND[column.sql_type]
            assert hints[column.name] is {
                "text": str,
                "integer": int,
                "double precision": float,
            }[column.sql_type]

    from midplane.contracts.schemas import episode_record_schema

    generated = episode_record_schema()
    snapshot = json.loads(Path("contracts/snapshots/episode-record-v0.schema.json").read_text(encoding="utf-8"))
    assert list(generated["required"]) == names
    assert list(snapshot["required"]) == names
    assert list(snapshot["properties"]) == names
    assert snapshot["properties"]["source"]["enum"] == list(canonical.enums["source"])
    assert snapshot["properties"]["outcome"]["enum"] == list(canonical.enums["outcome"])

    storage = set(names)
    projection = (storage - {"run_id"}) | {"episode_id"}
    assert set(EpisodeResponse.model_fields) == projection
    assert "run_id" not in EpisodeResponse.model_fields
    summary = set(EpisodeSummary.model_fields)
    assert "episode_id" in summary
    assert summary <= projection
    document = yaml.safe_load(Path("openapi/midplane-v0.yaml").read_text(encoding="utf-8"))
    assert set(document["components"]["schemas"]["EpisodeResponse"]["properties"]) == projection
    assert set(document["components"]["schemas"]["EpisodeSummary"]["properties"]) == summary


def _json_kind(value: object) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return "null"
