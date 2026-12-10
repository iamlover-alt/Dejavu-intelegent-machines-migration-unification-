"""Per-run cost from a versioned price table.

Pure: no network, no clocks, Decimal only. A PLACEHOLDER rate is not guessed.
The contract is docs/architecture/run-cost.md. This module does not write
episodes and does not replace the float estimate in midplane.models.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from pathlib import Path
from typing import Mapping, Sequence

import yaml

CURRENCY = "USD"
QUANTUM = Decimal("0.00000001")
MILLION = Decimal(1_000_000)
PLACEHOLDER = "PLACEHOLDER"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DECIMAL = re.compile(r"\d+(\.\d+)?")
_KINDS = frozenset({"llm", "tool", "compute"})
_TOP_LEVEL = frozenset({"version", "effective_date", "currency", "models", "tools", "compute"})
_MODEL_KEYS = frozenset(
    {
        "provider",
        "model",
        "local",
        "input_usd_per_million",
        "output_usd_per_million",
        "cached_usd_per_million",
        "note",
    }
)
_TOOL_KEYS = frozenset({"name", "local", "usd_per_call", "note"})
_COMPUTE_KEYS = frozenset({"name", "local", "unit", "usd_per_unit", "note"})


class PriceTableError(ValueError):
    """The price table is missing a required field or has a rate we will not parse."""


def default_price_table_path() -> Path:
    return Path(__file__).resolve().parents[1] / "config" / "price_table.yaml"


@dataclass(frozen=True)
class ModelRate:
    provider: str
    model: str
    local: bool
    input_usd_per_million: Decimal | None
    output_usd_per_million: Decimal | None
    cached_usd_per_million: Decimal | None
    note: str


@dataclass(frozen=True)
class UnitRate:
    name: str
    local: bool
    usd_per_unit: Decimal | None
    unit: str
    note: str


@dataclass(frozen=True)
class PriceTable:
    version: str
    effective_date: str
    currency: str
    models: tuple[ModelRate, ...]
    tools: tuple[UnitRate, ...]
    compute: tuple[UnitRate, ...]

    def model_rate(self, provider: str, model: str) -> ModelRate | None:
        for entry in self.models:
            if entry.provider == provider and entry.model == model:
                return entry
        return None

    def tool_rate(self, name: str) -> UnitRate | None:
        for entry in self.tools:
            if entry.name == name:
                return entry
        return None

    def compute_rate(self, name: str) -> UnitRate | None:
        for entry in self.compute:
            if entry.name == name:
                return entry
        return None


@dataclass(frozen=True)
class UsageRecord:
    provider: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    kind: str = "llm"
    name: str = ""
    quantity: Decimal | None = None
    local: bool = False

    def __post_init__(self) -> None:
        if self.kind not in _KINDS:
            raise ValueError("kind must be llm, tool, or compute")
        for field in ("input_tokens", "output_tokens", "cached_tokens"):
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field} must be a non-negative int")
        if not isinstance(self.local, bool):
            raise ValueError("local must be a bool")
        if self.quantity is not None:
            if isinstance(self.quantity, float) or not isinstance(self.quantity, Decimal):
                raise ValueError("quantity must be Decimal")
            if not self.quantity.is_finite() or self.quantity < 0:
                raise ValueError("quantity must be >= 0")


@dataclass(frozen=True)
class LineCost:
    kind: str
    provider: str
    model: str
    name: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    quantity: Decimal | None
    unit: str
    local: bool
    cost_usd: Decimal | None
    reason: str | None


@dataclass(frozen=True)
class ModelRollup:
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    calls: int
    local: bool
    cost_usd: Decimal | None


@dataclass(frozen=True)
class RunCost:
    currency: str
    price_table_version: str
    price_table_effective_date: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cost_usd: Decimal | None
    incomplete: bool
    reasons: tuple[str, ...]
    cost_breakdown: tuple[LineCost, ...]
    by_model: tuple[ModelRollup, ...]


def load_price_table(path: Path | str | None = None) -> PriceTable:
    source = Path(path) if path is not None else default_price_table_path()
    if not source.is_file():
        raise PriceTableError(f"price table not found: {source}")
    document = yaml.safe_load(source.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise PriceTableError("price table must be a mapping")
    return parse_price_table(document)


def parse_price_table(document: Mapping) -> PriceTable:
    extra = set(document) - _TOP_LEVEL
    if extra:
        raise PriceTableError(f"unknown price table fields: {sorted(extra)}")
    version = document.get("version")
    if not isinstance(version, str) or not version.strip():
        raise PriceTableError("version must be a non-empty string")
    effective = _effective_date(document.get("effective_date"))
    currency = document.get("currency")
    if currency != CURRENCY:
        raise PriceTableError(f"currency must be {CURRENCY}")
    models = _models(document.get("models"))
    tools = _units(document.get("tools"), "tools", "usd_per_call", "call", _TOOL_KEYS)
    compute = _units(document.get("compute"), "compute", "usd_per_unit", None, _COMPUTE_KEYS)
    return PriceTable(
        version=version.strip(),
        effective_date=effective,
        currency=CURRENCY,
        models=models,
        tools=tools,
        compute=compute,
    )


def compute_run_cost(records: Sequence[UsageRecord | Mapping], table: PriceTable) -> RunCost:
    """Price one run. Unknown and PLACEHOLDER rates leave cost_usd null."""

    usage = tuple(_coerce_usage(item) for item in records)
    lines = tuple(_price_line(item, table) for item in usage)
    reasons: list[str] = []
    for line in lines:
        if line.reason and line.reason not in reasons:
            reasons.append(line.reason)
    priced = [line.cost_usd for line in lines if line.cost_usd is not None]
    incomplete = any(line.cost_usd is None for line in lines)
    if incomplete:
        total = None
    elif not priced:
        total = _money(Decimal(0))
    else:
        total = _money(sum(priced, Decimal(0)))
    llm_lines = [line for line in lines if line.kind == "llm"]
    return RunCost(
        currency=table.currency,
        price_table_version=table.version,
        price_table_effective_date=table.effective_date,
        input_tokens=sum(line.input_tokens for line in llm_lines),
        output_tokens=sum(line.output_tokens for line in llm_lines),
        cached_tokens=sum(line.cached_tokens for line in llm_lines),
        cost_usd=total,
        incomplete=incomplete,
        reasons=tuple(reasons),
        cost_breakdown=lines,
        by_model=_rollups(llm_lines),
    )


def episode_cost_fields(result: RunCost) -> dict:
    """JSON-ready fields to merge into episodes.cost after pull request #27.

    Decimals are strings. This dict has no total_usd and is not written here.
    """

    return {
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "cached_tokens": result.cached_tokens,
        "cost_usd": _format_money(result.cost_usd),
        "currency": result.currency,
        "price_table_version": result.price_table_version,
        "price_table_effective_date": result.price_table_effective_date,
        "incomplete": result.incomplete,
        "reasons": list(result.reasons),
        "by_model": {
            f"{item.provider}/{item.model}": {
                "provider": item.provider,
                "model": item.model,
                "input_tokens": item.input_tokens,
                "output_tokens": item.output_tokens,
                "cached_tokens": item.cached_tokens,
                "calls": item.calls,
                "local": item.local,
                "cost_usd": _format_money(item.cost_usd),
            }
            for item in result.by_model
        },
        "cost_breakdown": [_line_dict(line) for line in result.cost_breakdown],
    }


def _line_dict(line: LineCost) -> dict:
    return {
        "kind": line.kind,
        "provider": line.provider,
        "model": line.model,
        "name": line.name,
        "input_tokens": line.input_tokens,
        "output_tokens": line.output_tokens,
        "cached_tokens": line.cached_tokens,
        "quantity": None if line.quantity is None else format(line.quantity, "f"),
        "unit": line.unit,
        "local": line.local,
        "cost_usd": _format_money(line.cost_usd),
        "reason": line.reason,
    }


def _price_line(record: UsageRecord, table: PriceTable) -> LineCost:
    if record.kind == "llm":
        cost, reason, local = _price_llm(record, table)
        return _line(record, cost, reason, local=local, quantity=None, unit="")
    if record.kind == "tool":
        quantity = record.quantity if record.quantity is not None else Decimal(1)
        cost, reason, local = _price_unit(
            record, table.tool_rate(record.name), "unknown_tool", quantity=quantity
        )
        return _line(record, cost, reason, local=local, quantity=quantity, unit="call")
    entry = table.compute_rate(record.name)
    cost, reason, local = _price_unit(
        record, entry, "unknown_compute", quantity=record.quantity
    )
    unit = entry.unit if entry is not None else ""
    return _line(record, cost, reason, local=local, quantity=record.quantity, unit=unit)


def _line(
    record: UsageRecord,
    cost: Decimal | None,
    reason: str | None,
    *,
    local: bool,
    quantity: Decimal | None,
    unit: str,
) -> LineCost:
    return LineCost(
        kind=record.kind,
        provider=record.provider,
        model=record.model,
        name=record.name,
        input_tokens=record.input_tokens,
        output_tokens=record.output_tokens,
        cached_tokens=record.cached_tokens,
        quantity=quantity,
        unit=unit,
        local=local,
        cost_usd=cost,
        reason=reason,
    )


def _price_llm(record: UsageRecord, table: PriceTable) -> tuple[Decimal | None, str | None, bool]:
    entry = table.model_rate(record.provider, record.model)
    local = record.local or (entry is not None and entry.local)
    if record.cached_tokens > record.input_tokens:
        return None, "invalid_usage", local
    if local:
        return _money(Decimal(0)), None, True
    if entry is None or not record.provider or not record.model:
        return None, "unknown_model", False
    uncached = record.input_tokens - record.cached_tokens
    rates: list[tuple[int, Decimal | None]] = []
    if uncached:
        rates.append((uncached, entry.input_usd_per_million))
    if record.cached_tokens:
        rates.append((record.cached_tokens, entry.cached_usd_per_million))
    if record.output_tokens:
        rates.append((record.output_tokens, entry.output_usd_per_million))
    if any(rate is None for _, rate in rates):
        return None, "price_unconfirmed", False
    total = sum((Decimal(count) * rate for count, rate in rates if rate is not None), Decimal(0))
    return _money(total / MILLION), None, False


def _price_unit(
    record: UsageRecord,
    entry: UnitRate | None,
    missing_reason: str,
    *,
    quantity: Decimal | None,
) -> tuple[Decimal | None, str | None, bool]:
    if not record.name or quantity is None:
        return None, "invalid_usage", False
    if entry is None:
        return None, missing_reason, False
    if entry.usd_per_unit is None:
        return None, "price_unconfirmed", entry.local
    return _money(quantity * entry.usd_per_unit), None, entry.local


def _rollups(lines: Sequence[LineCost]) -> tuple[ModelRollup, ...]:
    order: list[tuple[str, str]] = []
    buckets: dict[tuple[str, str], dict] = {}
    for line in lines:
        key = (line.provider, line.model)
        bucket = buckets.get(key)
        if bucket is None:
            order.append(key)
            bucket = {
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "calls": 0,
                "local": True,
                "cost": Decimal(0),
                "priced": True,
            }
            buckets[key] = bucket
        bucket["input_tokens"] += line.input_tokens
        bucket["output_tokens"] += line.output_tokens
        bucket["cached_tokens"] += line.cached_tokens
        bucket["calls"] += 1
        bucket["local"] = bucket["local"] and line.local
        if line.cost_usd is None:
            bucket["priced"] = False
        else:
            bucket["cost"] += line.cost_usd
    return tuple(
        ModelRollup(
            provider=provider,
            model=model,
            input_tokens=buckets[(provider, model)]["input_tokens"],
            output_tokens=buckets[(provider, model)]["output_tokens"],
            cached_tokens=buckets[(provider, model)]["cached_tokens"],
            calls=buckets[(provider, model)]["calls"],
            local=buckets[(provider, model)]["local"],
            cost_usd=_money(buckets[(provider, model)]["cost"]) if buckets[(provider, model)]["priced"] else None,
        )
        for provider, model in order
    )


def _coerce_usage(item: UsageRecord | Mapping) -> UsageRecord:
    if isinstance(item, UsageRecord):
        return item
    if not isinstance(item, Mapping):
        raise TypeError("usage record must be a UsageRecord or a mapping")
    quantity = item.get("quantity")
    return UsageRecord(
        provider=str(item.get("provider") or ""),
        model=str(item.get("model") or ""),
        input_tokens=_count(item.get("input_tokens", 0), "input_tokens"),
        output_tokens=_count(item.get("output_tokens", 0), "output_tokens"),
        cached_tokens=_count(item.get("cached_tokens", 0), "cached_tokens"),
        kind=str(item.get("kind") or "llm"),
        name=str(item.get("name") or ""),
        quantity=None if quantity is None else _quantity(quantity),
        local=_flag(item.get("local", False)),
    )


def _count(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative int")
    return value


def _flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("local must be a bool")
    return value


def _quantity(value: object) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError("quantity must be a Decimal, int, or decimal string")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("quantity must be >= 0")
        return Decimal(value)
    if isinstance(value, Decimal):
        if not value.is_finite() or value < 0:
            raise ValueError("quantity must be >= 0")
        return value
    if isinstance(value, str) and _DECIMAL.fullmatch(value.strip()):
        return Decimal(value.strip())
    raise ValueError("quantity must be a Decimal, int, or decimal string")


def _models(value: object) -> tuple[ModelRate, ...]:
    rows = _row_list(value, "models")
    parsed: list[ModelRate] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        _unknown_keys(row, _MODEL_KEYS, "model")
        provider = _required_str(row, "provider", "model")
        model = _required_str(row, "model", "model")
        key = (provider, model)
        if key in seen:
            raise PriceTableError(f"duplicate model {provider}/{model}")
        seen.add(key)
        parsed.append(
            ModelRate(
                provider=provider,
                model=model,
                local=_required_bool(row, "local", f"{provider}/{model}"),
                input_usd_per_million=_rate(row.get("input_usd_per_million"), f"{provider}/{model} input"),
                output_usd_per_million=_rate(row.get("output_usd_per_million"), f"{provider}/{model} output"),
                cached_usd_per_million=_rate(row.get("cached_usd_per_million"), f"{provider}/{model} cached"),
                note=_note(row),
            )
        )
    return tuple(parsed)


def _units(
    value: object,
    label: str,
    rate_field: str,
    default_unit: str | None,
    allowed: frozenset[str],
) -> tuple[UnitRate, ...]:
    rows = _row_list(value, label)
    parsed: list[UnitRate] = []
    seen: set[str] = set()
    for row in rows:
        _unknown_keys(row, allowed, label)
        name = _required_str(row, "name", label)
        if name in seen:
            raise PriceTableError(f"duplicate {label} name {name}")
        seen.add(name)
        if default_unit is None:
            unit = _required_str(row, "unit", name)
        else:
            unit = default_unit
        parsed.append(
            UnitRate(
                name=name,
                local=_required_bool(row, "local", name),
                usd_per_unit=_rate(row.get(rate_field), f"{name} {rate_field}"),
                unit=unit,
                note=_note(row),
            )
        )
    return tuple(parsed)


def _row_list(value: object, label: str) -> list[Mapping]:
    if value is None:
        raise PriceTableError(f"{label} is required")
    if not isinstance(value, list):
        raise PriceTableError(f"{label} must be a list")
    rows: list[Mapping] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise PriceTableError(f"{label} entries must be mappings")
        rows.append(item)
    return rows


def _unknown_keys(row: Mapping, allowed: frozenset[str], label: str) -> None:
    extra = set(row) - allowed
    if extra:
        raise PriceTableError(f"unknown {label} fields: {sorted(extra)}")


def _required_str(row: Mapping, field: str, label: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value.strip():
        raise PriceTableError(f"{label} {field} must be a non-empty string")
    return value.strip()


def _required_bool(row: Mapping, field: str, label: str) -> bool:
    if field not in row or not isinstance(row.get(field), bool):
        raise PriceTableError(f"{label} {field} must be a bool")
    return bool(row[field])


def _note(row: Mapping) -> str:
    value = row.get("note", "")
    if not isinstance(value, str):
        raise PriceTableError("note must be a string")
    return value.strip()


def _effective_date(value: object) -> str:
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str) and _DATE.fullmatch(value.strip()):
        try:
            date.fromisoformat(value.strip())
        except ValueError as exc:
            raise PriceTableError("effective_date must be YYYY-MM-DD") from exc
        return value.strip()
    raise PriceTableError("effective_date must be a quoted YYYY-MM-DD")


def _rate(value: object, label: str) -> Decimal | None:
    if isinstance(value, bool) or isinstance(value, float):
        raise PriceTableError(f"{label} must be a quoted decimal string or PLACEHOLDER")
    if isinstance(value, int):
        if value < 0:
            raise PriceTableError(f"{label} must be >= 0")
        return Decimal(value)
    if not isinstance(value, str):
        raise PriceTableError(f"{label} must be a quoted decimal string or PLACEHOLDER")
    text = value.strip()
    if text.upper() == PLACEHOLDER:
        return None
    if not _DECIMAL.fullmatch(text):
        raise PriceTableError(f"{label} must be a quoted decimal string or PLACEHOLDER")
    try:
        parsed = Decimal(text)
    except InvalidOperation as exc:
        raise PriceTableError(f"{label} must be a quoted decimal string or PLACEHOLDER") from exc
    if not parsed.is_finite() or parsed < 0:
        raise PriceTableError(f"{label} must be >= 0")
    return parsed


def _money(value: Decimal) -> Decimal:
    return value.quantize(QUANTUM, rounding=ROUND_HALF_EVEN)


def _format_money(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(_money(value), "f")
