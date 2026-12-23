"""Load and validate the Dev Guild role catalog.

The catalog is data. ``MIDPLANE_DEV_GUILD_CATALOG`` defaults off. While it is
off, ``active_registry`` is empty. This module does not import the supervisor
graph and does not register a worker. Turning the flag on changes only the
value ``active_registry`` returns. Wiring that value into ``midplane.graph``
is a follow-up described in ``docs/architecture/dev-guild-roles.md``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

import yaml

CATALOG_VERSION = "v0"
TEMPLATES_FILE = "dev_guild_prompt_templates.md"
FLAG_NAME = "MIDPLANE_DEV_GUILD_CATALOG"
_FLAG_ON = frozenset({"1", "true", "yes", "on"})
_ROLE_ID = re.compile(r"^[a-z][a-z0-9_]*$")
_ALIAS = re.compile(r"^[a-z][a-z0-9_-]*$")
_MODULE = re.compile(r"^midplane(?:\.[a-z_]+)+$")
_SOURCES = frozenset({"dev_guild", "trading", "app"})
_KINDS = frozenset({"worker"})
_STATUSES = frozenset({"defined", "placeholder"})
_SAFETY_FLAGS = (
    "broker_credentials",
    "trading_tool",
    "bypass_consent",
    "bypass_training_export",
    "real_money",
)
_BANNED_TOOL_TOKENS = (
    "broker",
    "trading",
    "exchange",
    "alpaca",
    "binance",
    "ccxt",
    "oanda",
    "credential",
    "secret",
    "api_key",
    "bypass_consent",
    "skip_consent",
    "training_export",
    "export_episode",
)
_SKIP_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache", "node_modules", ".tox"})
_CATALOG_PATH = Path(__file__).with_name("catalog.yaml")

_TOP_KEYS = frozenset({"version", "templates_file", "templates_present", "flag", "unknown_roles", "roles"})
_FLAG_KEYS = frozenset({"name", "default"})
_UNKNOWN_KEYS = frozenset({"policy", "ids"})
_ROLE_KEYS = frozenset(
    {
        "id",
        "kind",
        "status",
        "purpose",
        "task_type",
        "prompt_ref",
        "aliases",
        "roster_id",
        "episode_source",
        "gateway_source",
        "persists_episode",
        "defined_in",
        "subgraph",
        "inputs",
        "outputs",
        "allowed_tools",
        "safety",
    }
)
_SUBGRAPH_KEYS = frozenset({"module", "node", "on_main_supervisor", "sequence"})
_FIELD_KEYS = frozenset({"name", "type", "required", "description"})
_SAFETY_KEYS = frozenset({*_SAFETY_FLAGS, "notes"})


class CatalogError(ValueError):
    """The Dev Guild catalog failed validation."""


@dataclass(frozen=True)
class FieldSpec:
    name: str
    type: str
    required: bool
    description: str


@dataclass(frozen=True)
class Safety:
    broker_credentials: bool
    trading_tool: bool
    bypass_consent: bool
    bypass_training_export: bool
    real_money: bool
    notes: tuple[str, ...]


@dataclass(frozen=True)
class Subgraph:
    module: str
    node: str
    on_main_supervisor: bool
    sequence: tuple[str, ...]


@dataclass(frozen=True)
class Role:
    id: str
    kind: str
    status: str
    purpose: str
    task_type: str
    prompt_ref: str
    aliases: tuple[str, ...]
    inputs: tuple[FieldSpec, ...]
    outputs: tuple[FieldSpec, ...]
    allowed_tools: tuple[str, ...]
    safety: Safety
    episode_source: str
    gateway_source: str | None
    roster_id: str | None
    persists_episode: bool
    subgraph: Subgraph
    defined_in: tuple[str, ...]


@dataclass(frozen=True)
class UnknownRoles:
    policy: str
    ids: tuple[str, ...]


@dataclass(frozen=True)
class Catalog:
    version: str
    templates_file: str
    templates_present: bool
    flag_name: str
    flag_default: bool
    unknown_roles: UnknownRoles
    roles: tuple[Role, ...]

    def by_id(self) -> dict[str, Role]:
        return {role.id: role for role in self.roles}


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def catalog_enabled(env: Mapping[str, str] | None = None) -> bool:
    """True only when ``MIDPLANE_DEV_GUILD_CATALOG`` is an on-value.

    Unset, empty, ``0``, ``false``, ``no``, and ``off`` stay off.
    """

    source = os.environ if env is None else env
    return source.get(FLAG_NAME, "").strip().lower() in _FLAG_ON


def templates_file_exists(root: Path | None = None, name: str = TEMPLATES_FILE) -> bool:
    base = repo_root() if root is None else root
    if not base.is_dir():
        return False
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [entry for entry in dirnames if entry not in _SKIP_DIRS]
        if name in filenames:
            return True
    return False


def load_catalog(path: Path | None = None, *, root: Path | None = None) -> Catalog:
    """Read the catalog file and validate it. The feature flag is not consulted."""

    catalog_path = _CATALOG_PATH if path is None else Path(path)
    try:
        raw = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CatalogError(f"cannot read catalog at {catalog_path}") from exc
    if not isinstance(raw, Mapping):
        raise CatalogError("catalog must be a mapping")
    return catalog_from_mapping(raw, root=repo_root() if root is None else root)


def catalog_from_mapping(data: Mapping, *, root: Path | None = None) -> Catalog:
    """Validate a catalog mapping. ``root`` is where ``defined_in`` paths and the templates file are checked."""

    _exact_keys(data, _TOP_KEYS, "catalog")
    version = _require_str(data.get("version"), "version")
    if version != CATALOG_VERSION:
        raise CatalogError(f"version must be {CATALOG_VERSION}")
    templates_file = _require_str(data.get("templates_file"), "templates_file")
    if templates_file != TEMPLATES_FILE:
        raise CatalogError(f"templates_file must be {TEMPLATES_FILE}")
    templates_present = _require_bool(data.get("templates_present"), "templates_present")
    search_root = repo_root() if root is None else root
    on_disk = templates_file_exists(search_root, templates_file)
    if templates_present != on_disk:
        state = "present" if on_disk else "absent"
        raise CatalogError(f"templates_present is {templates_present} but {templates_file} is {state} under {search_root}")

    flag = _require_mapping(data.get("flag"), "flag")
    _exact_keys(flag, _FLAG_KEYS, "flag")
    flag_name = _require_str(flag.get("name"), "flag.name")
    if flag_name != FLAG_NAME:
        raise CatalogError(f"flag.name must be {FLAG_NAME}")
    flag_default = _require_bool(flag.get("default"), "flag.default")
    if flag_default is not False:
        raise CatalogError("flag.default must be false")

    unknown = _parse_unknown(data.get("unknown_roles"))
    roles = _parse_roles(data.get("roles"), unknown, search_root)
    return Catalog(
        version=version,
        templates_file=templates_file,
        templates_present=templates_present,
        flag_name=flag_name,
        flag_default=flag_default,
        unknown_roles=unknown,
        roles=tuple(roles),
    )


def active_roles(env: Mapping[str, str] | None = None, catalog: Catalog | None = None) -> tuple[Role, ...]:
    """Defined roles a future supervisor may select. Empty while the flag is off.

    Placeholder roles are excluded even when the flag is on, so an unnamed or
    unreconciled template role cannot be routed.
    """

    if not catalog_enabled(env):
        return ()
    loaded = load_catalog() if catalog is None else catalog
    return tuple(role for role in loaded.roles if role.status == "defined")


def active_registry(env: Mapping[str, str] | None = None, catalog: Catalog | None = None) -> dict[str, Role]:
    """Map of active role id to role. Empty while the flag is off."""

    return {role.id: role for role in active_roles(env, catalog)}


def _parse_unknown(value: object) -> UnknownRoles:
    raw = _require_mapping(value, "unknown_roles")
    _exact_keys(raw, _UNKNOWN_KEYS, "unknown_roles")
    policy = _require_str(raw.get("policy"), "unknown_roles.policy")
    if policy != "placeholder":
        raise CatalogError("unknown_roles.policy must be placeholder")
    ids = _require_list(raw.get("ids"), "unknown_roles.ids")
    parsed: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(ids):
        role_id = _require_str(item, f"unknown_roles.ids[{index}]")
        _check_role_id(role_id, f"unknown_roles.ids[{index}]")
        if role_id in seen:
            raise CatalogError(f"duplicate placeholder id {role_id}")
        seen.add(role_id)
        parsed.append(role_id)
    return UnknownRoles(policy=policy, ids=tuple(parsed))


def _parse_roles(value: object, unknown: UnknownRoles, root: Path) -> list[Role]:
    raw_roles = _require_list(value, "roles")
    if not raw_roles:
        raise CatalogError("roles must name at least one role")
    roles: list[Role] = []
    seen_ids: set[str] = set()
    seen_aliases: set[str] = set()
    for index, item in enumerate(raw_roles):
        role = _parse_role(item, index, root)
        if role.id in seen_ids:
            raise CatalogError(f"duplicate role id {role.id}")
        if role.id in seen_aliases:
            raise CatalogError(f"role id {role.id} collides with an alias")
        for alias in role.aliases:
            if alias in seen_ids or alias in seen_aliases:
                raise CatalogError(f"alias {alias} on {role.id} collides with another id or alias")
            seen_aliases.add(alias)
        seen_ids.add(role.id)
        roles.append(role)
    placeholder_ids = tuple(role.id for role in roles if role.status == "placeholder")
    if placeholder_ids != unknown.ids:
        raise CatalogError(
            "unknown_roles.ids must match placeholder role ids in catalog order: "
            f"listed {list(unknown.ids)}, roles {list(placeholder_ids)}"
        )
    return roles


def _parse_role(value: object, index: int, root: Path) -> Role:
    label = f"roles[{index}]"
    raw = _require_mapping(value, label)
    _exact_keys(raw, _ROLE_KEYS, label)
    role_id = _require_str(raw.get("id"), f"{label}.id")
    _check_role_id(role_id, f"{label}.id")
    label = role_id
    kind = _require_str(raw.get("kind"), f"{label}.kind")
    if kind not in _KINDS:
        raise CatalogError(f"{label}.kind must be worker")
    status = _require_str(raw.get("status"), f"{label}.status")
    if status not in _STATUSES:
        raise CatalogError(f"{label}.status must be defined or placeholder")
    purpose = _require_str(raw.get("purpose"), f"{label}.purpose")
    task_type = _require_str(raw.get("task_type"), f"{label}.task_type")
    _check_role_id(task_type, f"{label}.task_type")
    prompt_ref = _require_str(raw.get("prompt_ref"), f"{label}.prompt_ref")
    _check_role_id(prompt_ref, f"{label}.prompt_ref")
    aliases = _parse_aliases(raw.get("aliases"), label, role_id)
    roster_id = _optional_str(raw.get("roster_id"), f"{label}.roster_id")
    if roster_id is not None and not _ALIAS.fullmatch(roster_id):
        raise CatalogError(f"{label}.roster_id is not a roster id")
    if roster_id is not None and roster_id != role_id and roster_id not in aliases:
        raise CatalogError(f"{label}.roster_id must match the role id or one of its aliases")
    episode_source = _require_str(raw.get("episode_source"), f"{label}.episode_source")
    if episode_source != "dev_guild":
        raise CatalogError(f"{label}.episode_source must be dev_guild")
    gateway_source = _optional_str(raw.get("gateway_source"), f"{label}.gateway_source")
    if gateway_source is not None and gateway_source not in _SOURCES:
        raise CatalogError(f"{label}.gateway_source must be dev_guild, trading, or app")
    persists_episode = _require_bool(raw.get("persists_episode"), f"{label}.persists_episode")
    defined_in = _parse_defined_in(raw.get("defined_in"), label, root, status)
    subgraph = _parse_subgraph(raw.get("subgraph"), label, role_id, persists_episode)
    inputs = _parse_fields(raw.get("inputs"), f"{label}.inputs")
    outputs = _parse_fields(raw.get("outputs"), f"{label}.outputs")
    allowed_tools = _parse_tools(raw.get("allowed_tools"), label)
    safety = _parse_safety(raw.get("safety"), label)
    if status == "defined" and (not inputs or not outputs):
        raise CatalogError(f"{label} must declare inputs and outputs")
    if status == "placeholder":
        if allowed_tools or persists_episode or subgraph.on_main_supervisor or defined_in:
            raise CatalogError(
                f"{label} is a placeholder and cannot have tools, an episode writer, a main-supervisor node, or defined_in paths"
            )
    return Role(
        id=role_id,
        kind=kind,
        status=status,
        purpose=purpose,
        task_type=task_type,
        prompt_ref=prompt_ref,
        aliases=aliases,
        inputs=inputs,
        outputs=outputs,
        allowed_tools=allowed_tools,
        safety=safety,
        episode_source=episode_source,
        gateway_source=gateway_source,
        roster_id=roster_id,
        persists_episode=persists_episode,
        subgraph=subgraph,
        defined_in=defined_in,
    )


def _parse_aliases(value: object, label: str, role_id: str) -> tuple[str, ...]:
    raw = _require_list(value, f"{label}.aliases")
    aliases: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        alias = _require_str(item, f"{label}.aliases[{index}]")
        if not _ALIAS.fullmatch(alias):
            raise CatalogError(f"{label}.aliases[{index}] is not an alias")
        if alias == role_id:
            raise CatalogError(f"{label} repeats its id as an alias")
        if alias in seen:
            raise CatalogError(f"{label} repeats alias {alias}")
        seen.add(alias)
        aliases.append(alias)
    return tuple(aliases)


def _parse_defined_in(value: object, label: str, root: Path, status: str) -> tuple[str, ...]:
    raw = _require_list(value, f"{label}.defined_in")
    if status == "defined" and not raw:
        raise CatalogError(f"{label}.defined_in must name the files that define this role")
    paths: list[str] = []
    for index, item in enumerate(raw):
        relative = _require_str(item, f"{label}.defined_in[{index}]")
        if relative.startswith("/") or ".." in Path(relative).parts:
            raise CatalogError(f"{label}.defined_in[{index}] must be a relative path inside the repo")
        if not (root / relative).is_file():
            raise CatalogError(f"{label}.defined_in[{index}] is not a file: {relative}")
        paths.append(relative)
    return tuple(paths)


def _parse_subgraph(value: object, label: str, role_id: str, persists_episode: bool) -> Subgraph:
    raw = _require_mapping(value, f"{label}.subgraph")
    _exact_keys(raw, _SUBGRAPH_KEYS, f"{label}.subgraph")
    module = _require_str(raw.get("module"), f"{label}.subgraph.module")
    if not _MODULE.fullmatch(module):
        raise CatalogError(f"{label}.subgraph.module must be a midplane module path")
    node = _require_str(raw.get("node"), f"{label}.subgraph.node")
    _check_role_id(node, f"{label}.subgraph.node")
    if node != role_id:
        raise CatalogError(f"{label}.subgraph.node must match the role id")
    on_main = _require_bool(raw.get("on_main_supervisor"), f"{label}.subgraph.on_main_supervisor")
    sequence_raw = _require_list(raw.get("sequence"), f"{label}.subgraph.sequence")
    if len(sequence_raw) < 3:
        raise CatalogError(f"{label}.subgraph.sequence must include supervisor, router, and the worker")
    sequence = tuple(_require_str(item, f"{label}.subgraph.sequence") for item in sequence_raw)
    if sequence[0] != "supervisor" or sequence[1] != "router":
        raise CatalogError(f"{label}.subgraph.sequence must start with supervisor then router")
    if node not in sequence:
        raise CatalogError(f"{label}.subgraph.sequence must include {node}")
    if persists_episode:
        if sequence[-1] != "episode_writer":
            raise CatalogError(f"{label} persists an episode, so the sequence must end at episode_writer")
    elif "episode_writer" in sequence:
        raise CatalogError(f"{label} does not persist an episode, so episode_writer cannot be in the sequence")
    return Subgraph(module=module, node=node, on_main_supervisor=on_main, sequence=sequence)


def _parse_fields(value: object, label: str) -> tuple[FieldSpec, ...]:
    raw = _require_list(value, label)
    fields: list[FieldSpec] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        entry = _require_mapping(item, f"{label}[{index}]")
        _exact_keys(entry, _FIELD_KEYS, f"{label}[{index}]")
        name = _require_str(entry.get("name"), f"{label}[{index}].name")
        if not _ALIAS.fullmatch(name):
            raise CatalogError(f"{label}[{index}].name is not a field name")
        if name in seen:
            raise CatalogError(f"{label} repeats field {name}")
        seen.add(name)
        field_type = _require_str(entry.get("type"), f"{label}[{index}].type")
        required = _require_bool(entry.get("required"), f"{label}[{index}].required")
        description = _require_str(entry.get("description"), f"{label}[{index}].description")
        fields.append(FieldSpec(name=name, type=field_type, required=required, description=description))
    return tuple(fields)


def _parse_tools(value: object, label: str) -> tuple[str, ...]:
    raw = _require_list(value, f"{label}.allowed_tools")
    tools: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        name = _require_str(item, f"{label}.allowed_tools[{index}]")
        if not _ROLE_ID.fullmatch(name):
            raise CatalogError(f"{label}.allowed_tools[{index}] is not a tool name")
        lowered = name.lower()
        if any(token in lowered for token in _BANNED_TOOL_TOKENS):
            raise CatalogError(
                f"{name} cannot be registered: a guild role has no broker, trading, "
                "consent-bypass, or training-export tool"
            )
        if name in seen:
            raise CatalogError(f"{label} repeats tool {name}")
        seen.add(name)
        tools.append(name)
    return tuple(tools)


def _parse_safety(value: object, label: str) -> Safety:
    raw = _require_mapping(value, f"{label}.safety")
    _exact_keys(raw, _SAFETY_KEYS, f"{label}.safety")
    flags: dict[str, bool] = {}
    for name in _SAFETY_FLAGS:
        flag = _require_bool(raw.get(name), f"{label}.safety.{name}")
        if flag:
            raise CatalogError(f"{label}.safety.{name} must be false")
        flags[name] = flag
    notes_raw = _require_list(raw.get("notes"), f"{label}.safety.notes")
    if not notes_raw:
        raise CatalogError(f"{label}.safety.notes must be non-empty")
    notes = tuple(_require_str(item, f"{label}.safety.notes") for item in notes_raw)
    return Safety(notes=notes, **flags)


def _check_role_id(value: str, label: str) -> None:
    if not _ROLE_ID.fullmatch(value):
        raise CatalogError(f"{label} must match {_ROLE_ID.pattern}")


def _exact_keys(data: Mapping, allowed: frozenset[str], label: str) -> None:
    extra = sorted(set(data) - allowed)
    missing = sorted(allowed - set(data))
    if missing or extra:
        raise CatalogError(f"{label} keys mismatch: missing {missing}, extra {extra}")


def _require_mapping(value: object, label: str) -> Mapping:
    if not isinstance(value, Mapping):
        raise CatalogError(f"{label} must be a mapping")
    return value


def _require_list(value: object, label: str) -> list:
    if not isinstance(value, list):
        raise CatalogError(f"{label} must be a list")
    return value


def _require_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CatalogError(f"{label} must be a non-empty string")
    return value.strip()


def _optional_str(value: object, label: str) -> str | None:
    if value is None:
        return None
    return _require_str(value, label)


def _require_bool(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise CatalogError(f"{label} must be a boolean")
    return value
