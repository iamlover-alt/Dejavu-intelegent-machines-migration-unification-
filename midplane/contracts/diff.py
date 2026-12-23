"""Contract drift. Client breaking changes fail. Internal changes need a changelog note."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from midplane.contracts.schemas import decision_trace_schema, episode_record_schema, ops_event_schema
from midplane.ops.observability import run_metrics_schema
from midplane.gateway.export_openapi import schema_dict
from midplane.schema_registry.build import repo_root

SNAPSHOT_DIR = "contracts/snapshots"
OPENAPI_SNAPSHOT = "openapi-v0.1.0.yaml"
EPISODE_SNAPSHOT = "episode-record-v0.schema.json"
TRACE_SNAPSHOT = "decision-trace-v0.schema.json"
OPS_SNAPSHOT = "ops-event-v0.schema.json"
RUN_METRICS_SNAPSHOT = "run-metrics-v0.schema.json"
AGENTS_SNAPSHOT = "agents-v0.json"
CONNECTORS_SNAPSHOT = "connectors-v0.json"
CLEARANCE_STATES_SNAPSHOT = "clearance-states-v0.json"


@dataclass(frozen=True)
class Change:
    audience: str
    path: str
    kind: str
    detail: str


@dataclass
class Report:
    breaking: list[Change] = field(default_factory=list)
    internal: list[Change] = field(default_factory=list)

    def extend(self, other: Report) -> None:
        self.breaking.extend(other.breaking)
        self.internal.extend(other.internal)

    def accepted(self, changelog: str) -> bool:
        if self.breaking:
            return False
        return all(item.path in changelog for item in self.internal)


def _resolve(document: dict, schema: object, depth: int = 0) -> dict:
    if not isinstance(schema, dict) or depth > 6:
        return {}
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
        name = ref.rsplit("/", 1)[-1]
        target = ((document.get("components") or {}).get("schemas") or {}).get(name) or {}
        return target if isinstance(target, dict) else {}
    return schema


def _enum_values(prop: dict, resolved: dict) -> tuple[list, bool]:
    source = prop if isinstance(prop.get("enum"), list) else resolved
    values = source.get("enum") if isinstance(source, dict) else None
    open_enum = bool(prop.get("x-enum-open") or (isinstance(resolved, dict) and resolved.get("x-enum-open")))
    if not isinstance(values, list):
        return [], open_enum
    return [item for item in values if item is not None], open_enum


def _properties(document: dict, schema: object, prefix: str = "", depth: int = 0) -> dict[str, dict]:
    resolved = _resolve(document, schema, depth)
    props = resolved.get("properties") or {}
    required = set(resolved.get("required") or [])
    found: dict[str, dict] = {}
    if not isinstance(props, dict):
        return found
    for name, prop in props.items():
        if not isinstance(prop, dict):
            continue
        path = f"{prefix}{name}"
        target = _resolve(document, prop, depth + 1)
        enums, open_enum = _enum_values(prop, target)
        found[path] = {"required": name in required, "enum": enums, "open_enum": open_enum or name == "task_type"}
        nested = target if target.get("properties") else {}
        if nested.get("properties") and name not in {"data"}:
            found.update(_properties(document, nested, prefix=path + ".", depth=depth + 1))
    return found


def _operation_schemas(document: dict, operation: dict) -> tuple[dict, dict]:
    request: dict = {}
    for param in operation.get("parameters") or []:
        if not isinstance(param, dict):
            continue
        name = str(param.get("name"))
        prop = param.get("schema") or {}
        enums, open_enum = _enum_values(prop if isinstance(prop, dict) else {}, {})
        request[name] = {
            "required": bool(param.get("required")),
            "enum": enums,
            "open_enum": open_enum or name == "task_type",
        }
    body = ((operation.get("requestBody") or {}).get("content") or {}).get("application/json") or {}
    request.update(_properties(document, body.get("schema") or {}))
    responses = operation.get("responses") or {}
    response: dict = {}
    for status, payload in responses.items():
        if not (isinstance(status, str) and status.startswith("2")):
            continue
        content = (payload.get("content") or {}) if isinstance(payload, dict) else {}
        schema = None
        for item in content.values():
            if isinstance(item, dict) and "schema" in item:
                schema = item["schema"]
                break
        if schema is not None:
            response.update(_properties(document, schema))
    return request, response


def _audience(path_item: dict) -> str:
    value = path_item.get("x-audience")
    return value if value in {"client", "internal"} else "client"


def compare_openapi(old: dict, new: dict) -> Report:
    report = Report()
    old_paths = old.get("paths") or {}
    new_paths = new.get("paths") or {}
    for path, path_item in old_paths.items():
        if not isinstance(path_item, dict):
            continue
        audience = _audience(path_item)
        if path not in new_paths:
            _add(report, audience, path, "path_removed", f"removed {path}")
            continue
        current = new_paths[path]
        for method, operation in path_item.items():
            if method not in {"get", "post", "put", "patch", "delete"} or not isinstance(operation, dict):
                continue
            new_operation = current.get(method) if isinstance(current, dict) else None
            if not isinstance(new_operation, dict):
                _add(report, audience, path, "path_removed", f"removed {method.upper()} {path}")
                continue
            old_request, old_response = _operation_schemas(old, operation)
            new_request, new_response = _operation_schemas(new, new_operation)
            _compare_fields(report, audience, path, old_request, new_request, request=True)
            _compare_fields(report, audience, path, old_response, new_response, request=False)
    error_old = _properties(old, (((old.get("components") or {}).get("schemas") or {}).get("Error")))
    error_new = _properties(new, (((new.get("components") or {}).get("schemas") or {}).get("Error")))
    _compare_fields(report, "client", "#/components/schemas/Error", error_old, error_new, request=False)
    return report


def compare_json_schema(old: dict, new: dict, *, path: str, audience: str) -> Report:
    report = Report()
    old_props = _properties({"components": {"schemas": {"Root": old}}}, {"$ref": "#/components/schemas/Root"})
    new_props = _properties({"components": {"schemas": {"Root": new}}}, {"$ref": "#/components/schemas/Root"})
    _compare_fields(report, audience, path, old_props, new_props, request=True)
    return report


def _compare_fields(report: Report, audience: str, path: str, old: dict, new: dict, *, request: bool) -> None:
    for name, before in old.items():
        after = new.get(name)
        if after is None:
            _add(report, audience, path, "field_removed", f"removed {name}")
            continue
        removed = [item for item in before["enum"] if item not in after["enum"]]
        if removed and before["enum"]:
            _add(report, audience, path, "enum_removed", f"removed enum {name}: {removed}")
        if request and after["required"] and not before["required"] and not after.get("open_enum"):
            _add(report, audience, path, "required_added", f"required field added: {name}")
    if request:
        for name, after in new.items():
            if name in old:
                continue
            if after["required"] and not after.get("open_enum"):
                _add(report, audience, path, "required_added", f"required field added: {name}")


def _add(report: Report, audience: str, path: str, kind: str, detail: str) -> None:
    change = Change(audience=audience, path=path, kind=kind, detail=detail)
    if audience == "client":
        report.breaking.append(change)
    else:
        report.internal.append(change)


def snapshot_root() -> Path:
    return repo_root() / SNAPSHOT_DIR


def _read_yaml(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _read_json(path: Path) -> dict | list:
    return json.loads(path.read_text(encoding="utf-8"))


def live_agents() -> list[dict]:
    from midplane.gateway.app import load_roster

    rows = []
    for item in load_roster():
        rows.append(
            {
                "id": item["id"],
                "name": item["name"],
                "kind": item["kind"],
                "status": item["status"],
                "title": item["title"],
            }
        )
    return rows


def live_clearance_states() -> list[str]:
    from midplane.integrations.clearance import PROPOSED_STATES

    return list(PROPOSED_STATES)


def live_connectors() -> list[dict]:
    from midplane.connectors import load_connector_registry

    rows = [
        {
            "name": item.name,
            "kind": item.kind,
            "status": item.status,
            "real_money": item.real_money,
        }
        for item in load_connector_registry()
    ]
    rows.sort(key=lambda item: item["name"])
    return rows


def collect_report(root: Path | None = None) -> Report:
    base = root or repo_root()
    snap = base / SNAPSHOT_DIR
    report = Report()
    current = schema_dict()
    openapi_path = snap / OPENAPI_SNAPSHOT
    if openapi_path.is_file():
        report.extend(compare_openapi(_read_yaml(openapi_path), current))
    report.extend(_schema_report(snap / EPISODE_SNAPSHOT, episode_record_schema(), "episode-record", "client"))
    report.extend(_schema_report(snap / TRACE_SNAPSHOT, decision_trace_schema(), "decision-trace", "internal"))
    report.extend(_schema_report(snap / OPS_SNAPSHOT, ops_event_schema(), "ops-event", "internal"))
    report.extend(_schema_report(snap / RUN_METRICS_SNAPSHOT, run_metrics_schema(), "run-metrics", "internal"))
    report.extend(_list_report(snap / AGENTS_SNAPSHOT, live_agents(), "agents", "id", "client"))
    report.extend(_list_report(snap / CONNECTORS_SNAPSHOT, live_connectors(), "connectors", "name", "internal"))
    report.extend(_clearance_states_report(snap / CLEARANCE_STATES_SNAPSHOT))
    return report


def _schema_report(path: Path, live: dict, name: str, audience: str) -> Report:
    if not path.is_file():
        return Report()
    stored = _read_json(path)
    if not isinstance(stored, dict):
        return Report()
    return compare_json_schema(stored, live, path=name, audience=audience)


def _clearance_states_report(path: Path) -> Report:
    report = Report()
    live = live_clearance_states()
    if not path.is_file():
        _add(report, "internal", "clearance-states", "snapshot_drift", "clearance state snapshot is missing")
        return report
    stored = _read_json(path)
    if stored != live:
        _add(
            report,
            "internal",
            "clearance-states",
            "snapshot_drift",
            "clearance proposed states differ from the snapshot",
        )
    return report


def _list_report(path: Path, live: list[dict], name: str, key: str, audience: str) -> Report:
    report = Report()
    if not path.is_file():
        return report
    stored = _read_json(path)
    if not isinstance(stored, list):
        return report
    old_ids = [str(item.get(key)) for item in stored if isinstance(item, dict)]
    new_ids = [str(item.get(key)) for item in live]
    for item in old_ids:
        if item not in new_ids:
            _add(report, audience, name, "field_removed", f"removed {key} {item}")
    if stored != live and audience == "internal":
        # Exact connector drift is an internal change even when ids are stable.
        if not any(change.path == name for change in report.internal):
            changed = [item for item in new_ids if item not in old_ids] or ["fields"]
            _add(report, audience, name, "snapshot_drift", f"connector snapshot differs: {changed}")
    if audience == "client" and stored != live:
        added = [item for item in new_ids if item not in old_ids]
        if added or any(old.get(key) == new.get(key) and old != new for old, new in _zip_by(stored, live, key)):
            if not report.breaking and stored != live:
                _add(report, audience, name, "field_removed", f"{name} snapshot differs from the registry")
    return report


def _zip_by(old: list, new: list, key: str):
    new_by = {str(item.get(key)): item for item in new if isinstance(item, dict)}
    for item in old:
        if isinstance(item, dict) and str(item.get(key)) in new_by:
            yield item, new_by[str(item.get(key))]


def write_snapshots(root: Path | None = None) -> list[Path]:
    base = root or repo_root()
    snap = base / SNAPSHOT_DIR
    snap.mkdir(parents=True, exist_ok=True)
    openapi = schema_dict()
    openapi_path = base / "openapi" / "midplane-v0.yaml"
    openapi_path.parent.mkdir(parents=True, exist_ok=True)
    openapi_path.write_text(yaml.safe_dump(openapi, sort_keys=False, allow_unicode=True), encoding="utf-8")
    written = [openapi_path]
    targets = {
        OPENAPI_SNAPSHOT: openapi,
        EPISODE_SNAPSHOT: episode_record_schema(),
        TRACE_SNAPSHOT: decision_trace_schema(),
        OPS_SNAPSHOT: ops_event_schema(),
        RUN_METRICS_SNAPSHOT: run_metrics_schema(),
        AGENTS_SNAPSHOT: live_agents(),
        CONNECTORS_SNAPSHOT: live_connectors(),
        CLEARANCE_STATES_SNAPSHOT: live_clearance_states(),
    }
    for name, payload in targets.items():
        path = snap / name
        if name.endswith(".yaml"):
            path.write_text(yaml.safe_dump(payload, sort_keys=False, allow_unicode=True), encoding="utf-8")
        else:
            path.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")
        written.append(path)
    return written


def changelog_text(root: Path | None = None) -> str:
    path = (root or repo_root()) / "docs" / "contracts" / "CHANGELOG.md"
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


def format_report(report: Report) -> str:
    lines = []
    if report.breaking:
        lines.append("client breaking changes:")
        lines.extend(f"- {item.path}: {item.detail}" for item in report.breaking)
    if report.internal:
        lines.append("internal changes:")
        lines.extend(f"- {item.path}: {item.detail}" for item in report.internal)
    if not lines:
        lines.append("no contract drift")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    update = "--update" in args or __import__("os").environ.get("MIDPLANE_UPDATE_CONTRACTS", "").strip() in {"1", "true"}
    if update:
        paths = write_snapshots()
        print("updated")
        for path in paths:
            print(path)
        return 0
    report = collect_report()
    print(format_report(report))
    if report.accepted(changelog_text()):
        return 0
    print("Refused. Client breaking changes must be regenerated with --update and recorded in docs/contracts/CHANGELOG.md.")
    print("Internal changes need the path named in that changelog, or a snapshot update.")
    return 1
