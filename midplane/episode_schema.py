"""Canonical episode schema and payload.

``episode_schema.sql`` is the table of record. ``episode_example.json`` is the
payload of record. ``apply_episode_schema`` runs that SQL on Postgres, and the
same statements on SQLite with ``jsonb`` stored as text and ``double precision``
stored as real. Both paths are forward-only and idempotent.

See docs/architecture/episode-schema.md.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
_LINE_COMMENT = re.compile(r"--[^\n]*")
_CREATE_HEAD = re.compile(
    r"create\s+table\s+(?:if\s+not\s+exists\s+)?episodes\s*\(",
    re.IGNORECASE,
)
_ALTER = re.compile(
    r"alter\s+table\s+episodes\s+add\s+column\s+(?:if\s+not\s+exists\s+)?(?P<name>\w+)\s+(?P<rest>.+)$",
    re.IGNORECASE,
)
_INDEX = re.compile(
    r"create\s+index\s+(?:if\s+not\s+exists\s+)?(?P<name>\w+)\s+on\s+episodes\b",
    re.IGNORECASE,
)
_SKIP_COLUMN = {"check", "primary", "unique", "constraint", "foreign"}
_SQL_CUT = re.compile(
    r"\b(not\s+null|primary\s+key|default|check|unique|references)\b",
    re.IGNORECASE,
)

COST_KEYS = ("input_tokens", "output_tokens", "total_usd", "by_model")


@dataclass(frozen=True)
class EpisodeColumn:
    name: str
    sql_type: str
    nullable: bool


@dataclass(frozen=True)
class EpisodeSchema:
    columns: tuple[EpisodeColumn, ...]
    enums: dict[str, tuple[str, ...]]
    indexes: tuple[str, ...]
    conflicts: tuple[str, ...]


def schema_path() -> Path:
    return _repo_file("episode_schema.sql")


def example_path() -> Path:
    return _repo_file("episode_example.json")


def schema_sql() -> str:
    return schema_path().read_text(encoding="utf-8")


def load_example() -> dict:
    loaded = json.loads(example_path().read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("episode_example.json must be an object")
    return loaded


@lru_cache(maxsize=1)
def parsed_schema() -> EpisodeSchema:
    return parse_episode_schema(schema_sql())


def split_statements(sql: str) -> list[str]:
    """Split SQL on semicolons. Line comments are removed first."""

    text = _LINE_COMMENT.sub("", sql)
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    for char in text:
        if quote:
            buf.append(char)
            if char == quote:
                quote = None
            continue
        if char == "'":
            quote = char
            buf.append(char)
            continue
        if char == ";":
            statement = "".join(buf).strip()
            if statement:
                parts.append(statement)
            buf = []
            continue
        buf.append(char)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def parse_episode_schema(sql: str) -> EpisodeSchema:
    """Columns, check enums, and index names for the ``episodes`` table."""

    columns: list[EpisodeColumn] = []
    by_name: dict[str, EpisodeColumn] = {}
    enums: dict[str, tuple[str, ...]] = {}
    indexes: list[str] = []
    conflicts: list[str] = []
    for statement in split_statements(sql):
        body = _create_body(statement)
        if body is not None:
            for column, enum in _columns_from_body(body):
                _add_column(columns, by_name, conflicts, column)
                if enum:
                    enums[column.name] = enum
            continue
        altered = _ALTER.match(" ".join(statement.split()))
        if altered:
            column, enum = _column_from_rest(altered.group("name"), altered.group("rest"))
            _add_column(columns, by_name, conflicts, column)
            if enum:
                enums.setdefault(column.name, enum)
            continue
        indexed = _INDEX.match(" ".join(statement.split()))
        if indexed:
            name = indexed.group("name")
            if name not in indexes:
                indexes.append(name)
    return EpisodeSchema(tuple(columns), enums, tuple(indexes), tuple(conflicts))


def apply_episode_schema(conn, dialect: str) -> None:
    """Apply ``episode_schema.sql``. A second call leaves the table and its rows in place."""

    kind = dialect.lower()
    statements = split_statements(schema_sql())
    if kind in {"postgres", "postgresql"}:
        for statement in statements:
            conn.execute(statement)
        conn.commit()
        return
    if kind == "sqlite":
        _apply_sqlite(conn, statements)
        return
    raise ValueError("dialect must be sqlite or postgres")


def canonical_cost(cost: object) -> dict:
    """The four cost keys the example payload requires.

    Missing keys become zeros. A non-object becomes the zero cost.
    Extra keys are dropped so the stored object matches the example.
    """

    raw = cost if isinstance(cost, dict) else {}
    by_model = raw.get("by_model")
    if not isinstance(by_model, dict):
        by_model = {}
    return {
        "input_tokens": int(raw.get("input_tokens") or 0),
        "output_tokens": int(raw.get("output_tokens") or 0),
        "total_usd": float(raw.get("total_usd") or 0.0),
        "by_model": dict(by_model),
    }


def canonical_episode_fields(
    *,
    run_id: str,
    source: str,
    inputs: object,
    plan: object,
    tool_calls: object,
    model_choices: object,
    output: object,
    cost: object,
    latency_ms: int,
    outcome: str,
    quality_score: float,
    trace: list,
    score_version: str,
    created_at: str,
) -> dict:
    """One episode dict in canonical column order, ready for ``Episode``."""

    if isinstance(output, dict):
        outputs = dict(output)
    else:
        outputs = {"value": output}
    return {
        "run_id": str(run_id),
        "source": str(source),
        "inputs": dict(inputs) if isinstance(inputs, dict) else {},
        "plan": dict(plan) if isinstance(plan, dict) else {},
        "tool_calls": list(tool_calls) if isinstance(tool_calls, list) else [],
        "model_choices": list(model_choices) if isinstance(model_choices, list) else [],
        "outputs": outputs,
        "cost": canonical_cost(cost),
        "latency_ms": int(latency_ms),
        "outcome": str(outcome),
        "quality_score": float(quality_score),
        "trace": list(trace),
        "score_version": str(score_version),
        "created_at": str(created_at),
    }


def episode_payload(episode: object) -> dict:
    """The stored episode as a JSON object in canonical column order."""

    return {column.name: getattr(episode, column.name) for column in parsed_schema().columns}


def json_kind(value: object) -> str:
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
    if value is None:
        return "null"
    return type(value).__name__


def payload_shape_errors(payload: dict, example: dict | None = None) -> list[str]:
    """Differences between a stored episode and ``episode_example.json``.

    Top-level keys and JSON kinds must match. ``cost`` keys must match.
    Every trace event must carry the keys shared by every example event.
    The ``episode_writer`` end event must carry the example writer event's keys.
    ``source`` and ``outcome`` must be members of the SQL checks.
    ``created_at`` and each trace ``at`` use the UTC ``Z`` form.
    ``quality_score`` stays in ``[0, 1]``.
    Nested objects that vary by worker (inputs, plan, outputs, model choices)
    are checked only as objects or arrays.
    """

    sample = load_example() if example is None else example
    schema = parsed_schema()
    errors: list[str] = []
    expected = [column.name for column in schema.columns]
    if list(payload) != expected:
        errors.append(f"keys {list(payload)} != {expected}")
        return errors
    for key, sample_value in sample.items():
        _same_kind(payload.get(key), sample_value, key, errors)
    _enum(payload.get("source"), schema.enums.get("source", ()), "source", errors)
    _enum(payload.get("outcome"), schema.enums.get("outcome", ()), "outcome", errors)
    _timestamp(payload.get("created_at"), "created_at", errors)
    score = payload.get("quality_score")
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        if not 0.0 <= float(score) <= 1.0:
            errors.append(f"quality_score {score} is outside [0, 1]")
    version = payload.get("score_version")
    if not isinstance(version, str) or not version:
        errors.append("score_version is empty")
    sample_cost = sample.get("cost") if isinstance(sample.get("cost"), dict) else {}
    actual_cost = payload.get("cost") if isinstance(payload.get("cost"), dict) else {}
    if set(actual_cost) != set(sample_cost):
        errors.append(f"cost keys {sorted(actual_cost)} != {sorted(sample_cost)}")
    else:
        for key, sample_value in sample_cost.items():
            _same_kind(actual_cost.get(key), sample_value, f"cost.{key}", errors)
    _trace(payload.get("trace"), sample.get("trace"), errors)
    return errors


def assert_payload_matches_example(payload: dict, example: dict | None = None) -> None:
    errors = payload_shape_errors(payload, example)
    if errors:
        raise AssertionError("episode payload drifted from episode_example.json:\n" + "\n".join(errors))


def _repo_file(name: str) -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / name
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(name)


def _apply_sqlite(conn, statements: list[str]) -> None:
    for statement in statements:
        compact = " ".join(statement.split())
        altered = _ALTER.match(compact)
        if altered:
            column = altered.group("name")
            present = {row[1] for row in conn.execute("pragma table_info(episodes)")}
            if column not in present:
                rest = _sqlite_types(altered.group("rest"))
                conn.execute(f"alter table episodes add column {column} {rest}")
            continue
        conn.execute(_sqlite_types(statement))
    conn.commit()


def _sqlite_types(statement: str) -> str:
    statement = re.sub(r"\bdouble\s+precision\b", "real", statement, flags=re.IGNORECASE)
    statement = re.sub(r"\bjsonb\b", "text", statement, flags=re.IGNORECASE)
    return statement


def _create_body(statement: str) -> str | None:
    found = _CREATE_HEAD.search(statement)
    if found is None:
        return None
    start = found.end()
    depth = 1
    quote: str | None = None
    for index, char in enumerate(statement[start:], start):
        if quote:
            if char == quote:
                quote = None
            continue
        if char == "'":
            quote = char
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return statement[start:index]
    raise ValueError("episode_schema.sql has an unclosed CREATE TABLE episodes")


def _columns_from_body(body: str) -> list[tuple[EpisodeColumn, tuple[str, ...] | None]]:
    found: list[tuple[EpisodeColumn, tuple[str, ...] | None]] = []
    for part in _split_sql_list(body):
        text = " ".join(part.split())
        if not text:
            continue
        name = text.split(None, 1)[0]
        if name.lower() in _SKIP_COLUMN:
            continue
        rest = text.split(None, 1)[1] if len(text.split(None, 1)) == 2 else ""
        found.append(_column_from_rest(name, rest))
    return found


def _column_from_rest(name: str, rest: str) -> tuple[EpisodeColumn, tuple[str, ...] | None]:
    nullable = "not null" not in rest.lower() and "primary key" not in rest.lower()
    cut = _SQL_CUT.split(rest, maxsplit=1)[0]
    sql_type = " ".join(cut.split()).lower()
    enum = _enum_values(name, rest)
    return EpisodeColumn(name, sql_type, nullable), enum


def _enum_values(name: str, rest: str) -> tuple[str, ...] | None:
    match = re.search(
        r"check\s*\(\s*" + re.escape(name) + r"\s+in\s*\(([^)]*)\)\s*\)",
        rest,
        flags=re.IGNORECASE,
    )
    if match is None:
        return None
    return tuple(re.findall(r"'([^']*)'", match.group(1)))


def _add_column(
    columns: list[EpisodeColumn],
    by_name: dict[str, EpisodeColumn],
    conflicts: list[str],
    column: EpisodeColumn,
) -> None:
    previous = by_name.get(column.name)
    if previous is None:
        columns.append(column)
        by_name[column.name] = column
        return
    if previous != column:
        conflicts.append(
            f"{column.name} is {previous.sql_type} nullable={previous.nullable} "
            f"and later {column.sql_type} nullable={column.nullable}"
        )


def _split_sql_list(body: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    for char in body:
        if quote:
            buf.append(char)
            if char == quote:
                quote = None
            continue
        if char == "'":
            quote = char
            buf.append(char)
            continue
        if char == "(":
            depth += 1
            buf.append(char)
        elif char == ")":
            depth -= 1
            buf.append(char)
        elif char == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(char)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _same_kind(actual: object, sample: object, path: str, errors: list[str]) -> None:
    if json_kind(actual) != json_kind(sample):
        errors.append(f"{path} is {json_kind(actual)}, example is {json_kind(sample)}")


def _enum(value: object, allowed: tuple[str, ...], path: str, errors: list[str]) -> None:
    if not isinstance(value, str) or value not in allowed:
        errors.append(f"{path} {value!r} is outside {list(allowed)}")


def _timestamp(value: object, path: str, errors: list[str]) -> None:
    if not isinstance(value, str) or TIMESTAMP_RE.match(value) is None:
        errors.append(f"{path} {value!r} is not YYYY-MM-DDTHH:MM:SS.ffffffZ")


def _trace(actual: object, sample: object, errors: list[str]) -> None:
    if not isinstance(actual, list) or not isinstance(sample, list):
        errors.append("trace is not a list")
        return
    sample_events = [item for item in sample if isinstance(item, dict)]
    if not sample_events:
        errors.append("episode_example.json trace has no events")
        return
    shared = set(sample_events[0])
    for item in sample_events[1:]:
        shared &= set(item)
    shared_sample = {key: sample_events[0][key] for key in shared}
    writer_sample = next(
        (item for item in sample_events if item.get("node") == "episode_writer" and item.get("event") == "end"),
        None,
    )
    saw_writer = False
    for index, event in enumerate(actual):
        if not isinstance(event, dict):
            errors.append(f"trace[{index}] is not an object")
            continue
        for key, sample_value in shared_sample.items():
            if key not in event:
                errors.append(f"trace[{index}] missing {key}")
                continue
            _same_kind(event.get(key), sample_value, f"trace[{index}].{key}", errors)
        _timestamp(event.get("at"), f"trace[{index}].at", errors)
        if event.get("node") == "episode_writer" and event.get("event") == "end" and writer_sample is not None:
            saw_writer = True
            for key, sample_value in writer_sample.items():
                if key not in event:
                    errors.append(f"trace[{index}] missing writer key {key}")
                    continue
                if json_kind(sample_value) == "object" and isinstance(event.get(key), dict):
                    for inner, inner_sample in sample_value.items():
                        if inner not in event[key]:
                            errors.append(f"trace[{index}].{key} missing {inner}")
                            continue
                        _same_kind(event[key].get(inner), inner_sample, f"trace[{index}].{key}.{inner}", errors)
                elif json_kind(sample_value) != "object":
                    _same_kind(event.get(key), sample_value, f"trace[{index}].{key}", errors)
    if writer_sample is not None and not saw_writer:
        errors.append("trace has no episode_writer end event")
