"""LangGraph state and checkpointer contract v0.

The contract is docs/architecture/state-checkpointer-contract-v0.md.
MIDPLANE_CHECKPOINTER_ENABLED defaults off. With the flag off, resolution
returns MemorySaver and graph compilation stays on the in-memory saver.

This module is pure and fail-closed. It does not open Postgres or SQLite,
does not import the trading control path, and does not enable training
exports.

RECONCILE with langgraph_state_management.md. That artifact remains the
authority for frozen fields, reducers, and the checkpointer backend once
it is reconciled.
"""

from __future__ import annotations

import operator
import os
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Mapping, get_args, get_origin, get_type_hints

import yaml
from langgraph.checkpoint.memory import MemorySaver

from midplane.state import NODE_CONTRACTS, MidPlaneState

FEATURE_FLAG = "MIDPLANE_CHECKPOINTER_ENABLED"
SCHEMA_VERSION = "state-checkpointer-policy/v0"
POLICY_VERSION_DEFAULT = "state-checkpointer-v0"
REDACTED = "[REDACTED]"
REQUIRED_STATE_FIELDS = (
    "run_id",
    "thread_id",
    "source",
    "task",
    "plan",
    "route",
    "model_choices",
    "tool_calls",
    "output",
    "cost",
    "latency_ms",
    "outcome",
    "quality_score",
    "score_version",
    "created_at",
    "trace",
    "error",
    "retrieval",
)
APPEND_ONLY_FIELDS = ("model_choices", "tool_calls", "trace")
ALLOWED_BACKENDS = ("memory", "sqlite", "postgres")
ENVIRONMENTS = ("local", "test", "production")
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_ENV_ALIASES = {
    "local": "local",
    "dev": "local",
    "development": "local",
    "test": "test",
    "testing": "test",
    "production": "production",
    "prod": "production",
}
_TOP_LEVEL = frozenset(
    {
        "schema_version",
        "policy_version",
        "enabled",
        "fail_closed",
        "allowed_backends",
        "default_backend",
        "environments",
        "memory_override_env",
        "backend_env",
        "sqlite_path_env",
        "postgres_dsn_env",
        "postgres_dsn_fallback_env",
        "environment_env",
        "secret_field_denylist",
        "secret_field_patterns",
        "retention",
        "namespace",
    }
)
_ENVIRONMENT_KEYS = frozenset({"default_backend", "allow_memory", "require_durable"})
_RETENTION_KEYS = frozenset({"ttl_seconds", "min_ttl_seconds", "max_ttl_seconds"})
_NAMESPACE_KEYS = frozenset(
    {"keys", "isolate_by", "require_thread_id", "fail_on_run_id_mismatch"}
)


class CheckpointerConfigError(ValueError):
    """Checkpointer policy or resolution failed closed."""


class StateContractError(ValueError):
    """The LangGraph state or node contract failed validation."""


@dataclass(frozen=True)
class EnvironmentBackendRule:
    default_backend: str
    allow_memory: bool
    require_durable: bool


@dataclass(frozen=True)
class RetentionBounds:
    ttl_seconds: int
    min_ttl_seconds: int
    max_ttl_seconds: int


@dataclass(frozen=True)
class NamespacePolicy:
    keys: tuple[str, ...]
    isolate_by: tuple[str, ...]
    require_thread_id: bool
    fail_on_run_id_mismatch: bool


@dataclass(frozen=True)
class StateCheckpointerPolicy:
    schema_version: str
    policy_version: str
    enabled: bool
    fail_closed: bool
    allowed_backends: tuple[str, ...]
    default_backend: str
    environments: Mapping[str, EnvironmentBackendRule]
    memory_override_env: str
    backend_env: str
    sqlite_path_env: str
    postgres_dsn_env: str
    postgres_dsn_fallback_env: str
    environment_env: str
    secret_field_denylist: tuple[str, ...]
    secret_field_patterns: tuple[str, ...]
    retention: RetentionBounds
    namespace: NamespacePolicy

    def rule_for(self, environment: str) -> EnvironmentBackendRule:
        rule = self.environments.get(environment)
        if rule is None:
            raise CheckpointerConfigError(f"unknown environment: {environment}")
        return rule


@dataclass(frozen=True)
class CheckpointerResolution:
    enabled: bool
    backend: str
    checkpointer: Any
    environment: str
    dsn: str | None
    path: str | None
    ttl_seconds: int
    namespace_keys: tuple[str, ...]
    reason: str
    policy_version: str

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "backend": self.backend,
            "environment": self.environment,
            "dsn": self.dsn,
            "path": self.path,
            "ttl_seconds": self.ttl_seconds,
            "namespace_keys": list(self.namespace_keys),
            "reason": self.reason,
            "policy_version": self.policy_version,
            "checkpointer_type": type(self.checkpointer).__name__ if self.checkpointer is not None else None,
        }


@dataclass(frozen=True)
class StateContractReport:
    ok: bool
    fields: tuple[str, ...]
    append_only: tuple[str, ...]
    last_write_wins: tuple[str, ...]
    node_contracts: tuple[str, ...]
    errors: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "fields": list(self.fields),
            "append_only": list(self.append_only),
            "last_write_wins": list(self.last_write_wins),
            "node_contracts": list(self.node_contracts),
            "errors": list(self.errors),
        }


def default_policy_path() -> Path:
    return Path(__file__).resolve().parents[1] / "config" / "state_checkpointer_policy.yaml"


def checkpointer_enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    """Return True only when MIDPLANE_CHECKPOINTER_ENABLED is an explicit on value."""

    source = os.environ if env is None else env
    return str(source.get(FEATURE_FLAG, "")).strip().lower() in _TRUTHY


def load_state_checkpointer_policy(path: str | Path | None = None) -> StateCheckpointerPolicy:
    policy_path = Path(path) if path is not None else default_policy_path()
    if not policy_path.is_file():
        raise CheckpointerConfigError(f"checkpointer policy file is missing: {policy_path}")
    try:
        document = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise CheckpointerConfigError(f"checkpointer policy is not valid YAML: {exc}") from exc
    return parse_state_checkpointer_policy(document)


def parse_state_checkpointer_policy(document: object) -> StateCheckpointerPolicy:
    if not isinstance(document, dict):
        raise CheckpointerConfigError("checkpointer policy must be a mapping")
    _reject_unknown(document, _TOP_LEVEL, "policy")
    schema_version = _require_str(document, "schema_version")
    if schema_version != SCHEMA_VERSION:
        raise CheckpointerConfigError(
            f"schema_version must be {SCHEMA_VERSION}, got {schema_version!r}"
        )
    policy_version = _require_str(document, "policy_version")
    enabled = _require_bool(document, "enabled")
    if enabled:
        raise CheckpointerConfigError("v0 checkpointer policy enabled must be false")
    fail_closed = _require_bool(document, "fail_closed")
    if not fail_closed:
        raise CheckpointerConfigError("v0 checkpointer policy fail_closed must be true")
    allowed_backends = _require_str_tuple(document, "allowed_backends")
    if allowed_backends != ALLOWED_BACKENDS:
        raise CheckpointerConfigError(
            "allowed_backends must be memory, sqlite, postgres in that order"
        )
    default_backend = _require_backend(document.get("default_backend"), allowed_backends, "default_backend")
    environments = _parse_environments(document.get("environments"), allowed_backends)
    retention = _parse_retention(document.get("retention"))
    namespace = _parse_namespace(document.get("namespace"))
    denylist = _require_str_tuple(document, "secret_field_denylist")
    if not denylist:
        raise CheckpointerConfigError("secret_field_denylist must not be empty")
    patterns = _require_str_tuple(document, "secret_field_patterns")
    if not patterns:
        raise CheckpointerConfigError("secret_field_patterns must not be empty")
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise CheckpointerConfigError(f"invalid secret field pattern {pattern!r}: {exc}") from exc
    return StateCheckpointerPolicy(
        schema_version=schema_version,
        policy_version=policy_version,
        enabled=enabled,
        fail_closed=fail_closed,
        allowed_backends=allowed_backends,
        default_backend=default_backend,
        environments=environments,
        memory_override_env=_require_str(document, "memory_override_env"),
        backend_env=_require_str(document, "backend_env"),
        sqlite_path_env=_require_str(document, "sqlite_path_env"),
        postgres_dsn_env=_require_str(document, "postgres_dsn_env"),
        postgres_dsn_fallback_env=_require_str(document, "postgres_dsn_fallback_env"),
        environment_env=_require_str(document, "environment_env"),
        secret_field_denylist=tuple(item.lower() for item in denylist),
        secret_field_patterns=patterns,
        retention=retention,
        namespace=namespace,
    )


def validate_state_contract(
    state_cls: type = MidPlaneState,
    node_contracts: Mapping[str, Mapping[str, type]] | None = None,
) -> StateContractReport:
    """Verify MidPlaneState fields, reducers, and NODE_CONTRACTS keys."""

    contracts = NODE_CONTRACTS if node_contracts is None else node_contracts
    errors: list[str] = []
    hints = _hints(state_cls)
    fields = tuple(hints)
    required = set(REQUIRED_STATE_FIELDS)
    present = set(fields)
    missing = [name for name in REQUIRED_STATE_FIELDS if name not in present]
    extra = sorted(present - required)
    for name in missing:
        errors.append(f"missing field: {name}")
    for name in extra:
        errors.append(f"undeclared state field: {name}")

    append_only: list[str] = []
    last_write_wins: list[str] = []
    for name in REQUIRED_STATE_FIELDS:
        if name not in hints:
            continue
        reducer = _reducer(hints[name])
        if name in APPEND_ONLY_FIELDS:
            if reducer is operator.add:
                append_only.append(name)
            else:
                errors.append(f"wrong reducer: {name} must use append-only operator.add")
        else:
            if reducer is None:
                last_write_wins.append(name)
            else:
                errors.append(f"wrong reducer: {name} must be last-write-wins")

    node_names = tuple(contracts)
    for node, contract in contracts.items():
        if not isinstance(contract, Mapping):
            errors.append(f"node contract {node} must be a mapping")
            continue
        for direction in ("reads", "writes"):
            typed = contract.get(direction)
            if typed is None:
                errors.append(f"node contract {node} is missing {direction}")
                continue
            keys = tuple(_hints(typed))
            for key in keys:
                if key not in required or key not in present:
                    errors.append(f"undeclared node {direction} key: {node}.{key}")

    return StateContractReport(
        ok=not errors,
        fields=fields,
        append_only=tuple(append_only),
        last_write_wins=tuple(last_write_wins),
        node_contracts=node_names,
        errors=tuple(errors),
    )


def resolve_checkpointer(
    env: Mapping[str, str] | None = None,
    policy: StateCheckpointerPolicy | None = None,
) -> CheckpointerResolution:
    """Return a deterministic checkpointer resolution.

    Flag off always yields MemorySaver. Flag on fails closed when the backend,
    environment, DSN, or path is invalid. Durable backends are resolved without
    opening a live database.
    """

    source = os.environ if env is None else env
    loaded = policy if policy is not None else load_state_checkpointer_policy()
    enabled = checkpointer_enabled_from_env(source)
    environment = _environment_name(source, loaded, required=enabled)
    if not enabled:
        return CheckpointerResolution(
            enabled=False,
            backend="memory",
            checkpointer=MemorySaver(),
            environment=environment,
            dsn=None,
            path=None,
            ttl_seconds=loaded.retention.ttl_seconds,
            namespace_keys=loaded.namespace.keys,
            reason="flag_off",
            policy_version=loaded.policy_version,
        )

    rule = loaded.rule_for(environment)
    raw_backend = str(source.get(loaded.backend_env, "")).strip().lower()
    backend = raw_backend or rule.default_backend or loaded.default_backend
    if backend not in loaded.allowed_backends:
        raise CheckpointerConfigError(f"unknown checkpointer backend: {backend}")

    if backend == "memory":
        if not rule.allow_memory and not _truthy(source.get(loaded.memory_override_env, "")):
            raise CheckpointerConfigError(
                "memory checkpointer is disallowed in production without "
                f"{loaded.memory_override_env}"
            )
        if rule.require_durable and not _truthy(source.get(loaded.memory_override_env, "")):
            raise CheckpointerConfigError(
                "production requires a durable checkpointer backend unless "
                f"{loaded.memory_override_env} is set"
            )
        return CheckpointerResolution(
            enabled=True,
            backend="memory",
            checkpointer=MemorySaver(),
            environment=environment,
            dsn=None,
            path=None,
            ttl_seconds=loaded.retention.ttl_seconds,
            namespace_keys=loaded.namespace.keys,
            reason="memory",
            policy_version=loaded.policy_version,
        )

    if backend == "sqlite":
        path = str(source.get(loaded.sqlite_path_env, "")).strip()
        if not path:
            raise CheckpointerConfigError(
                f"sqlite checkpointer requires {loaded.sqlite_path_env}"
            )
        return CheckpointerResolution(
            enabled=True,
            backend="sqlite",
            checkpointer=None,
            environment=environment,
            dsn=None,
            path=path,
            ttl_seconds=loaded.retention.ttl_seconds,
            namespace_keys=loaded.namespace.keys,
            reason="sqlite_resolved",
            policy_version=loaded.policy_version,
        )

    dsn = str(source.get(loaded.postgres_dsn_env, "")).strip()
    if not dsn:
        dsn = str(source.get(loaded.postgres_dsn_fallback_env, "")).strip()
    if not dsn:
        raise CheckpointerConfigError(
            f"postgres checkpointer requires {loaded.postgres_dsn_env}"
        )
    return CheckpointerResolution(
        enabled=True,
        backend="postgres",
        checkpointer=None,
        environment=environment,
        dsn=dsn,
        path=None,
        ttl_seconds=loaded.retention.ttl_seconds,
        namespace_keys=loaded.namespace.keys,
        reason="postgres_resolved",
        policy_version=loaded.policy_version,
    )


def scrub_checkpoint_payload(
    payload: object,
    policy: StateCheckpointerPolicy | None = None,
) -> object:
    """Return a copy of payload with denied secret and credential keys redacted."""

    loaded = policy if policy is not None else load_state_checkpointer_policy()
    compiled = tuple(re.compile(pattern) for pattern in loaded.secret_field_patterns)
    denylist = frozenset(loaded.secret_field_denylist)
    return _scrub(deepcopy(payload), denylist, compiled)


def _scrub(value: object, denylist: frozenset[str], patterns: tuple[re.Pattern[str], ...]) -> object:
    if isinstance(value, Mapping):
        cleaned: dict[Any, Any] = {}
        for key, item in value.items():
            if _denied_key(key, denylist, patterns):
                cleaned[key] = REDACTED
            else:
                cleaned[key] = _scrub(item, denylist, patterns)
        return cleaned
    if isinstance(value, list):
        return [_scrub(item, denylist, patterns) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub(item, denylist, patterns) for item in value)
    return value


def _denied_key(key: object, denylist: frozenset[str], patterns: tuple[re.Pattern[str], ...]) -> bool:
    name = str(key).strip().lower()
    if name in denylist:
        return True
    return any(pattern.search(str(key)) for pattern in patterns)


def _hints(cls: type) -> dict[str, Any]:
    try:
        return dict(get_type_hints(cls, include_extras=True))
    except Exception:
        annotations = getattr(cls, "__annotations__", None)
        if isinstance(annotations, dict):
            return dict(annotations)
        raise StateContractError(f"cannot read annotations from {cls!r}")


def _reducer(hint: object) -> object | None:
    if get_origin(hint) is Annotated:
        args = get_args(hint)
        if len(args) >= 2:
            return args[1]
    return None


def _environment_name(
    source: Mapping[str, str],
    policy: StateCheckpointerPolicy,
    *,
    required: bool,
) -> str:
    raw = str(source.get(policy.environment_env, "")).strip().lower()
    if not raw:
        return "local"
    mapped = _ENV_ALIASES.get(raw)
    if mapped is None:
        if required:
            raise CheckpointerConfigError(f"unknown environment: {raw}")
        return "local"
    return mapped


def _parse_environments(
    raw: object, allowed_backends: tuple[str, ...]
) -> dict[str, EnvironmentBackendRule]:
    if not isinstance(raw, dict):
        raise CheckpointerConfigError("environments must be a mapping")
    _reject_unknown(raw, frozenset(ENVIRONMENTS), "environments")
    parsed: dict[str, EnvironmentBackendRule] = {}
    for name in ENVIRONMENTS:
        entry = raw.get(name)
        if not isinstance(entry, dict):
            raise CheckpointerConfigError(f"environments.{name} must be a mapping")
        _reject_unknown(entry, _ENVIRONMENT_KEYS, f"environments.{name}")
        parsed[name] = EnvironmentBackendRule(
            default_backend=_require_backend(
                entry.get("default_backend"), allowed_backends, f"environments.{name}.default_backend"
            ),
            allow_memory=_require_bool(entry, "allow_memory"),
            require_durable=_require_bool(entry, "require_durable"),
        )
    production = parsed["production"]
    if production.allow_memory:
        raise CheckpointerConfigError("production.allow_memory must be false")
    if not production.require_durable:
        raise CheckpointerConfigError("production.require_durable must be true")
    return parsed


def _parse_retention(raw: object) -> RetentionBounds:
    if not isinstance(raw, dict):
        raise CheckpointerConfigError("retention must be a mapping")
    _reject_unknown(raw, _RETENTION_KEYS, "retention")
    ttl = _require_int(raw, "ttl_seconds")
    minimum = _require_int(raw, "min_ttl_seconds")
    maximum = _require_int(raw, "max_ttl_seconds")
    if minimum <= 0 or maximum < minimum:
        raise CheckpointerConfigError("retention TTL bounds are invalid")
    if ttl < minimum or ttl > maximum:
        raise CheckpointerConfigError("retention.ttl_seconds is outside the allowed bounds")
    return RetentionBounds(ttl_seconds=ttl, min_ttl_seconds=minimum, max_ttl_seconds=maximum)


def _parse_namespace(raw: object) -> NamespacePolicy:
    if not isinstance(raw, dict):
        raise CheckpointerConfigError("namespace must be a mapping")
    _reject_unknown(raw, _NAMESPACE_KEYS, "namespace")
    keys = _require_str_tuple(raw, "keys")
    isolate_by = _require_str_tuple(raw, "isolate_by")
    if keys != ("thread_id", "run_id") or isolate_by != ("thread_id", "run_id"):
        raise CheckpointerConfigError("namespace keys and isolate_by must be thread_id, run_id")
    require_thread_id = _require_bool(raw, "require_thread_id")
    fail_on_run_id_mismatch = _require_bool(raw, "fail_on_run_id_mismatch")
    if not require_thread_id or not fail_on_run_id_mismatch:
        raise CheckpointerConfigError("namespace isolation flags must stay true in v0")
    return NamespacePolicy(
        keys=keys,
        isolate_by=isolate_by,
        require_thread_id=require_thread_id,
        fail_on_run_id_mismatch=fail_on_run_id_mismatch,
    )


def _reject_unknown(document: Mapping, allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(document) - allowed)
    if unknown:
        raise CheckpointerConfigError(f"unknown {label} keys: {', '.join(unknown)}")
    missing = sorted(allowed - set(document))
    if missing:
        raise CheckpointerConfigError(f"missing {label} keys: {', '.join(missing)}")


def _require_str(document: Mapping, key: str) -> str:
    value = document.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CheckpointerConfigError(f"{key} must be a non-empty string")
    return value.strip()


def _require_bool(document: Mapping, key: str) -> bool:
    value = document.get(key)
    if not isinstance(value, bool):
        raise CheckpointerConfigError(f"{key} must be a boolean")
    return value


def _require_int(document: Mapping, key: str) -> int:
    value = document.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise CheckpointerConfigError(f"{key} must be an integer")
    return value


def _require_str_tuple(document: Mapping, key: str) -> tuple[str, ...]:
    value = document.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise CheckpointerConfigError(f"{key} must be a list of non-empty strings")
    return tuple(item.strip() for item in value)


def _require_backend(value: object, allowed: tuple[str, ...], label: str) -> str:
    if not isinstance(value, str) or value.strip().lower() not in allowed:
        raise CheckpointerConfigError(f"{label} must be one of {', '.join(allowed)}")
    return value.strip().lower()


def _truthy(value: object) -> bool:
    return str(value).strip().lower() in _TRUTHY
