# Per-run cost

A run's cost is the priced sum of its usage records, in USD, from a checked-in price table. The calculator is `midplane/cost.py`. It does not call a provider, open a network connection, or write an episode.

This document is the cost contract for the tracker row "Stand up traces, metrics, and per-run cost". Traces and metrics plumbing stay a placeholder. Platform Architect owns the episode contract. [Pull request #27](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/27) reconciles `episode_schema.sql` and `episode_writer`. This change does not edit those files. The fields below are the follow-up that lands after #27 merges.

Trading controls and training exports are out of scope. Nothing here enables an export or a broker path.

> RECONCILE with `episode_schema.sql` after pull request #27 merges
>
> RECONCILE with `episode_example.json` in that same follow-up

The slice still estimates a float in `estimate_cost_usd` (`midplane/models.py`, `midplane/guild/provider.py`) and stores `cost.total_usd` from that estimate. Those functions are not this contract. The heuristic scorer still reads `cost.total_usd` as a float. This calculator does not emit `total_usd`.

## What a run costs

One run is an ordered list of usage records.

An LLM call has:

| Field | Meaning |
| --- | --- |
| `provider` | Provider id, matched exactly against the price table (`openai`, `anthropic`, `local`, …) |
| `model` | Model id, matched exactly |
| `input_tokens` | Prompt tokens, including cached tokens |
| `output_tokens` | Completion tokens |
| `cached_tokens` | Subset of `input_tokens` billed at the cached rate. Uncached input is `input_tokens - cached_tokens` |
| `local` | When true, this call ran on a self-hosted model and its token cost is zero |

A tool call or a compute line is optional. Omit it when the run has no such usage. The calculator does not invent one.

| Field | Meaning |
| --- | --- |
| `kind` | `tool` or `compute` |
| `name` | Id in the price table (`tools[].name` or `compute[].name`) |
| `quantity` | Decimal count. Tools default to 1 call. Compute quantity is required |
| `local` | Hosting flag. It does not by itself zero a tool or compute rate |

Token counts are non-negative integers. `bool` is rejected. A float token count is rejected. `cached_tokens` greater than `input_tokens` is not repaired: that line records the counts it was given, sets `cost_usd` to null, and sets `reason` to `invalid_usage`.

## Price table

`config/price_table.yaml` is the table of record. `load_price_table` reads it. Tests pass `parse_price_table` a mapping so they do not depend on placeholder rates.

```yaml
version: "placeholder-v0"          # required string, copied onto every result
effective_date: "2026-12-10"       # quoted YYYY-MM-DD
currency: USD                      # only USD is accepted
models:
  - provider: openai
    model: openai-model-placeholder
    local: false
    input_usd_per_million: PLACEHOLDER
    output_usd_per_million: PLACEHOLDER
    cached_usd_per_million: PLACEHOLDER
tools:
  - name: example-tool
    local: false
    usd_per_call: PLACEHOLDER
compute:
  - name: dell-t430-gpu-second
    local: true
    unit: second
    usd_per_unit: PLACEHOLDER
```

Rates are quoted decimal strings of USD per 1,000,000 tokens (models), per call (tools), or per `unit` (compute). A YAML float is an error. The sentinel `PLACEHOLDER` means the rate is not confirmed.

Every non-zero rate in the checked-in file is `PLACEHOLDER`. A comment at the top of the file says William must confirm current provider pricing before a sentinel is replaced. The numbers are not official prices and must not be treated as invoices. Local fake models (`fake-small`, `fake-large`) and the `self-hosted` token slot use the quoted rate `"0"` with `local: true`.

`version` on the result is the table's `version`, including when the run's cost is null.

## Rounding and currency

Currency is USD. Amounts are `decimal.Decimal`. The module does not use `float`.

Each priced line is `unrounded` quantized to 8 decimal places with `ROUND_HALF_EVEN`:

```text
uncached = input_tokens - cached_tokens
unrounded = (uncached * input_rate + cached_tokens * cached_rate + output_tokens * output_rate) / 1000000
```

Tool and compute lines are `quantity * rate`, then the same quantize. The run total is the sum of the quantized line amounts, quantized again to 8 places. Two lines that each round up do not get a second chance to round together: 1 token at `$0.015` per million is `0.00000002` per line, and two such lines total `0.00000004`.

JSON for the episode uses a decimal string with 8 places (`"0.00000002"`), never a JSON number. A null cost stays JSON null.

A run with no usage records costs `0`. A run that never called a model can still satisfy the heuristic scorer's cost check, which is the behavior [episode flywheel v0](episode-flywheel.md) already describes for a missing cost object. This module returns an explicit zero instead of omitting the object.

## Unknown, unconfirmed, and local

The calculator never substitutes a default rate.

| Situation | Tokens | `cost_usd` | `reason` |
| --- | --- | --- | --- |
| LLM model is in the table and every rate that applies to a non-zero count is a decimal | summed | quantized Decimal | null |
| LLM `local: true` on the record, or `local: true` on the table entry | summed | `0` | null |
| LLM provider/model is not in the table and the record is not local | summed | null | `unknown_model` |
| A rate that applies is `PLACEHOLDER` | summed | null | `price_unconfirmed` |
| Tool name is missing from the table | n/a | null | `unknown_tool` |
| Compute name is missing from the table | n/a | null | `unknown_compute` |
| `cached_tokens` > `input_tokens`, or compute `quantity` is missing | recorded as given | null | `invalid_usage` |

A `PLACEHOLDER` cached rate is ignored when `cached_tokens` is 0. A zero token count does not need a rate. A known model with all counts at 0 costs `0` even if its rates are still `PLACEHOLDER`.

If any line has a null cost, the run's `cost_usd` is null. The priced lines keep their own amounts inside `cost_breakdown`. The run total is not a partial sum: a partial sum would look like a complete invoice. `incomplete` is true in that case, and `reasons` lists the line reasons in first-seen order.

Local LLM calls cost 0 because the flag says the weights are self-hosted, not because a cloud rate was discounted. A record with `local: true` wins over a cloud table entry for that same model id, so a self-hosted copy is not billed at the cloud slot. Tool and compute lines do not use that rule. A `PLACEHOLDER` tool or compute rate stays `price_unconfirmed` even when `local: true`. That is deliberate for GPU time: a local flag must not answer "is this free?" by writing zero.

## Episode fields (after #27)

`episodes.cost` is already `jsonb`. #27's example object is `input_tokens`, `output_tokens`, `total_usd`, and `by_model` (model id → number). This pull request does not change that object.

`episode_cost_fields` returns the dict the follow-up merges into `cost` after #27 merges. It does not include `total_usd`. The follow-up keeps `total_usd` until the heuristic scorer is taught to read `cost_usd`. The scorer only awards its cost point when `total_usd` is an int or a float, so a decimal string in that key would drop the point.

Fields the follow-up adds inside `cost`:

| Field | JSON type | Meaning |
| --- | --- | --- |
| `cached_tokens` | number | Sum of LLM cached tokens |
| `cost_usd` | string or null | Quantized USD, 8 decimal places, or null when `incomplete` |
| `currency` | string | `USD` |
| `price_table_version` | string | `version` from the price table used for this run |
| `price_table_effective_date` | string | `YYYY-MM-DD` from that table |
| `incomplete` | bool | True when `cost_usd` is null |
| `reasons` | array of strings | Empty when the run is fully priced |
| `cost_breakdown` | array | One object per usage record, in order |
| `by_model` | object | Per-model token counts and `cost_usd`. Replaces the float map in the same follow-up that updates `episode_example.json` |

`input_tokens` and `output_tokens` stay. The follow-up overwrites them with the calculator's sums so the episode and the breakdown match.

No new SQL column is required. `cost_usd` and `price_table_version` live in the existing `cost` jsonb. A later change can add nullable `cost_usd numeric` and `price_table_version text` if a query needs them without a jsonb operator. `cost_breakdown` stays inside `cost`. That column decision is Platform Architect's, with `episode_schema.sql`, and it is not part of this change.

Each `cost_breakdown` entry:

| Field | Meaning |
| --- | --- |
| `kind` | `llm`, `tool`, or `compute` |
| `provider`, `model` | LLM identity. Empty strings on tool and compute lines |
| `name` | Tool or compute id. Empty on an LLM line |
| `input_tokens`, `output_tokens`, `cached_tokens` | That call's counts. Zero on tool and compute lines |
| `quantity` | Decimal string, or null for an LLM line |
| `unit` | `""` for LLM, `call` for a tool, the compute unit otherwise |
| `local` | Whether the zero or the hosting flag applied |
| `cost_usd` | Decimal string or null |
| `reason` | Null when priced, otherwise one of the reasons above |

`by_model` keys are `{provider}/{model}`. The value is provider, model, `input_tokens`, `output_tokens`, `cached_tokens`, `calls`, `local`, and `cost_usd`. `cost_usd` is null when any call for that model is unpriced. Token counts are still filled in.

```json
{
  "input_tokens": 1000,
  "output_tokens": 50,
  "cached_tokens": 0,
  "cost_usd": null,
  "currency": "USD",
  "price_table_version": "placeholder-v0",
  "price_table_effective_date": "2026-12-10",
  "incomplete": true,
  "reasons": ["price_unconfirmed"],
  "by_model": {
    "openai/openai-model-placeholder": {
      "provider": "openai",
      "model": "openai-model-placeholder",
      "input_tokens": 1000,
      "output_tokens": 50,
      "cached_tokens": 0,
      "calls": 1,
      "local": false,
      "cost_usd": null
    }
  },
  "cost_breakdown": [
    {
      "kind": "llm",
      "provider": "openai",
      "model": "openai-model-placeholder",
      "name": "",
      "input_tokens": 1000,
      "output_tokens": 50,
      "cached_tokens": 0,
      "quantity": null,
      "unit": "",
      "local": false,
      "cost_usd": null,
      "reason": "price_unconfirmed"
    }
  ]
}
```

The follow-up that wires `episode_writer` calls `compute_run_cost` and merges `episode_cost_fields`. It updates `episode_example.json` in that same change. Until then the writer keeps the four-key object #27 specifies.

## Metrics and trace attributes

Names only. The collector is still the open question in the [observability section](mid-plane.md#observability). This contract does not add a backend.

Metric already named there, and the one this cost uses:

- `midplane_run_cost` — the run's `cost_usd` when it is non-null. When `cost_usd` is null the metric is not emitted as zero.

Other metrics named in that section, unchanged and not emitted by this module: `midplane_run_total`, `midplane_run_latency_ms`, `midplane_model_call_total`, `midplane_tool_error_total`, `midplane_escalation_total`, `midplane_quality_score`.

Trace attributes already named in that section: `run_id`, `thread_id`, `source`, `role`, model id (`model_id`).

Attributes this contract adds on the model-call span and on the run span:

- `cost_usd`
- `price_table_version`
- `input_tokens`
- `output_tokens`
- `cached_tokens`

`midplane_run_cost` and the run span's `cost_usd` are the same number when the run is fully priced. They are the episode's `cost_usd`, not the legacy `total_usd` float.

## What this change does not do

- No edit to `episode_writer`, `migrations/`, or `episode_schema.sql`.
- No edit to trading controls, paper mode, or the trading tool allowlist.
- No training-export change. `python -m midplane.export` is untouched.
- No deploy, no provider call, no new dependency. PyYAML is already required.
- No replacement of the float estimate the graph stores today.

## Open questions

| # | Question |
| --- | --- |
| 1 | Which provider and model ids William wants priced first. The checked-in slots are placeholders (`openai-model-placeholder`, `anthropic-model-placeholder`), not a catalog. |
| 2 | Whether a run's cost includes compute or GPU time on the local Dell T430. v0 does not add that time unless the caller passes a `compute` usage record. The `dell-t430-gpu-second` rate is `PLACEHOLDER`, so that line stays null rather than zero. |
| 3 | Whether `cost_usd` and `price_table_version` should also be SQL columns after #27. v0 keeps them inside `cost` jsonb. |

## Related documents

- [Mid-plane architecture](mid-plane.md#observability)
- [Episode flywheel v0](episode-flywheel.md)
- [First vertical slice](first-slice.md)
- [90-day tracker](../plan/90-day-tracker.md)
