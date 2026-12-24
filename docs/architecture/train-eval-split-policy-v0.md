# Train/eval split policy and frozen eval-manifest contract v0

This document is the v0 contract for [Open Question #11](mid-plane.md#open-questions) in `docs/architecture/mid-plane.md`: whether the train/eval split rule is time-based or a hash of `run_id`.

The answer in this contract is neither rule alone. A single blanket split is insufficient across the three stored `source` partitions (`dev_guild`, `trading`, `app`). `dev_guild` and `app` default to deterministic `hash_run_id`. `trading` defaults to chronological `time_cutoff`. Once a `run_id` is recorded in a frozen eval manifest, that run stays in `eval` on every later assignment.

`MIDPLANE_SPLIT_POLICY_ENABLED` defaults off. This change does not edit the graph, the store, the exporter, or the trading control path. With the flag off, runs, listings, and the existing export command behave as they do today. The evaluator is a pure function a later export path can call. It does not enable training exports.

This contract governs split determinism and leakage prevention only. It does **not** authorize or enable any training export. Qualified-lawyer sign-off, consent recording for faces, voices, recordings, and likeness, pre-export redaction, and curation / human-acceptance gates all remain required upstream and downstream. Trading remains paper-only.

## Why one rule is not enough

The [episode flywheel](mid-plane.md#from-episodes-to-training-and-eval-data) already requires a frozen, disjoint set of eval `run_id`s. The current exporter in `midplane/export.py` assigns every source with one hash:

```text
SHA-256(f"{seed}:{run_id}") → first 8 bytes as a big-endian int → modulo 10_000
eval when bucket < round(eval_fraction * 10_000)
```

That hash is the right default for `dev_guild` and `app`. Those partitions are engineering and product runs. A hash of `run_id` keeps an episode in the same set across re-exports, stays balanced at `eval_fraction`, and does not depend on wall-clock order.

`trading` is different. Trading episodes are paper-only research records whose meaning is tied to market regime and calendar time. A hash split can place a later episode in `train` and an earlier episode in `eval`, which leaks a future regime into a past evaluation window. `trading` therefore defaults to `time_cutoff`: an episode is `eval` when `created_at >= eval_since_utc`, and `train` otherwise.

The checked-in `trading` cutoff is `null`. A `null` cutoff is unconfigured, not an implied date. Assignment of a `trading` episode fails closed until an explicit UTC cutoff is supplied at export time or written into a validated policy.

## Feature flag

`split_policy_enabled_from_env` reads `MIDPLANE_SPLIT_POLICY_ENABLED`.

| Value after strip and lowercasing | Enabled |
| --- | --- |
| `1`, `true`, `yes`, `on` | yes |
| missing, empty, `0`, `false`, or any other string | no |

The default is off. Loading `config/train_eval_split_policy.yaml` is always allowed so tests can validate the file. The flag is the switch a later wiring change reads before it treats a split decision as an input to a future export. Turning the variable on does not by itself write a training file, record consent, or record a lawyer sign-off.

When the flag is off, `evaluate_split_policy` and the helper entrypoints `assign_episode` and `partition_episodes` report disabled / no-op. They return empty train and eval sets, `enabled=False`, and reason `feature_flag_disabled`. They do not assign splits, and they do not change `midplane/export.py` defaults. Tests may pass `enabled=True` to exercise the policy without changing the process environment.

## Policy file

`config/train_eval_split_policy.yaml` is the policy of record. `load_split_policy` reads it with `yaml.safe_load`. Failures raise `SplitPolicyError`, a `ValueError`.

Checked-in defaults:

| Field | Value |
| --- | --- |
| `policy_version` | `train-eval-split-policy-v0` |
| `enabled_by_default` | `false` |
| `buckets` | `10000` |
| `dev_guild` | `rule: hash_run_id`, `eval_fraction: 0.2`, `seed: dejavu-midplane-v0` |
| `app` | `rule: hash_run_id`, `eval_fraction: 0.2`, `seed: dejavu-midplane-v0` |
| `trading` | `rule: time_cutoff`, `eval_since_utc: null`, `paper_only: true` |
| `frozen_eval_manifest.enforce_pinning` | `true` |
| `frozen_eval_manifest.fail_on_leakage` | `true` |

`enabled_by_default` stays `false` in v0. The process flag is the only runtime switch. `buckets` must be `10000` so `hash_run_id` stays identical to `midplane.export.is_eval`. `trading.paper_only` must stay `true`. `enforce_pinning` and `fail_on_leakage` must stay `true`.

Unknown keys, a missing required source, an extra source, or a weakened fail-closed flag fail validation.

## Split rules

Only two rules are valid.

### `hash_run_id`

Used by `dev_guild` and `app`.

1. `seed` must be a non-empty string.
2. `eval_fraction` must be a number in `[0.0, 1.0]`. A bool is rejected.
3. The bucket formula is exactly the formula in `midplane.export.is_eval`:

```python
digest = hashlib.sha256(f"{seed}:{run_id}".encode()).digest()
bucket = int.from_bytes(digest[:8], "big") % 10000
is_eval = bucket < round(eval_fraction * 10000)
```

4. The same `(seed, run_id, eval_fraction)` always yields the same set. Changing `seed` or `eval_fraction` can move a run that is **not** pinned. A pinned run does not move.

### `time_cutoff`

Used by `trading`.

1. The effective cutoff is `time_cutoff_overrides[source]` when that override is present, otherwise the rule's `eval_since_utc`.
2. A missing, empty, `null`, naive, non-UTC, or unparseable cutoff fails closed.
3. The episode `created_at` must be a parseable UTC timestamp. Missing, empty, naive, non-UTC, or unparseable `created_at` fails closed.
4. The episode is `eval` when `created_at >= eval_since_utc`, otherwise `train`. The comparison is inclusive on the cutoff.

`parse_utc_timestamp` accepts ISO-8601 UTC timestamps of the form `YYYY-MM-DDTHH:MM:SS(.ffffff)?Z` or the same instant with `+00:00`. It rejects naive timestamps, non-UTC offsets, date-only strings, and malformed text.

## Frozen eval-set manifest

The eval split is a frozen, disjoint set of `run_id`s. `build_frozen_eval_manifest` writes that set. `load_frozen_eval_manifest` reads it.

Manifest JSON:

```json
{
  "policy_version": "train-eval-split-policy-v0",
  "run_ids": ["run-a", "run-b"],
  "sha256": "<hex digest>"
}
```

`run_ids` are unique, non-empty, and sorted. `sha256` is the SHA-256 of the canonical JSON of `{"policy_version", "run_ids"}` with sorted keys and compact separators.

Pinning rules:

1. Assignment checks the frozen set first. If `run_id` is in `frozen_eval_ids`, the decision is `eval` with `reason="frozen_eval_manifest"`, even when the hash bucket or the timestamp would place the run in `train`.
2. A pinned `run_id` can never leak into `train` on a later export, even if `eval_fraction`, `seed`, or `eval_since_utc` changes.
3. `build_frozen_eval_manifest(run_ids, *, policy_version, existing=None)` unions the new ids with any existing frozen ids. The frozen eval set is strictly monotonic and append-only. Ids are never removed.
4. If `existing` is supplied and its `policy_version` differs, construction fails closed.
5. After partition, train and eval `run_id` sets must be disjoint. Every pinned id that appeared in the input must be in eval. A violation raises `SplitPolicyError`.

The digest recorded on `SplitResult.manifest_sha256` is the SHA-256 of the canonical JSON of the sorted frozen ids used for that partition. An empty frozen set still has a digest.

## Assignment order

`assign_episode` and `partition_episodes` are pure. They perform no I/O and do not call `midplane.export`.

When the policy is enabled, assignment of one episode is:

1. `run_id` and `source` must be non-empty strings.
2. Unknown `source` fails closed.
3. Frozen pinning, when the `run_id` is in `frozen_eval_ids`.
4. Otherwise apply the source rule (`hash_run_id` or `time_cutoff`).
5. Unknown `rule` fails closed.

`partition_episodes` assigns every episode, then checks:

- no duplicate `run_id` in the input
- train and eval sets are disjoint
- no pinned id appears in train
- every input `run_id` appears in exactly one of train or eval

`SplitResult` records provenance: `policy_version`, a per-source rule summary, `train_run_ids`, `eval_run_ids`, `pinned_eval_run_ids`, and `manifest_sha256`. Id lists are sorted.

## Fail-closed validation

`SplitPolicyError` is raised, and no split is returned, when any of the following is true:

| Condition | Why it fails closed |
| --- | --- |
| Unknown `source` | The three stored partitions are the only legal sources |
| Unknown `rule` | Only `hash_run_id` and `time_cutoff` are defined |
| `eval_fraction` outside `[0.0, 1.0]`, or a bool | The hash threshold would be undefined |
| `rule == "time_cutoff"` and effective `eval_since_utc` is missing, empty, `null`, naive, non-UTC, or unparseable | A chronological holdout without a cutoff would silently hash or include the future |
| Checked-in `trading.eval_since_utc` is `null` and no override is supplied | The default trading policy is unconfigured on purpose |
| `created_at` missing or unparseable on an episode evaluated under `time_cutoff` | Time order cannot be established |
| Duplicate `run_id` in the input, or overlapping train/eval membership | The split would not be a partition |
| Invalid policy YAML or invalid manifest JSON | The contract cannot be applied |
| Manifest digest mismatch, duplicate manifest ids, or a non-monotonic rebuild | The frozen set would no longer be trustworthy |

Loading the checked-in policy succeeds with `trading.eval_since_utc: null`. The failure happens at assignment, when a `trading` episode is actually split.

## What this change leaves in place

- `midplane/graph.py`, `midplane/store.py`, `midplane/export.py`, and `midplane/trading.py` are unchanged.
- `docs/plan/90-day-tracker.md`, `docs/architecture/mid-plane.md`, `README.md`, and `pyproject.toml` are unchanged, so this draft does not collide with open drafts that already edit those files. Open Question #11 is referenced from this spec.
- Trading stays paper-only. No broker client, no broker key, no exchange URL.
- Training export stays disabled. This module does not call the exporter and does not write JSONL.
- The legal sign-off gate is not implemented here and is not weakened here.
- Consent recording is not implemented here and is not weakened here.
- Pre-export redaction and curation / human-acceptance gates are not implemented here and are not weakened here.
- No new dependency. PyYAML is already required.
- v0 split policy is an assignment contract. It is not an exporter.

A later export path, if one is ever authorized, still has to compose the open draft contracts for scoring, retention and redaction, curation, consent, and qualified-lawyer sign-off. A split decision is necessary for a disjoint eval set. It is never sufficient to export.

## Open decisions for William

These decisions gate turning `MIDPLANE_SPLIT_POLICY_ENABLED` on, and they gate any later change that would wire this policy into the exporter.

1. The explicit UTC `eval_since_utc` for `trading`. The checked-in value is `null` and fails closed until that cutoff is confirmed.
2. Whether `dev_guild` and `app` keep `eval_fraction: 0.2` and seed `dejavu-midplane-v0`, matching the current exporter's default fraction.
3. Who may append `run_id`s to the frozen eval manifest, and where that manifest is stored once a first eval set is frozen.

## Related documents

- [Mid-plane architecture](mid-plane.md) (episodes, training export, Open Question #11)
- [Episode flywheel v0](episode-flywheel.md) (the current JSONL export shape and hash split)
- [Pull request #20](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/20) (consent recorder; a consent row is not an export authorization)
- [Pull request #32](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/32) (training export legal sign-off gate; this split policy does not replace it)
- [Pull request #37](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/37) (retention and pre-export redaction)
- [Pull request #38](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/38) (episode curation and human acceptance)
