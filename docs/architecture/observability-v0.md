# Observability v0

Traces, metrics, and a per-run cost field for one mid-plane run. The recorder is in-process. It does not export, open a socket, or call a paid service. `MIDPLANE_OBSERVABILITY` defaults to off. With the flag off, a run writes the same episode it writes today.

This is the traces and metrics half of the tracker row "Stand up traces, metrics, and per-run cost". The measurements named in the [observability section](mid-plane.md#observability) are the ones below. Decision traces (`decision_traces`, `contracts/snapshots/decision-trace-v0.schema.json`) are a different record. This document does not change them.

Two open pull requests are follow-ups, not dependencies:

- [Pull request #30](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/30) is the per-run cost contract and calculator. Until it merges, `cost_usd` on this record is null. The recorder does not copy the legacy float `cost.total_usd` into `cost_usd`. A float estimate is not an invoice.
- [Pull request #27](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/27) reconciles the episode schema and `episode_writer`. This change does not edit the episode row. After both merge, a follow-up writes the nullable `cost_usd` decimal string into the existing `cost` object.

Trading controls and training exports are out of scope. Nothing here adds a broker path or changes `python -m midplane.export`.

`docs/plan/risk-register.md` is not on `main`. The limitation in [What this change does not do](#what-this-change-does-not-do) stays in this document.

## Flag

| `MIDPLANE_OBSERVABILITY` | Recorder |
| --- | --- |
| unset, empty, `off`, `0`, `false`, `no`, or any other value | returns immediately, stores nothing |
| `on`, `1`, `true`, `yes` | appends one run-metrics record in process |

`episode_writer` calls the recorder after the episode upsert. The call is inside a guard: a recorder failure does not change the episode and does not fail the run. With the flag off the function returns before it reads prompts, tool arguments, or approval payloads.

## Spans

One record has one root span and a child span per graph node that finished (`event=end`). Model-call spans and tool-call spans are children of the worker node when the run reached one of `code_review`, `schema_agent`, `clearance`, or `website`. Otherwise they hang off the root. An approval span hangs off the root, and only when the caller passed an approval whose role id survived redaction.

Span names are a closed set.

| Span name | When |
| --- | --- |
| `midplane.run` | Every recorded run. Parent is null |
| `midplane.node.supervisor` | Node `supervisor` |
| `midplane.node.router` | Node `router` |
| `midplane.node.retrieve_context` | Node `retrieve_context` (only present when retrieval ran) |
| `midplane.node.code_review` | Node `code_review` |
| `midplane.node.schema_agent` | Node `schema_agent` |
| `midplane.node.clearance` | Node `clearance` |
| `midplane.node.episode_writer` | Node `episode_writer` |
| `midplane.node.website` | Node `website` on the guild graph, once that graph calls this recorder |
| `midplane.model_call` | One per model attempt whose `model_id` passes the id rule |
| `midplane.tool_call` | One per tool call whose tool name passes the id rule |
| `midplane.approval` | One per kept approver role |

The mid-plane graph nodes are `supervisor`, `router`, `retrieve_context`, `code_review`, `schema_agent`, `clearance`, and `episode_writer`. The guild graph nodes are `supervisor`, `router`, and `website`. v0 hooks `episode_writer` only. A website run does not emit a record until a later hook calls the same recorder. The span name for that node is already reserved.

Attributes are a closed set. A key that is not in this table is not stored. Strings that fail the id rule are dropped rather than copied.

| Attribute | On | Rule |
| --- | --- | --- |
| `run_id`, `thread_id` | root, and `run_id` on children | Opaque id: letters, digits, `_`, `.`, `:`, `-`, at most 128 characters. No `@`, no spaces |
| `source` | root and node spans | `dev_guild`, `trading`, or `app` |
| `role` | root and node spans | Role id, `^[a-z][a-z0-9_]{0,63}$`. This is the task role (`code_review`), not a person's name |
| `outcome` | root and node spans | `success`, `error`, or `not_executed` |
| `node` | node spans | The node id, matching the span name suffix |
| `latency_ms` | every span | Non-negative integer milliseconds. Model and tool spans use `0` when the graph did not time that call. Node latency is the node span |
| `model_id` | model-call spans | Same opaque-id rule. An id that looks like a secret (`sk-`, `bearer`, `api_key`, `password`) is dropped and the span is not emitted |
| `status` | model-call and tool-call spans | `success`, `error`, or `not_executed` |
| `input_tokens`, `output_tokens`, `cached_tokens` | model-call spans | Non-negative integers. `cached_tokens` is `0` until a caller reports a cache count |
| `tool_name` | tool-call spans | Same rule as `role`. Tool arguments are not an attribute |
| `approver_role` | approval spans | Same rule as `role` |
| `cost_usd` | root and model-call spans | Decimal string with 8 digits after the point, or null. Null is the v0 value |

`error` strings from a provider, node titles, handoff digests, and retrieval hit text are not attributes.

## Metrics

Each point is one object on the record: `name`, `kind`, `unit`, `value`, `labels`. Labels are a closed set: `source`, `role`, `outcome`, `node`, `direction` (`input`, `output`, `cached`). `run_id` is not a label. A missing role is omitted, not filled with a name.

Points, in this order:

| Name | Kind | Unit | Value | Labels |
| --- | --- | --- | --- | --- |
| `midplane_run_total` | counter | `count` | `1` | `source`, `role`, `outcome` |
| `midplane_run_latency_ms` | histogram | `ms` | run `latency_ms` | `source`, `role`, `outcome` |
| `midplane_node_latency_ms` | histogram | `ms` | that node's `latency_ms` | `source`, `role`, `outcome`, `node`. One point per node span |
| `midplane_tool_call_total` | counter | `count` | tool spans kept | `source`, `role` |
| `midplane_model_call_total` | counter | `count` | model spans kept | `source`, `role` |
| `midplane_tokens_total` | counter | `tokens` | input, output, then cached totals | `source`, `role`, `direction` |
| `midplane_error_total` | counter | `count` | `1` when the run `outcome` is `error`, else `0` | `source`, `role`, `outcome` |
| `midplane_tool_error_total` | counter | `count` | tool spans whose `status` is `error` | `source`, `role` |
| `midplane_escalation_total` | counter | `count` | model attempts whose attempt role is `fallback` | `source`, `role` |
| `midplane_quality_score` | histogram | `score` | the run score in `[0, 1]`, or null | `source`, `role`, `outcome` |
| `midplane_run_cost` | histogram | `usd` | the same decimal string as `cost_usd`, or null | `source`, `role`, `outcome` |

`midplane_run_cost` is present when the cost is null. Null is not zero and must not be plotted as zero. A fallback that then succeeds leaves `midplane_error_total` at `0`; the failed attempt is the model span's `status`. Escalation in v0 means that fallback attempt, not a human approval.

These names are the illustrative set in the [observability section](mid-plane.md#observability), plus node latency, tool-call count, token counts, and run error count. Those four are the measurements that section did not give a name.

## Run-metrics record

The schema is `contracts/snapshots/run-metrics-v0.schema.json`. `$id` is `https://schemas.midplane.local/run-metrics/v0`. It is an internal contract. `midplane.ops.observability.run_metrics_schema` is the live document. CI compares them. Tests validate a flag-on record against the snapshot file.

Required fields:

| Field | Meaning |
| --- | --- |
| `record`, `version` | `run_metrics` and `v0` |
| `run_id`, `thread_id`, `source`, `role`, `outcome` | Identity. `role` may be an empty string when the task role failed the id rule |
| `latency_ms` | Run latency, milliseconds |
| `tool_call_count`, `error_count` | The tool-call metric and the run error count |
| `input_tokens`, `output_tokens`, `cached_tokens` | Token totals. Cached is `0` unless the caller sent a non-negative integer |
| `cost_usd` | String or null. Null in v0 unless the caller already passed a priced decimal string |
| `approver_roles` | Role ids only, possibly empty |
| `spans`, `metrics` | The tables above |
| `episode` | The projection below. It is not a second copy of the episode row |

## Fields that land on the episode

The episode row already stores `run_id`, `latency_ms`, `outcome`, `quality_score`, the legacy `cost` object, and the ordered node `trace`. v0 does not add a key to that row.

The record's `episode` object is the set this design assigns to the episode once #27 and #30 have merged:

| Field | On the row today | In `episode` on this record | Written to the row by v0 |
| --- | --- | --- | --- |
| `run_id` | yes | yes | already there |
| `latency_ms` | yes | yes | already there |
| `outcome` | yes | yes | already there |
| `quality_score` | yes | number or null | already there |
| `trace` | node events, including model attempts and the cost object on the writer event | `trace_nodes`: node ids only | not replaced |
| `cost.cost_usd` | absent | decimal string or null | not written |

`cost.total_usd` stays the float the heuristic scorer reads. `cost_usd` stays null on the record so the field lines up with #30's decimal string without taking a dependency on that branch. The follow-up merges `cost_usd` into `cost` jsonb. It does not add a SQL column in that step. Whether a column is also warranted is an open question, and it is #30's question to resolve with the episode schema.

## Redaction

The recorder builds from an allowlist. It does not start from the episode and delete fields.

Dropped, and never copied onto a span, a metric label, or the episode projection:

- Prompt, brief, and handoff text, including `prompt`, `brief`, `handoff`, `handoff_digest`, `instructions`, `diff`, `goal`, `question`, `summary`, `title`, and tool `args`
- Provider error strings and any other free-text `error` or `message`
- Secrets: API keys, bearer tokens, passwords, authorization headers, and any id containing `sk-`, `bearer`, `api_key`, or `password`
- PII: email addresses, phone numbers, and person names. There is no name attribute
- Approver identity other than the role id. `name`, `email`, `user_id`, `owner_id`, `device_id`, and `approver_id` are dropped. A value that is not a role id is dropped, not stored as `approver_role`

A tool call whose name is not a role id does not become a span and does not increment `tool_call_count`. That is how a goal string in `args` stays off the record even when the tool name itself is kept.

The episode row is a different store. It still holds the task inputs the writer already persisted, including a diff or a goal. This recorder does not scrub that row. Redaction applies to the run-metrics record only.

## What this change does not do

- No exporter, no collector, no network, no new dependency.
- No edit to the episode columns, `episode_writer`'s upsert, trading controls, or training export.
- No priced total. `cost_usd` is null unless a caller passes the decimal string #30 defines.
- No durable store. Records live on the process recorder and are gone when the process exits. With the flag off the recorder stays empty.
- The flag-on path still must not change the episode. Tests cover that.

`docs/plan/risk-register.md` does not exist on `main`, so no risk-register row was added. The risk this leaves open is the in-process record itself: it is not access-controlled beyond the redaction rules, which is why the flag ships off.

## Open questions

| # | Question |
| --- | --- |
| 1 | After #27 and #30 merge, does `episode_writer` store only `cost.cost_usd`, or also a SQL column? v0 stores neither. |
| 2 | The guild website graph is not hooked. Should that hook land in this milestone or with the next guild change? |
| 3 | Which collector, if any, replaces the in-process recorder? [Mid-plane question 13](mid-plane.md#open-questions) is still open. v0 does not pick one. |

## Related documents

- [Mid-plane architecture](mid-plane.md#observability)
- [First vertical slice](first-slice.md)
- [Retrieval layer](retrieval.md) (decision traces, a separate record)
- [90-day tracker](../plan/90-day-tracker.md)
