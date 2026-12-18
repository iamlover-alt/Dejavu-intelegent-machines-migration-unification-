# Model catalog and versioned route table v0

This document is the v0 contract for [Open Question #10](mid-plane.md#open-questions): the model catalog, and the cost, latency, and confidence thresholds the router records. It defines the route-table schema, the decision `midplane.routing.choose_model` can carry, the fallback rule, and the supervisor escalation rule.

The shape is fixed. External provider rows stay `status: "placeholder"` and unconfirmed numeric caps stay the sentinel `PLACEHOLDER` until William confirms the catalog and provider pricing. That is the same sentinel [pull request #30](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/30) uses in the price table: a `PLACEHOLDER` is not a quote, a context window, or an invoice. This file holds no credentials and no API keys.

`MIDPLANE_ROUTE_CATALOG` defaults off. This change does not edit the graph, the trading control path, or the training export. With the flag off, runs keep `CostLatencyRoutingPolicy` and the in-code fixture in `midplane.routing`.

## Feature flag

`route_catalog_enabled_from_env` reads `MIDPLANE_ROUTE_CATALOG`.

| Value after strip and lowercasing | Catalog enabled |
| --- | --- |
| `1`, `true`, `yes` | yes |
| missing, empty, or any other string | no |

The default is off. `on` is off for this flag. Loading `config/route_table.yaml` is always allowed so tests can validate the file. The flag is the switch a later wiring change reads before it constructs `CatalogRoutingPolicy`. Turning the variable on does not by itself replace the policy inside `midplane.graph`.

## Route table

`config/route_table.yaml` is the table of record. `load_route_catalog` reads it with `yaml.safe_load`. `parse_route_catalog` validates a mapping. Failures raise `RouteCatalogError`, a `ValueError`.

```yaml
schema_version: "route-table/v0"   # required, exact
catalog_version: "catalog-v0"      # required non-empty string
models: []                         # required list; ids unique
task_policies: {}                  # required mapping
```

Unknown keys are rejected at the top level, on a model, and on a task policy. A duplicate model id is rejected. Every `task_types` entry on every model has a `task_policies` key. Extra policies are allowed when their fields validate.

`catalog_version` is copied onto every route decision. Bump it when an entry leaves `placeholder` or a `PLACEHOLDER` cap becomes a number.

## Model entries

| Field | Rule |
| --- | --- |
| `id` | Non-empty string, unique in the file |
| `provider` | Non-empty string. `local` for the in-process fakes. `unconfirmed` for a slot William has not named |
| `local` | Bool. True means the weights run in-process. It does not set a price |
| `task_types` | Non-empty list of non-empty strings. The router eligibility key |
| `cost_rank` | Int `>= 0`. Lower is preferred. A rank is an order, not a USD amount. Bool is rejected |
| `latency_rank` | Int `>= 0`. Lower is preferred. Bool is rejected |
| `max_context_tokens` | Int `> 0`, or the string `PLACEHOLDER`. Bool, zero, and any other string are rejected |
| `supports_json` | Bool. Recorded on the entry. v0 selection does not filter on it |
| `status` | `active`, `placeholder`, or `disabled` |

Selection keeps rows whose `status` is `active` and whose `task_types` contain the step's task type. `placeholder` and `disabled` rows are never primary and never fallback.

The checked-in active rows are the existing fixtures:

| id | provider | local | cost_rank | latency_rank | status | task_types |
| --- | --- | --- | --- | --- | --- | --- |
| `fake-small` | `local` | true | 0 | 0 | `active` | `code_review`, `schema_agent`, `clearance` |
| `fake-large` | `local` | true | 1 | 1 | `active` | `code_review`, `schema_agent`, `clearance` |

`tier-fast-placeholder` and `tier-strong-placeholder` are slots. `provider` is `unconfirmed`, `local` is false, `status` is `placeholder`, and `max_context_tokens` is `PLACEHOLDER`. Their ranks are ordering slots so the file validates. They are not a vendor choice and they are not a price.

Real external provider entries stay `status: "placeholder"` with `PLACEHOLDER` for unconfirmed numeric caps until William confirms the catalog and provider pricing. Activating one is a catalog edit plus a `catalog_version` bump, after that confirmation. This module never calls a provider.

Context length is stored and is not a filter in v0. A `PLACEHOLDER` cap would otherwise drop the active fixtures, which have no confirmed window.

## Task policies

One object per task type:

| Field | Rule |
| --- | --- |
| `max_cost_usd` | Quoted decimal string, or `PLACEHOLDER`. A YAML float or int is rejected. The decimal matches `0` or a non-negative number without an exponent (`0.50`, `1`, `10.25`). v0 records the cap and does not drop a model because of it |
| `max_latency_ms` | Int `> 0`, or `PLACEHOLDER`. v0 records it and does not drop a model because of it |
| `min_confidence` | Float in `[0.0, 1.0]`. Bool is rejected. This is the low-confidence gate |
| `high_impact` | Bool |
| `fallback_on` | List, possibly empty, subset of `timeout`, `provider_error`, `unparseable`. Duplicates are rejected |
| `escalate_on` | List, possibly empty, subset of `low_confidence`, `high_impact`. Duplicates are rejected |

Checked-in policies:

| Task | high_impact | max_cost_usd | max_latency_ms | min_confidence | fallback_on | escalate_on |
| --- | --- | --- | --- | --- | --- | --- |
| `code_review` | false | `PLACEHOLDER` | `PLACEHOLDER` | `0.5` | timeout, provider_error, unparseable | low_confidence |
| `schema_agent` | false | `PLACEHOLDER` | `PLACEHOLDER` | `0.5` | timeout, provider_error, unparseable | low_confidence |
| `clearance` | true | `PLACEHOLDER` | `PLACEHOLDER` | `0.5` | timeout, provider_error, unparseable | low_confidence, high_impact |

`min_confidence: 0.5` matches the local default in `midplane.routing.DEFAULT_BUDGET` so the field is a valid float. It is the v0 stand-in until William sets a threshold per task. Cost and latency caps stay `PLACEHOLDER` so this file does not invent a budget.

`clearance` is high-impact in this file, and `high_impact` is in its `escalate_on`, so a successful clearance step still returns to the supervisor. That escalation does not authorize a trading action. The trading control service remains the only authorizer, and paper mode stays enforced there.

## Router decision

`CatalogRoutingPolicy.choose(task_type, budget, table, priors=None)` implements `midplane.routing.RoutingPolicy`. `choose_model` calls `choose(task_type, budget, table)` when the policy is not `CostLatencyRoutingPolicy`. `priors` is optional and is set by a direct caller. The graph's `choose_model` does not forward priors today; a later wiring change can pass them into `choose`.

Model rows come from the catalog bound to the policy. `table` is accepted so `choose_model` can call the policy. A stale or empty `table` does not replace the catalog.

Eligible models are `status == "active"` and list `task_type`. They sort by:

```text
bonus = 0
if priors has a non-empty signal for the model id:
    bonus = precision / (1 + max(expected_free_energy, 0))
order by (cost_rank - bonus, latency_rank, id)
```

Missing `precision` and `expected_free_energy` use `0.0`. This is the bonus in `midplane.routing.choose_model`. The `id` key is added so equal cost and latency do not depend on file order. Equal signals leave `fake-small` ahead of `fake-large`. A large enough bonus on `fake-large` can put it first.

`criteria` copies the run budget, the same four keys `choose_model` records:

| Key | Source |
| --- | --- |
| `task_type` | the step |
| `cost` | `budget["max_cost"]` |
| `latency` | `budget["max_latency_ms"]` |
| `confidence` | `budget["min_confidence"]` |

The outcome function reads the task policy's `min_confidence`, not `criteria.confidence`. The criteria value stays the run budget so an episode written by today's graph still shows the budget.

A decision with at least one eligible model:

```json
{
  "kind": "route",
  "task_type": "code_review",
  "primary": "fake-small",
  "fallback": "fake-large",
  "criteria": {
    "task_type": "code_review",
    "cost": 1.0,
    "latency": 30000,
    "confidence": 0.5
  },
  "catalog_version": "catalog-v0",
  "policy": {
    "name": "catalog_v0",
    "schema_version": "route-table/v0",
    "catalog_version": "catalog-v0",
    "task_type": "code_review",
    "min_confidence": 0.5,
    "high_impact": false,
    "max_cost_usd": "PLACEHOLDER",
    "max_latency_ms": "PLACEHOLDER",
    "fallback_on": ["timeout", "provider_error", "unparseable"],
    "escalate_on": ["low_confidence"],
    "ranked": ["fake-small", "fake-large"]
  }
}
```

`primary` is `ranked[0]`. `fallback` is `ranked[1]`, or null when only one active model is eligible. When none are active and eligible the same keys are present, `primary` and `fallback` are null, `ranked` is empty, and `error` is `no_eligible_model`.

## Fallback

`evaluate_step_outcome(route_decision, *, confidence, error_kind=None)` is pure. It returns `{"action": "accept" | "fallback" | "escalate", "reason": ...}`. It does not call a model, write an episode, or read the clock.

The worker uses the fallback after an error whose kind is in the task policy's `fallback_on`: `timeout`, `provider_error`, or `unparseable`. Both attempts belong on `model_choices`. The fallback id has to be a non-empty string and different from `primary`. That matches the graph, which calls the fallback only when it is present and distinct.

| Situation | action | reason |
| --- | --- | --- |
| `error` is `no_eligible_model`, or `primary` is missing | `escalate` | `no_eligible_model` |
| `error_kind` is in `fallback_on` and a distinct fallback exists | `fallback` | that `error_kind` |
| `error_kind` is in `fallback_on` and no distinct fallback exists | `escalate` | `fallback_unavailable` |
| any other non-empty `error_kind` | `escalate` | `unhandled_error` |

A configured failure is decided before confidence and before high-impact. The failed attempt has no usable answer to score. The next call to this function scores the fallback attempt on its own.

## Supervisor escalation

After a usable attempt (no `error_kind`), the first matching row wins:

| Situation | action | reason |
| --- | --- | --- |
| policy metadata or `min_confidence` is missing | `escalate` | `missing_task_policy` |
| `confidence` is not a finite number in `[0.0, 1.0]` | `escalate` | `invalid_confidence` |
| `confidence < min_confidence` and `low_confidence` is in `escalate_on` | `escalate` | `low_confidence` |
| `high_impact` is true and `high_impact` is in `escalate_on` | `escalate` | `high_impact` |
| otherwise | `accept` | `accepted` |

A confidence equal to `min_confidence` is accepted, when no later row matches. On `clearance`, high confidence still escalates because the checked-in policy is high-impact and lists `high_impact` in `escalate_on`. Low confidence on that task reports `low_confidence` first.

The supervisor then re-plans: a stronger model, a different worker, or an abort. Abort still ends at `episode_writer`. This function does not write that episode. The existing writer already persists failed runs.

High-impact includes clearance and any later trading step. Escalating the model does not authorize the action. The trading control service is the authorizer. See [Trading integration](mid-plane.md#trading-integration).

## What this change leaves in place

- `midplane/graph.py` still builds `CostLatencyRoutingPolicy`. The flag function is ready for a later edit.
- `midplane/routing.py` is unchanged. `choose_model(..., policy=CatalogRoutingPolicy(catalog))` delegates because the policy is not the default class.
- Trading stays paper-only. No broker client, no broker key, no exchange URL.
- Training export stays disabled. This module does not call `midplane.export`.
- No provider HTTP call and no new dependency. PyYAML is already required.
- Placeholder rows and `PLACEHOLDER` caps are not filled in with guessed vendor numbers.

## Open questions for William

These three decisions gate turning `MIDPLANE_ROUTE_CATALOG` on.

1. Which real provider models and which local models become `status: "active"`. The checked-in external slots are `tier-fast-placeholder` and `tier-strong-placeholder` with `provider: unconfirmed`. Naming a vendor, a model id, or a context window is part of this confirmation. Prices stay in the price table, still `PLACEHOLDER` until pull request #30's confirmation, and this route table does not copy them.
2. The numeric `max_cost_usd`, `max_latency_ms`, and `min_confidence` for `code_review`, `schema_agent`, and `clearance`. Cost and latency are `PLACEHOLDER` here. `min_confidence: 0.5` is the local default from `DEFAULT_BUDGET`, pending a per-task number.
3. Whether `clearance` always requires supervisor escalation. v0 proposes `high_impact: true` and `escalate_on` including `high_impact`, so a confident clearance step still returns to the supervisor. Abort still writes an episode. The escalation still does not authorize trading.

## Related documents

- [Mid-plane architecture](mid-plane.md) (router, fallback, escalation, Open Question #10)
- [NodeOS active inference](nodeos-active-inference.md) (the prior bonus)
- [First vertical slice](first-slice.md) (the route record on the episode)
- [Pull request #30](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/30) (the `PLACEHOLDER` price-table convention)
