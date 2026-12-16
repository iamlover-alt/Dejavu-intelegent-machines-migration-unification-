"""Dev Guild role catalog v0: validation, spec parity, and a flag that defaults off."""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest
import yaml

from midplane.dev_guild.roles import (
    FLAG_NAME,
    CatalogError,
    active_registry,
    active_roles,
    catalog_enabled,
    catalog_from_mapping,
    load_catalog,
    templates_file_exists,
)

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "docs" / "architecture" / "dev-guild-roles.md"
_ROLE_FENCE = re.compile(r"```dev-guild-role-ids\n(.*?)```", re.S)
_PLACEHOLDER_FENCE = re.compile(r"```dev-guild-placeholder-ids\n(.*?)```", re.S)


def _raw() -> dict:
    catalog = load_catalog()
    text = (ROOT / "midplane" / "dev_guild" / "catalog.yaml").read_text(encoding="utf-8")
    loaded = yaml.safe_load(text)
    assert loaded["version"] == catalog.version
    return loaded


def _parse_index(text: str) -> list[dict[str, str]]:
    start = text.index("## Registry index\n")
    header: list[str] | None = None
    rows: list[dict[str, str]] = []
    for line in text[start:].splitlines()[1:]:
        if line.startswith("## "):
            break
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if header is None:
            header = cells
            continue
        if all(cell.replace(":", "").replace("-", "").strip() == "" for cell in cells):
            continue
        rows.append(dict(zip(header, cells, strict=True)))
    return rows


def _fence(pattern: re.Pattern[str], text: str) -> list[str]:
    match = pattern.search(text)
    assert match is not None
    return [line.strip() for line in match.group(1).splitlines() if line.strip()]


def _cell_tools(cell: str) -> tuple[str, ...]:
    if cell == "none":
        return ()
    return tuple(part.strip() for part in cell.split(","))


def _cell_optional(cell: str) -> str | None:
    if cell == "none":
        return None
    return cell


def _cell_bool(cell: str) -> bool:
    if cell == "true":
        return True
    if cell == "false":
        return False
    raise AssertionError(cell)


def test_catalog_validates_and_ids_are_unique():
    catalog = load_catalog()
    assert catalog.version == "v0"
    assert catalog.templates_file == "dev_guild_prompt_templates.md"
    assert catalog.templates_present is False
    assert templates_file_exists(ROOT) is False
    assert catalog.flag_name == FLAG_NAME
    assert catalog.flag_default is False
    assert catalog.unknown_roles.policy == "placeholder"
    assert catalog.unknown_roles.ids == ()
    ids = [role.id for role in catalog.roles]
    assert ids == ["code_review", "schema_agent", "website"]
    assert len(ids) == len(set(ids))
    for role in catalog.roles:
        assert role.kind == "worker"
        assert role.status == "defined"
        assert role.episode_source == "dev_guild"
        assert role.safety.broker_credentials is False
        assert role.safety.trading_tool is False
        assert role.safety.bypass_consent is False
        assert role.safety.bypass_training_export is False
        assert role.safety.real_money is False
        assert role.inputs
        assert role.outputs


def test_duplicate_role_id_is_rejected():
    raw = copy.deepcopy(_raw())
    raw["roles"].append(copy.deepcopy(raw["roles"][0]))
    with pytest.raises(CatalogError, match="duplicate role id code_review"):
        catalog_from_mapping(raw, root=ROOT)


def test_broker_tool_and_open_safety_flag_are_rejected():
    raw = copy.deepcopy(_raw())
    raw["roles"][0]["allowed_tools"] = ["broker_client"]
    with pytest.raises(CatalogError, match="broker_client"):
        catalog_from_mapping(raw, root=ROOT)

    raw = copy.deepcopy(_raw())
    raw["roles"][1]["safety"]["real_money"] = True
    with pytest.raises(CatalogError, match="real_money must be false"):
        catalog_from_mapping(raw, root=ROOT)

    raw = copy.deepcopy(_raw())
    raw["roles"][2]["allowed_tools"] = ["training_export"]
    with pytest.raises(CatalogError, match="training_export"):
        catalog_from_mapping(raw, root=ROOT)


def test_placeholder_is_validated_and_stays_inactive(monkeypatch):
    raw = copy.deepcopy(_raw())
    placeholder = copy.deepcopy(raw["roles"][2])
    placeholder["id"] = "template_role"
    placeholder["status"] = "placeholder"
    placeholder["allowed_tools"] = []
    placeholder["persists_episode"] = False
    placeholder["defined_in"] = []
    placeholder["roster_id"] = None
    placeholder["aliases"] = []
    placeholder["subgraph"]["node"] = "template_role"
    placeholder["subgraph"]["on_main_supervisor"] = False
    placeholder["subgraph"]["sequence"] = ["supervisor", "router", "template_role"]
    raw["unknown_roles"]["ids"] = ["template_role"]
    raw["roles"].append(placeholder)
    catalog = catalog_from_mapping(raw, root=ROOT)
    assert [role.id for role in catalog.roles if role.status == "placeholder"] == ["template_role"]

    monkeypatch.delenv(FLAG_NAME, raising=False)
    assert active_roles(catalog=catalog) == ()
    monkeypatch.setenv(FLAG_NAME, "on")
    assert "template_role" not in {role.id for role in active_roles(catalog=catalog)}

    placeholder["allowed_tools"] = ["lookup_schema"]
    with pytest.raises(CatalogError, match="placeholder"):
        catalog_from_mapping(raw, root=ROOT)


def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv(FLAG_NAME, raising=False)
    catalog = load_catalog()
    assert catalog_enabled() is False
    assert active_roles() == ()
    assert active_registry() == {}
    for value in ("", "0", "false", "no", "off", "maybe"):
        monkeypatch.setenv(FLAG_NAME, value)
        assert catalog_enabled() is False
        assert active_registry() == {}
    for value in ("1", "true", "yes", "on", " TRUE "):
        monkeypatch.setenv(FLAG_NAME, value)
        assert catalog_enabled() is True
        assert [role.id for role in active_roles()] == [role.id for role in catalog.roles]


def test_spec_and_registry_list_the_same_roles():
    catalog = load_catalog()
    text = SPEC.read_text(encoding="utf-8")
    assert "`dev_guild_prompt_templates.md` is not in this repository." in text
    fence_ids = _fence(_ROLE_FENCE, text)
    placeholder_ids = _fence(_PLACEHOLDER_FENCE, text)
    rows = _parse_index(text)
    assert fence_ids == [role.id for role in catalog.roles]
    assert placeholder_ids == list(catalog.unknown_roles.ids)
    assert [row["id"] for row in rows] == [role.id for role in catalog.roles]
    for row, role in zip(rows, catalog.roles, strict=True):
        assert row["status"] == role.status
        assert row["kind"] == role.kind
        assert row["task_type"] == role.task_type
        assert row["prompt_ref"] == role.prompt_ref
        assert row["episode_source"] == role.episode_source
        assert _cell_optional(row["gateway_source"]) == role.gateway_source
        assert _cell_bool(row["persists_episode"]) is role.persists_episode
        assert _cell_bool(row["on_main_supervisor"]) is role.subgraph.on_main_supervisor
        assert _cell_optional(row["roster_id"]) == role.roster_id
        assert _cell_tools(row["allowed_tools"]) == role.allowed_tools


def test_catalog_matches_workers_the_repo_already_defines():
    from midplane.agents.schema_agent import build_schema_result
    from midplane.gateway.app import load_roster
    from midplane.graph import resolve_worker, route_sequences, tool_allowlist
    from midplane.guild.prompts import WEBSITE_PROMPT_REF
    from midplane.guild.registry import registry as guild_registry
    from midplane.prompts import CODE_REVIEW_PROMPT_REF, SCHEMA_AGENT_PROMPT_REF

    catalog = load_catalog()
    roles = catalog.by_id()
    assert roles["code_review"].prompt_ref == CODE_REVIEW_PROMPT_REF
    assert roles["schema_agent"].prompt_ref == SCHEMA_AGENT_PROMPT_REF
    assert roles["website"].prompt_ref == WEBSITE_PROMPT_REF
    assert roles["code_review"].allowed_tools == tool_allowlist()

    _result, calls = build_schema_result("Which connectors can read the episode schema?")
    assert set(roles["schema_agent"].allowed_tools) == {call["tool"] for call in calls}

    website = guild_registry()["website"]
    assert website.role_id == roles["website"].id
    assert website.task_type == roles["website"].task_type
    assert website.prompt_ref == roles["website"].prompt_ref
    assert website.tools == roles["website"].allowed_tools

    assert "clearance" not in roles
    assert set(route_sequences(False)) == {"code_review", "schema_agent", "clearance"}
    assert roles["website"].subgraph.on_main_supervisor is False
    assert resolve_worker({"role": "code_review"}) == "code_review"
    assert resolve_worker({"role": "code-review"}) == "code_review"
    assert resolve_worker({"role": "review"}) == "code_review"
    assert resolve_worker({"role": "schema-agent"}) == "schema_agent"
    assert resolve_worker({"role": "website"}) is None
    assert resolve_worker({"role": "clearance"}) == "clearance"
    assert resolve_worker({"role": "auto", "goal": "Which connectors exist?"}) == "schema_agent"

    roster = load_roster()
    assert roles["schema_agent"].roster_id == "schema-agent"
    assert {item["id"] for item in roster if item["kind"] == "worker"} == {"schema-agent"}
    surface_ids = {item["id"] for item in roster if item["kind"] != "worker"}
    assert surface_ids.isdisjoint(roles)


def test_flag_does_not_change_supervisor_routing(monkeypatch):
    from midplane.graph import resolve_worker, route_sequences

    before = route_sequences(False)
    monkeypatch.setenv(FLAG_NAME, "1")
    load_catalog()
    assert active_registry()
    assert route_sequences(False) == before
    assert resolve_worker({"role": "website"}) is None
    assert resolve_worker({"role": "code_review", "instructions": "explain the schema"}) == "code_review"
