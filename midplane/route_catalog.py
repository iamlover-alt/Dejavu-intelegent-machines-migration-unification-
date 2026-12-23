"""Versioned model catalog and route-table contract v0.

The contract is docs/architecture/model-routing-v0.md. Loading the table does
not switch the graph. MIDPLANE_ROUTE_CATALOG defaults off. External rows stay
placeholder, and PLACEHOLDER caps are not guessed. This module does not call a
provider, write an episode, or touch trading or training export.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

import yaml

SCHEMA_VERSION = "route-table/v0"
PLACEHOLDER = "PLACEHOLDER"
POLICY_NAME = "catalog_v0"
_TRUTHY = frozenset({"1", "true", "yes"})
_STATUSES = frozenset({"active", "placeholder", "disabled"})
_FALLBACK_ON = frozenset({"timeout", "provider_error", "unparseable"})
_ESCALATE_ON = frozenset({"low_confidence", "high_impact"})
_TOP_LEVEL = frozenset({"schema_version", "catalog_version", "models", "task_policies"})
_MODEL_KEYS = frozenset(
    {
        "id",
        "provider",
        "local",
        "task_types",
        "cost_rank",
        "latency_rank",
        "max_context_tokens",
        "supports_json",
        "status",
    }
)
_POLICY_KEYS = frozenset(
    {
        "max_cost_usd",
        "max_latency_ms",
        "min_confidence",
        "high_impact",
        "fallback_on",
        "escalate_on",
    }
)
_DECIMAL = re.compile(r"(?:0|[1-9]\d*)(?:\.\d+)?")
_BUDGET_KEYS = ("max_cost", "max_latency_ms", "min_confidence")


class RouteCatalogError(ValueError):
    """The route table failed validation, or a decision input is unusable."""


def route_catalog_enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    """True only for MIDPLANE_ROUTE_CATALOG values 1, true, or yes.

    Comparison is case-insensitive after stripping. Missing and every other
    value, including "on", leave the catalog off.
    """

    source = os.environ if env is None else env
    raw = source.get("MIDPLANE_ROUTE_CATALOG", "")
    if raw is None:
        return False
    return str(raw).strip().lower() in _TRUTHY


def default_route_table_path() -> Path:
    return Path(__file__).resolve().parents[1] / "config" / "route_table.yaml"


@dataclass(frozen=True)
class ModelEntry:
    id: str
    provider: str
    local: bool
    task_types: tuple[str, ...]
    cost_rank: int
    latency_rank: int
    max_context_tokens: int | str
    supports_json: bool
    status: str


@dataclass(frozen=True)
class TaskPolicy:
    max_cost_usd: str
    max_latency_ms: int | str
    min_confidence: float
    high_impact: bool
    fallback_on: tuple[str, ...]
    escalate_on: tuple[str, ...]


@dataclass(frozen=True)
class RouteCatalog:
    schema_version: str
    catalog_version: str
    models: tuple[ModelEntry, ...]
    task_policies: Mapping[str, TaskPolicy]

    def task_policy(self, task_type: str) -> TaskPolicy | None:
        return self.task_policies.get(task_type)

    def eligible(self, task_type: str) -> tuple[ModelEntry, ...]:
        """Active models whose task_types list this task. File order."""

        return tuple(
            model
            for model in self.models
            if model.status == "active" and task_type in model.task_types
        )


def load_route_catalog(path: Path | str | None = None) -> RouteCatalog:
    """Load and validate the route table. The default path is config/route_table.yaml."""

    source = Path(path) if path is not None else default_route_table_path()
    if not source.is_file():
        raise RouteCatalogError(f"route table not found: {source}")
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise RouteCatalogError(f"route table not readable: {source}") from exc
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RouteCatalogError(f"route table is not valid YAML: {source}") from exc
    if not isinstance(document, Mapping):
        raise RouteCatalogError("route table must be a mapping")
    return parse_route_catalog(document)


def parse_route_catalog(document: Mapping) -> RouteCatalog:
    """Validate a route-table mapping. Does not read the filesystem."""

    if not isinstance(document, Mapping):
        raise RouteCatalogError("route table must be a mapping")
    extra = set(document) - _TOP_LEVEL
    if extra:
        raise RouteCatalogError(f"unknown route table fields: {sorted(extra)}")
    schema_version = document.get("schema_version")
    if schema_version != SCHEMA_VERSION:
        raise RouteCatalogError(f"schema_version must be {SCHEMA_VERSION}")
    catalog_version = _token(document.get("catalog_version"), "catalog_version")
    models = _models(document.get("models"))
    policies = _policies(document.get("task_policies"))
    missing: list[str] = []
    for model in models:
        for task_type in model.task_types:
            if task_type not in policies:
                missing.append(f"{model.id}:{task_type}")
    if missing:
        raise RouteCatalogError("task_policies missing " + ", ".join(missing))
    return RouteCatalog(
        schema_version=SCHEMA_VERSION,
        catalog_version=catalog_version,
        models=models,
        task_policies=MappingProxyType(policies),
    )


class CatalogRoutingPolicy:
    """Rank active catalog models by cost, then latency, then id.

    `table` satisfies RoutingPolicy. Rows come from the bound catalog, so a
    caller can pass the legacy fixture or an empty mapping and still select
    from this catalog. Pass `priors` to apply the NodeOS bonus from
    midplane.routing.choose_model. choose_model itself does not forward priors.
    """

    def __init__(self, catalog: RouteCatalog) -> None:
        if not isinstance(catalog, RouteCatalog):
            raise RouteCatalogError("catalog must be a RouteCatalog")
        self.catalog = catalog

    def choose(
        self,
        task_type: str,
        budget: Mapping,
        table: Mapping,
        priors: Mapping | None = None,
    ) -> dict:
        if not isinstance(task_type, str):
            raise RouteCatalogError("task_type must be a string")
        if not isinstance(table, Mapping):
            raise RouteCatalogError("table must be a mapping")
        criteria = _criteria(task_type, budget)
        ranked = _rank(self.catalog.eligible(task_type), priors)
        policy = self.catalog.task_policy(task_type)
        decision = {
            "kind": "route",
            "task_type": task_type,
            "primary": ranked[0].id if ranked else None,
            "fallback": ranked[1].id if len(ranked) > 1 else None,
            "criteria": criteria,
            "catalog_version": self.catalog.catalog_version,
            "policy": _policy_metadata(self.catalog, task_type, ranked, policy),
        }
        if not ranked:
            decision["error"] = "no_eligible_model"
        return decision


def evaluate_step_outcome(
    route_decision: Mapping,
    *,
    confidence: object,
    error_kind: str | None = None,
) -> dict:
    """Return accept, fallback, or escalate for one model attempt.

    Order is the contract in docs/architecture/model-routing-v0.md: a missing
    route, then a configured fallback error, then any other error, then the
    task-policy confidence and high-impact gates.
    """

    if not isinstance(route_decision, Mapping):
        raise RouteCatalogError("route_decision must be a mapping")
    primary = route_decision.get("primary")
    if route_decision.get("error") == "no_eligible_model" or not _model_id(primary):
        return {"action": "escalate", "reason": "no_eligible_model"}

    meta = route_decision.get("policy")
    if not isinstance(meta, Mapping):
        return {"action": "escalate", "reason": "missing_task_policy"}
    fallback_on = _reason_list(meta.get("fallback_on"), _FALLBACK_ON)
    kind = _error_kind(error_kind)
    if kind is not None:
        if kind in fallback_on and _distinct_fallback(route_decision, primary):
            return {"action": "fallback", "reason": kind}
        if kind in fallback_on:
            return {"action": "escalate", "reason": "fallback_unavailable"}
        return {"action": "escalate", "reason": "unhandled_error"}

    threshold = meta.get("min_confidence")
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        return {"action": "escalate", "reason": "missing_task_policy"}
    if not math.isfinite(float(threshold)):
        return {"action": "escalate", "reason": "missing_task_policy"}

    score = _confidence_score(confidence)
    if score is None:
        return {"action": "escalate", "reason": "invalid_confidence"}
    escalate_on = _reason_list(meta.get("escalate_on"), _ESCALATE_ON)
    if "low_confidence" in escalate_on and score < float(threshold):
        return {"action": "escalate", "reason": "low_confidence"}
    if meta.get("high_impact") is True and "high_impact" in escalate_on:
        return {"action": "escalate", "reason": "high_impact"}
    return {"action": "accept", "reason": "accepted"}


def _rank(models: tuple[ModelEntry, ...], priors: Mapping | None) -> tuple[ModelEntry, ...]:
    if priors is not None and not isinstance(priors, Mapping):
        raise RouteCatalogError("priors must be a mapping")

    def sort_key(model: ModelEntry) -> tuple:
        return (
            float(model.cost_rank) - _prior_bonus(priors, model.id),
            model.latency_rank,
            model.id,
        )

    return tuple(sorted(models, key=sort_key))


def _prior_bonus(priors: Mapping | None, model_id: str) -> float:
    """precision / (1 + max(expected_free_energy, 0)), else 0.

    Same bonus midplane.routing.choose_model subtracts from cost_rank.
    """

    if not priors:
        return 0.0
    signal = priors.get(model_id) or {}
    if not signal:
        return 0.0
    if not isinstance(signal, Mapping):
        raise RouteCatalogError(f"prior for {model_id} must be a mapping")
    try:
        free_energy = float(signal.get("expected_free_energy", 0.0))
        precision = float(signal.get("precision", 0.0))
    except (TypeError, ValueError) as exc:
        raise RouteCatalogError(f"prior for {model_id} must use numeric signals") from exc
    if not math.isfinite(free_energy) or not math.isfinite(precision):
        raise RouteCatalogError(f"prior for {model_id} must use finite signals")
    return precision / (1.0 + max(free_energy, 0.0))


def _criteria(task_type: str, budget: Mapping) -> dict:
    if not isinstance(budget, Mapping):
        raise RouteCatalogError("budget must be a mapping")
    missing = [key for key in _BUDGET_KEYS if key not in budget]
    if missing:
        raise RouteCatalogError("budget missing " + ", ".join(missing))
    return {
        "task_type": task_type,
        "cost": budget["max_cost"],
        "latency": budget["max_latency_ms"],
        "confidence": budget["min_confidence"],
    }


def _policy_metadata(
    catalog: RouteCatalog,
    task_type: str,
    ranked: tuple[ModelEntry, ...],
    policy: TaskPolicy | None,
) -> dict:
    body = {
        "name": POLICY_NAME,
        "schema_version": catalog.schema_version,
        "catalog_version": catalog.catalog_version,
        "task_type": task_type,
        "min_confidence": None,
        "high_impact": False,
        "max_cost_usd": None,
        "max_latency_ms": None,
        "fallback_on": [],
        "escalate_on": [],
        "ranked": [model.id for model in ranked],
    }
    if policy is None:
        return body
    body["min_confidence"] = policy.min_confidence
    body["high_impact"] = policy.high_impact
    body["max_cost_usd"] = policy.max_cost_usd
    body["max_latency_ms"] = policy.max_latency_ms
    body["fallback_on"] = list(policy.fallback_on)
    body["escalate_on"] = list(policy.escalate_on)
    return body


def _distinct_fallback(route_decision: Mapping, primary: object) -> bool:
    fallback = route_decision.get("fallback")
    return _model_id(fallback) is not None and fallback != primary


def _model_id(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _error_kind(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return "unhandled_error"
    text = value.strip()
    return text or None


def _reason_list(value: object, allowed: frozenset[str]) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str) and item in allowed)


def _confidence_score(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        return None
    return number


def _models(value: object) -> tuple[ModelEntry, ...]:
    rows = _row_list(value, "models")
    parsed: list[ModelEntry] = []
    seen: set[str] = set()
    for row in rows:
        _unknown(row, _MODEL_KEYS, "model")
        model_id = _token(row.get("id"), "model id")
        if model_id in seen:
            raise RouteCatalogError(f"duplicate model id {model_id}")
        seen.add(model_id)
        parsed.append(
            ModelEntry(
                id=model_id,
                provider=_token(row.get("provider"), f"{model_id} provider"),
                local=_bool(row.get("local"), f"{model_id} local"),
                task_types=_task_types(row.get("task_types"), model_id),
                cost_rank=_rank_value(row.get("cost_rank"), f"{model_id} cost_rank"),
                latency_rank=_rank_value(row.get("latency_rank"), f"{model_id} latency_rank"),
                max_context_tokens=_positive_or_placeholder(
                    row.get("max_context_tokens"),
                    f"{model_id} max_context_tokens",
                ),
                supports_json=_bool(row.get("supports_json"), f"{model_id} supports_json"),
                status=_status(row.get("status"), model_id),
            )
        )
    return tuple(parsed)


def _policies(value: object) -> dict[str, TaskPolicy]:
    if not isinstance(value, Mapping):
        raise RouteCatalogError("task_policies must be a mapping")
    parsed: dict[str, TaskPolicy] = {}
    for raw_name, row in value.items():
        name = _token(raw_name, "task policy name")
        if not isinstance(row, Mapping):
            raise RouteCatalogError(f"{name} task policy must be a mapping")
        _unknown(row, _POLICY_KEYS, f"{name} task policy")
        parsed[name] = TaskPolicy(
            max_cost_usd=_money_or_placeholder(row.get("max_cost_usd"), f"{name} max_cost_usd"),
            max_latency_ms=_positive_or_placeholder(row.get("max_latency_ms"), f"{name} max_latency_ms"),
            min_confidence=_confidence(row.get("min_confidence"), name),
            high_impact=_bool(row.get("high_impact"), f"{name} high_impact"),
            fallback_on=_subset(row.get("fallback_on"), _FALLBACK_ON, f"{name} fallback_on"),
            escalate_on=_subset(row.get("escalate_on"), _ESCALATE_ON, f"{name} escalate_on"),
        )
    return parsed


def _row_list(value: object, label: str) -> list[Mapping]:
    if not isinstance(value, list):
        raise RouteCatalogError(f"{label} must be a list")
    rows: list[Mapping] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise RouteCatalogError(f"{label} entries must be mappings")
        rows.append(item)
    return rows


def _unknown(row: Mapping, allowed: frozenset[str], label: str) -> None:
    extra = set(row) - allowed
    if extra:
        raise RouteCatalogError(f"unknown {label} fields: {sorted(extra)}")


def _token(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise RouteCatalogError(f"{label} must be a non-empty string")
    return value


def _bool(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise RouteCatalogError(f"{label} must be a bool")
    return value


def _status(value: object, label: str) -> str:
    if not isinstance(value, str) or value not in _STATUSES:
        raise RouteCatalogError(f"{label} status must be active, placeholder, or disabled")
    return value


def _rank_value(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RouteCatalogError(f"{label} must be an int >= 0")
    return value


def _positive_or_placeholder(value: object, label: str) -> int | str:
    if isinstance(value, str) and value.strip() == PLACEHOLDER:
        return PLACEHOLDER
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RouteCatalogError(f"{label} must be an int > 0 or {PLACEHOLDER}")
    return value


def _money_or_placeholder(value: object, label: str) -> str:
    if isinstance(value, str):
        text = value.strip()
        if text == PLACEHOLDER:
            return PLACEHOLDER
        if _DECIMAL.fullmatch(text):
            try:
                parsed = Decimal(text)
            except InvalidOperation as exc:
                raise RouteCatalogError(f"{label} must be a decimal string or {PLACEHOLDER}") from exc
            if parsed.is_finite() and parsed >= 0:
                return text
    raise RouteCatalogError(f"{label} must be a decimal string or {PLACEHOLDER}")


def _confidence(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RouteCatalogError(f"{label} min_confidence must be a float in [0, 1]")
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        raise RouteCatalogError(f"{label} min_confidence must be a float in [0, 1]")
    return number


def _task_types(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise RouteCatalogError(f"{label} task_types must be a non-empty list")
    seen: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or item != item.strip():
            raise RouteCatalogError(f"{label} task_types must be non-empty strings")
        if item in seen:
            raise RouteCatalogError(f"{label} task_types has a duplicate {item}")
        seen.append(item)
    return tuple(seen)


def _subset(value: object, allowed: frozenset[str], label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise RouteCatalogError(f"{label} must be a list")
    seen: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in allowed:
            allowed_text = ", ".join(sorted(allowed))
            raise RouteCatalogError(f"{label} values must be one of: {allowed_text}")
        if item in seen:
            raise RouteCatalogError(f"{label} has a duplicate {item}")
        seen.append(item)
    return tuple(seen)
