# Quality rubric v1

`rubric-v1` is the deterministic task rubric for an episode. It implements `QualityScorer` (`version` plus `score(state) -> float`) and adds `breakdown(state) -> dict`. The writer uses it only when `MIDPLANE_SCORER=rubric-v1`. The default scorer stays `HeuristicQualityScorer` (`heuristic-v0`).

This document is the spec. The code is `RubricQualityScorer` in `midplane/scoring.py`. It does not call a model, and it does not export training data.

> RECONCILE with `episode_schema.sql`
>
> RECONCILE with `episode_example.json`
>
> RECONCILE with `dev_guild_prompt_templates.md`

`dev_guild_prompt_templates.md` wins on what "done" means for a role, once that file defines it. Until then the checks below are the v1 substance rules.

## Score range and version

| | |
| --- | --- |
| `score_version` | `rubric-v1` |
| Range in v1 | `0.0` to `0.95`, in steps of `0.05` |
| Perfect v1 episode | `0.95` |
| `1.0` | Unused. The `llm_judge` weight is `0.05` and contributes `0` while that criterion is absent |

The score is the sum of per-criterion points. Points are computed in hundredths of a point, then divided by 100, so the result does not depend on binary float addition. The same state always produces the same score and the same breakdown. The scorer does not read the clock, does not draw random numbers, and does not call a provider.

## How this relates to heuristic-v0

`heuristic-v0` is four checks (completion `0.40`, substance `0.30`, latency `0.15`, cost `0.15`) capped at `0.99`. That cap left `1.0` free for a later rubric. `rubric-v1` is that rubric for the checks that can be computed from the episode. It still leaves `1.0` free, and it names the leftover weight: `llm_judge`.

A perfect heuristic episode scores `0.99`. A perfect rubric-v1 episode scores `0.95`. Those numbers are not on one scale. Compare scores only inside one `score_version`.

`StubQualityScorer` (`stub-v0`) is still the first-slice function. Pass it as `scorer=` to inject it. `MIDPLANE_SCORER` does not select it.

| `MIDPLANE_SCORER` | Scorer |
| --- | --- |
| Unset, empty, or `heuristic-v0` | `HeuristicQualityScorer` |
| `rubric-v1` | `RubricQualityScorer` |
| Any other value | The run raises `ValueError` before the graph starts |

An explicit `scorer=` argument on `run_review` wins over the environment variable. Latency and cost budgets on the rubric default to `30000` ms and `1.0` USD, the same constructor defaults as the heuristic and the same numbers as the router defaults. The rubric does not read `MIDPLANE_MAX_COST` or `MIDPLANE_MAX_LATENCY_MS`.

## Criteria

Weights sum to `1.00`. v1 fills every weight except `llm_judge`.

| Criterion | Weight | v1 |
| --- | --- | --- |
| `completion_trace` | 0.30 | Computed |
| `output_substance` | 0.30 | Computed, by task type |
| `latency_budget` | 0.15 | Computed |
| `cost_budget` | 0.10 | Computed |
| `error_retry_hygiene` | 0.10 | Computed |
| `llm_judge` | 0.05 | Absent. `points` is `0`, `ratio` is null, `present` is false |

Each computed criterion has a ratio of `0`, `0.5`, or `1`. Points are `weight * ratio`. `latency_budget` and `cost_budget` are pass or fail only (`0` or `1`).

### Task type

Substance and the worker-node check use one task type, resolved in this order:

1. `task.role`, lowercased, with `-` turned into `_`. `code_review` and `review` are `code_review`. `schema_agent` and `schema` are `schema_agent`. Any other non-empty role, other than `auto` and `question`, is `unknown` and stops the search.
2. `task.task_type`, then `task.agent`, with the same aliases.
3. `plan.steps[0]`, with the same aliases.
4. Otherwise `unknown`.

### `completion_trace` (0.30)

The trace is intact when all of these hold:

- Every name in `run_id`, `source`, `task`, `plan`, `model_choices`, `tool_calls`, `cost`, `latency_ms`, `outcome`, and `trace` is present and not null.
- `trace` is a non-empty list of objects. Each object has a non-empty string `node`.
- The node set includes `supervisor`, `router`, and `episode_writer`.
- The last event's node is `episode_writer`. When that event has an `event` field, the value is `end`.
- When the task type is `code_review` or `schema_agent`, that worker node is in the trace. An `unknown` task type has no worker requirement.

| Ratio | When |
| --- | --- |
| 1 | The trace is intact and `outcome` is `success` with `error` null |
| 0.5 | The trace is intact and the outcome is anything else |
| 0 | The trace is not intact |

A missing `cost` or `latency_ms` fails this criterion and also fails the budget criterion that reads that field. The checks stay independent.

### `output_substance` (0.30)

`code_review`. A finding counts when it is an object with `severity` of `info`, `warn`, or `block`, and a non-empty string `detail`. It cites the input when `ref` is a non-empty string and any of these hold:

- `ref` is `diff`.
- `ref` matches `L` plus a line number, and that line number is between 1 and the number of lines in `task.diff`.
- `ref` has at least 4 characters and occurs inside `task.diff`.

| Ratio | When |
| --- | --- |
| 1 | `output.summary` is a non-empty string, and at least one finding counts and cites the input |
| 0.5 | At least one finding counts, and either none of them cite the input or `summary` is blank |
| 0 | No finding counts |

`schema_agent`. A step counts when it is an object with non-empty string `action` and `connector`.

| Ratio | When |
| --- | --- |
| 1 | `output.summary` is a non-empty string, and at least one strategy has a non-empty string `id` and at least one step that counts |
| 0.5 | At least one strategy has a non-empty `steps` list of objects, and the full check failed |
| 0 | No such strategy |

`unknown` is ratio `0`. Clearance, the website agent, and any later role stay here until a substance rule is added.

### `latency_budget` (0.15)

Ratio `1` when `latency_ms` is an int or float, is not a bool, and is between `0` and `max_latency_ms` inclusive. Otherwise ratio `0`. The default ceiling is `30000`.

### `cost_budget` (0.10)

Ratio `1` when `cost` is an object, `cost.total_usd` is an int or float, is not a bool, and is between `0` and `max_cost_usd` inclusive. Otherwise ratio `0`. The default ceiling is `1.0`. A missing cost is not treated as zero. The writer still stores a zero cost before scoring when the run never recorded one, which is the heuristic's behavior and lets that run earn the point.

### `error_retry_hygiene` (0.10)

Attempts are `model_choices` entries with `kind` equal to `attempt`. Route records are ignored. The retry budget is one fallback: at most two attempts.

| Ratio | When |
| --- | --- |
| 1 | `outcome` is `success`, `error` is null, `tool_calls` is a list with no truthy `error`, and the attempt statuses are empty, `success`, or `success` then `success` |
| 1 | `outcome` is `error`, `error` is a non-empty string, there are at most two attempts, and every attempt has `status` `error` plus a non-empty string `error` |
| 1 | `outcome` is `not_executed`, `error` is null, there are no attempts, and no tool call carries an error |
| 0.5 | `outcome` is `success`, `error` is null, no tool call carries an error, and the attempts are exactly one `error` with a non-empty `error` string followed by one `success` |
| 0 | Any other shape, including three or more attempts, a success with `error` set, an error outcome with a blank `error`, or a tool error on a success |

### `llm_judge` (0.05)

Absent in v1. The criterion is always `status: absent`, `present: false`, `ratio: null`, and `points: 0`. A judge score already sitting on the state or inside `output` does not change the total. v1 does not call a judge model.

A later version can fill this weight. The judge's own run stays its own episode, as the [mid-plane flywheel](mid-plane.md#quality-scoring) describes. v1 does not choose the field that judge will write.

## Breakdown

The writer stores the breakdown on the episode it already persists. `outputs` is JSON and already accepts extra keys (`additionalProperties: true` on the gateway episode). No column is added and no migration is added.

When the selected scorer has `breakdown`, the writer copies `output` and sets `outputs.score_breakdown` to that dict. The copy happens after `score(state)`, so the scorer reads the worker output, not its own breakdown. `HeuristicQualityScorer` and `StubQualityScorer` have no `breakdown`, so their episodes keep the worker output unchanged.

`score_breakdown` looks like this:

```json
{
  "score_version": "rubric-v1",
  "score": 0.95,
  "max_score": 0.95,
  "reserved_weight": 0.05,
  "criteria": {
    "completion_trace": {"weight": 0.30, "ratio": 1.0, "points": 0.30, "status": "pass", "reason": "..."},
    "output_substance": {"weight": 0.30, "ratio": 1.0, "points": 0.30, "status": "pass", "reason": "...", "task_type": "code_review"},
    "latency_budget": {"weight": 0.15, "ratio": 1.0, "points": 0.15, "status": "pass", "reason": "...", "latency_ms": 4, "max_latency_ms": 30000},
    "cost_budget": {"weight": 0.10, "ratio": 1.0, "points": 0.10, "status": "pass", "reason": "...", "total_usd": 0.0, "max_cost_usd": 1.0},
    "error_retry_hygiene": {"weight": 0.10, "ratio": 1.0, "points": 0.10, "status": "pass", "reason": "..."},
    "llm_judge": {"weight": 0.05, "ratio": null, "points": 0.0, "status": "absent", "reason": "absent in rubric-v1", "present": false}
  }
}
```

`score` equals the sum of `criteria.*.points`. `status` is `pass`, `partial`, `fail`, or `absent`.

The existing JSONL export serializes `outputs` as the assistant message. It is unchanged as a command: same flags, same defaults, same split. With the default scorer the assistant JSON has no `score_breakdown`. With `rubric-v1` selected, that key is inside `outputs`, so it shows up in the assistant message the exporter already writes.

## Open questions

1. **Column vs `outputs`.** v1 stores the breakdown in `outputs.score_breakdown` so this change does not migrate the database. If `episode_schema.sql` or `episode_example.json` wants a dedicated column, or forbids extra output keys, that schema change belongs with the episode schema reconcile. The writer would move the dict then.
2. **Budgets.** Should the rubric ceilings follow `MIDPLANE_MAX_COST` and `MIDPLANE_MAX_LATENCY_MS`, or stay on the scorer defaults (`1.0` USD, `30000` ms)? v1 uses the defaults so the environment variable only selects the scorer.
3. **Other roles.** Clearance and the website agent score `0` on `output_substance`. Which checks should each role grow, and does `dev_guild_prompt_templates.md` already define them?
4. **Judge slot.** Which field a future judge writes, whether `0.05` is the right weight, and how its reasoning is stored. The mid-plane says the reasoning column follows the episode schema, and that the judge run is its own episode. v1 ignores any judge payload so the slot cannot be turned on by data, and it does not add a paid call.
5. **Shared score thresholds.** `0.95` (perfect rubric-v1) and `0.99` (perfect heuristic-v0) will not pass the same `--min-score` the same way. Whether export should filter on `score_version`, and whether it should strip `score_breakdown` from the assistant message, belongs to the export half of the tracker row. This spec does not change export behavior.
6. **Scale.** If `episode_schema.sql` says `quality_score` is not a float in `[0, 1]`, both this rubric and the heuristic change with it.

## Related documents

- [Episode flywheel v0](episode-flywheel.md)
- [Mid-plane architecture](mid-plane.md)
- [90-day tracker](../plan/90-day-tracker.md)
