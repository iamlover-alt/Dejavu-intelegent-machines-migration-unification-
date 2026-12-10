"""Per-run cost calculator. Rates in the fixture are examples, not invoices."""

from __future__ import annotations

from decimal import Decimal

import pytest

from midplane.cost import (
    PriceTable,
    PriceTableError,
    UsageRecord,
    compute_run_cost,
    default_price_table_path,
    episode_cost_fields,
    load_price_table,
    parse_price_table,
)


def _table(**rates: str) -> PriceTable:
    input_rate = rates.get("input_rate", "2")
    output_rate = rates.get("output_rate", "8")
    cached_rate = rates.get("cached_rate", "0.5")
    return parse_price_table(
        {
            "version": "fixture-v1",
            "effective_date": "2026-12-10",
            "currency": "USD",
            "models": [
                {
                    "provider": "example",
                    "model": "example-model",
                    "local": False,
                    "input_usd_per_million": input_rate,
                    "output_usd_per_million": output_rate,
                    "cached_usd_per_million": cached_rate,
                    "note": "Example rates for tests. Not a provider price.",
                },
                {
                    "provider": "example",
                    "model": "unpriced-model",
                    "local": False,
                    "input_usd_per_million": "PLACEHOLDER",
                    "output_usd_per_million": "PLACEHOLDER",
                    "cached_usd_per_million": "PLACEHOLDER",
                },
                {
                    "provider": "local",
                    "model": "box",
                    "local": True,
                    "input_usd_per_million": "PLACEHOLDER",
                    "output_usd_per_million": "PLACEHOLDER",
                    "cached_usd_per_million": "PLACEHOLDER",
                },
            ],
            "tools": [
                {"name": "example-tool", "local": False, "usd_per_call": "0.25"},
            ],
            "compute": [
                {"name": "gpu-second", "local": True, "unit": "second", "usd_per_unit": "0.10"},
                {
                    "name": "unpriced-gpu-second",
                    "local": True,
                    "unit": "second",
                    "usd_per_unit": "PLACEHOLDER",
                },
            ],
        }
    )


def test_known_model_prices_uncached_cached_and_output_tokens():
    result = compute_run_cost(
        [
            UsageRecord(
                provider="example",
                model="example-model",
                input_tokens=1_000_000,
                cached_tokens=250_000,
                output_tokens=500_000,
            )
        ],
        _table(),
    )
    # 750_000 * $2 + 250_000 * $0.50 + 500_000 * $8, per million.
    assert result.cost_usd == Decimal("5.62500000")
    assert result.cost_breakdown[0].cost_usd == Decimal("5.625")
    assert result.input_tokens == 1_000_000
    assert result.cached_tokens == 250_000
    assert result.output_tokens == 500_000
    assert result.incomplete is False
    assert result.reasons == ()
    assert result.by_model[0].calls == 1
    assert result.by_model[0].input_tokens == 1_000_000


def test_unknown_model_records_tokens_and_does_not_guess():
    result = compute_run_cost(
        [UsageRecord(provider="openai", model="gpt-4o", input_tokens=10, output_tokens=2)],
        _table(),
    )
    assert result.input_tokens == 10
    assert result.output_tokens == 2
    assert result.cost_usd is None
    assert result.incomplete is True
    assert result.cost_breakdown[0].reason == "unknown_model"
    assert result.cost_breakdown[0].cost_usd is None
    assert result.by_model[0].cost_usd is None
    assert result.by_model[0].input_tokens == 10


def test_mixed_known_and_unknown_keeps_the_priced_line_off_the_total():
    result = compute_run_cost(
        [
            UsageRecord(provider="example", model="example-model", input_tokens=1_000_000, output_tokens=0),
            UsageRecord(provider="openai", model="gpt-4o", input_tokens=4, output_tokens=1),
        ],
        _table(),
    )
    assert result.cost_breakdown[0].cost_usd == Decimal("2")
    assert result.cost_breakdown[1].reason == "unknown_model"
    assert result.cost_usd is None
    assert result.input_tokens == 1_000_004
    assert result.reasons == ("unknown_model",)


def test_local_table_entry_is_zero_even_when_rates_are_placeholder():
    result = compute_run_cost(
        [UsageRecord(provider="local", model="box", input_tokens=50_000, output_tokens=20, cached_tokens=5)],
        _table(),
    )
    assert result.cost_usd == Decimal("0")
    assert result.cost_breakdown[0].local is True
    assert result.cost_breakdown[0].reason is None
    assert result.cost_breakdown[0].input_tokens == 50_000


def test_local_flag_on_the_record_zeros_an_unknown_model():
    result = compute_run_cost(
        [
            UsageRecord(
                provider="local",
                model="dell-t430-llm",
                input_tokens=8,
                output_tokens=3,
                local=True,
            )
        ],
        _table(),
    )
    assert result.cost_usd == Decimal("0")
    assert result.cost_breakdown[0].local is True
    assert result.price_table_version == "fixture-v1"


def test_placeholder_rate_is_unconfirmed_and_not_zero():
    result = compute_run_cost(
        [UsageRecord(provider="example", model="unpriced-model", input_tokens=10, output_tokens=2)],
        _table(),
    )
    assert result.cost_usd is None
    assert result.cost_breakdown[0].reason == "price_unconfirmed"
    assert result.input_tokens == 10
    assert result.output_tokens == 2
    idle = compute_run_cost(
        [UsageRecord(provider="example", model="unpriced-model", input_tokens=0, output_tokens=0)],
        _table(),
    )
    assert idle.cost_usd == Decimal("0")
    assert idle.cost_breakdown[0].reason is None


def test_decimal_rounding_is_half_even_per_line_then_summed():
    one = compute_run_cost(
        [UsageRecord(provider="example", model="example-model", input_tokens=1, output_tokens=0)],
        _table(input_rate="0.015", output_rate="0", cached_rate="0"),
    )
    assert one.cost_breakdown[0].cost_usd == Decimal("0.00000002")

    stay = compute_run_cost(
        [UsageRecord(provider="example", model="example-model", input_tokens=1, output_tokens=0)],
        _table(input_rate="0.025", output_rate="0", cached_rate="0"),
    )
    assert stay.cost_usd == Decimal("0.00000002")

    up = compute_run_cost(
        [UsageRecord(provider="example", model="example-model", input_tokens=1, output_tokens=0)],
        _table(input_rate="0.035", output_rate="0", cached_rate="0"),
    )
    assert up.cost_usd == Decimal("0.00000004")

    two = compute_run_cost(
        [
            UsageRecord(provider="example", model="example-model", input_tokens=1, output_tokens=0),
            UsageRecord(provider="example", model="example-model", input_tokens=1, output_tokens=0),
        ],
        _table(input_rate="0.015", output_rate="0", cached_rate="0"),
    )
    assert two.cost_usd == Decimal("0.00000004")
    assert two.by_model[0].calls == 2
    assert two.by_model[0].cost_usd == Decimal("0.00000004")


def test_version_is_recorded_on_priced_and_unpriced_runs():
    table = _table()
    priced = compute_run_cost(
        [UsageRecord(provider="example", model="example-model", input_tokens=0, output_tokens=0)],
        table,
    )
    missing = compute_run_cost(
        [UsageRecord(provider="nope", model="nope", input_tokens=1, output_tokens=1)],
        table,
    )
    assert priced.price_table_version == "fixture-v1"
    assert priced.price_table_effective_date == "2026-12-10"
    assert priced.cost_usd == Decimal("0")
    assert missing.price_table_version == "fixture-v1"
    assert missing.cost_usd is None


def test_episode_fields_use_decimal_strings_and_omit_total_usd():
    result = compute_run_cost(
        [
            {
                "provider": "example",
                "model": "example-model",
                "input_tokens": 1_000_000,
                "cached_tokens": 250_000,
                "output_tokens": 500_000,
            }
        ],
        _table(),
    )
    fields = episode_cost_fields(result)
    assert fields["cost_usd"] == "5.62500000"
    assert fields["price_table_version"] == "fixture-v1"
    assert fields["currency"] == "USD"
    assert fields["cost_breakdown"][0]["cost_usd"] == "5.62500000"
    assert fields["by_model"]["example/example-model"]["input_tokens"] == 1_000_000
    assert fields["by_model"]["example/example-model"]["cached_tokens"] == 250_000
    assert "total_usd" not in fields
    _assert_no_floats(fields)


def test_empty_run_costs_zero_and_records_the_version():
    result = compute_run_cost([], _table())
    assert result.cost_usd == Decimal("0")
    assert result.price_table_version == "fixture-v1"
    assert result.cost_breakdown == ()
    assert episode_cost_fields(result)["cost_usd"] == "0.00000000"


def test_cached_tokens_above_input_are_invalid_and_not_clamped():
    result = compute_run_cost(
        [
            UsageRecord(
                provider="local",
                model="box",
                input_tokens=2,
                cached_tokens=5,
                output_tokens=1,
            )
        ],
        _table(),
    )
    assert result.cost_usd is None
    assert result.cost_breakdown[0].reason == "invalid_usage"
    assert result.cost_breakdown[0].cached_tokens == 5
    assert result.cost_breakdown[0].local is True
    assert result.input_tokens == 2


def test_optional_tool_and_compute_lines_use_decimal_rates():
    result = compute_run_cost(
        [
            UsageRecord(provider="example", model="example-model", input_tokens=0, output_tokens=0),
            UsageRecord(kind="tool", name="example-tool", quantity=Decimal(2)),
            {"kind": "compute", "name": "gpu-second", "quantity": "1.5"},
        ],
        _table(),
    )
    assert result.cost_breakdown[1].cost_usd == Decimal("0.50")
    assert result.cost_breakdown[1].unit == "call"
    assert result.cost_breakdown[2].cost_usd == Decimal("0.15")
    assert result.cost_breakdown[2].unit == "second"
    assert result.cost_usd == Decimal("0.65")


def test_placeholder_compute_stays_null_when_local():
    result = compute_run_cost(
        [UsageRecord(kind="compute", name="unpriced-gpu-second", quantity=Decimal(3), local=True)],
        _table(),
    )
    assert result.cost_usd is None
    assert result.cost_breakdown[0].reason == "price_unconfirmed"
    assert result.cost_breakdown[0].local is True


def test_float_rate_is_rejected():
    with pytest.raises(PriceTableError, match="quoted decimal"):
        parse_price_table(
            {
                "version": "bad",
                "effective_date": "2026-12-10",
                "currency": "USD",
                "models": [
                    {
                        "provider": "example",
                        "model": "example-model",
                        "local": False,
                        "input_usd_per_million": 0.01,
                        "output_usd_per_million": "1",
                        "cached_usd_per_million": "0",
                    }
                ],
                "tools": [],
                "compute": [],
            }
        )


def test_checked_in_price_table_is_placeholder_format():
    path = default_price_table_path()
    text = path.read_text(encoding="utf-8")
    assert "William must confirm current provider pricing" in text
    assert 'version: "placeholder-v0"' in text
    assert 'effective_date: "2026-12-10"' in text

    table = load_price_table(path)
    assert table.version == "placeholder-v0"
    assert table.effective_date == "2026-12-10"
    assert table.currency == "USD"

    cloud = [item for item in table.models if not item.local]
    assert cloud
    for item in cloud:
        assert item.input_usd_per_million is None
        assert item.output_usd_per_million is None
        assert item.cached_usd_per_million is None
    local = {item.model: item for item in table.models if item.local}
    assert local["fake-small"].input_usd_per_million == Decimal("0")
    assert local["fake-large"].output_usd_per_million == Decimal("0")
    assert local["self-hosted"].cached_usd_per_million == Decimal("0")
    assert table.compute_rate("dell-t430-gpu-second").usd_per_unit is None
    assert table.tool_rate("example-tool").usd_per_unit is None

    priced = compute_run_cost(
        [UsageRecord(provider="local", model="fake-small", input_tokens=1000, output_tokens=4, cached_tokens=10)],
        table,
    )
    assert priced.cost_usd == Decimal("0")
    assert priced.price_table_version == "placeholder-v0"
    fields = episode_cost_fields(priced)
    assert fields["cost_usd"] == "0.00000000"
    assert fields["price_table_version"] == "placeholder-v0"
    assert fields["by_model"]["local/fake-small"]["input_tokens"] == 1000

    unknown = compute_run_cost(
        [UsageRecord(provider="openai", model="gpt-4o", input_tokens=9, output_tokens=1)],
        table,
    )
    assert unknown.cost_usd is None
    assert unknown.cost_breakdown[0].reason == "unknown_model"
    assert unknown.input_tokens == 9

    slot = compute_run_cost(
        [
            UsageRecord(
                provider="openai",
                model="openai-model-placeholder",
                input_tokens=1000,
                output_tokens=50,
            )
        ],
        table,
    )
    assert slot.cost_usd is None
    assert slot.cost_breakdown[0].reason == "price_unconfirmed"
    assert slot.price_table_version == "placeholder-v0"

    gpu = compute_run_cost(
        [UsageRecord(kind="compute", name="dell-t430-gpu-second", quantity=Decimal("1"))],
        table,
    )
    assert gpu.cost_usd is None
    assert gpu.cost_breakdown[0].reason == "price_unconfirmed"


def _assert_no_floats(value: object) -> None:
    if isinstance(value, float):
        raise AssertionError(value)
    if isinstance(value, dict):
        for item in value.values():
            _assert_no_floats(item)
    elif isinstance(value, list):
        for item in value:
            _assert_no_floats(item)
