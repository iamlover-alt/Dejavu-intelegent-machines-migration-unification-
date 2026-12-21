# Episode retention and pre-export redaction v0

This document is the v0 contract for [Open Question #12](mid-plane.md#open-questions): how long checkpoints and episodes are kept, and what is stripped before an episode is exported.

The shape is fixed. Unconfirmed day counts stay the sentinel `PLACEHOLDER` until William confirms the windows. That is the same sentinel [pull request #30](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/30) uses in the price table and [pull request #36](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/36) uses for unconfirmed caps: a `PLACEHOLDER` is not a retention window, a legal hold period, or a deletion schedule.

`MIDPLANE_RETENTION_REDACTION` defaults off. This change does not edit the graph, the store, the exporter, or the trading control path. With the flag off, runs, listings, and the existing export command behave as they do today. Retention planning is dry-run only. The sanitizer is a pure function a later export path can call. It does not enable training exports, and it does not replace or bypass the legal sign-off gate.

## Feature flag

`retention_redaction_enabled_from_env` reads `MIDPLANE_RETENTION_REDACTION`.

| Value after strip and lowercasing | Enabled |
| --- | --- |
| `1`, `true`, `yes`, `on` | yes |
| missing, empty, or any other string | no |

The default is off. Loading `config/retention_policy.yaml` is always allowed so tests can validate the file. The flag is the switch a later wiring change reads before it plans retention or sanitizes an episode for a future export. Turning the variable on does not by itself delete a row, archive a row, or write a training file.

## Two records, two keys

Checkpoints and episodes stay distinct, matching the [shared state](mid-plane.md#shared-state-and-checkpoints) decision:

| Record | Key | Role |
| --- | --- | --- |
| Checkpoint | `thread_id` | Operational snapshot. Resume and debug use it. Checkpoints may expire. |
| Episode | `run_id` | Long-lived identity. One run, one episode. Training, eval, and audit stand on `episodes` after a checkpoint has expired. |

A retention plan classifies each record on its own. Expiring a checkpoint does not expire the episode for the same run. The episode `source` is `dev_guild`, `trading`, or `app` on the current schema. Clearance is a route, not a fourth stored source on `main`: a Clearance run today writes `source` `dev_guild` (gateway) or the caller's source, with `role` / `task_type` `clearance`. This policy still names `clearance` as its own source class so a later schema can store it, and the sanitizer treats an episode as Clearance when `source` is `clearance` or when the payload identifies a Clearance run (`inputs.role`, `inputs.agent`, `plan.agent`, or `task_type` equal to `clearance`).

## Retention policy

`config/retention_policy.yaml` is the policy of record. `load_retention_policy` reads it with `yaml.safe_load`. `parse_retention_policy` validates a mapping. Failures raise `RetentionPolicyError`, a `ValueError`.

```yaml
schema_version: "retention-policy/v0"   # required, exact
policy_version: "retention-redaction-v0"
dry_run: true                           # required true in v0
fail_closed: true                       # required true in v0
sources: {}                             # required mapping, one entry per source
redaction: {}                           # required mapping
```

Unknown keys are rejected at the top level, on a source, on a record class, and on the redaction block. Every source in `{dev_guild, trading, app, clearance}` is required. Each source has `checkpoint` and `episode`. Each of those has `keep_days`, `archive_after_days`, and `purge_after_days`. A day count is an int `>= 0`, or the string `PLACEHOLDER`. Bool, a negative number, a float, and any other string are rejected.

Checked-in windows are all `PLACEHOLDER`. This file does not invent a day count.

| Source | Checkpoint windows | Episode windows |
| --- | --- | --- |
| `dev_guild` | `PLACEHOLDER` | `PLACEHOLDER` |
| `trading` | `PLACEHOLDER` | `PLACEHOLDER` |
| `app` | `PLACEHOLDER` | `PLACEHOLDER` |
| `clearance` | `PLACEHOLDER` | `PLACEHOLDER` |

Fail-closed defaults in the same file:

- `dry_run: true`. v0 never deletes, archives, or mutates a database row.
- `fail_closed: true`. A missing timestamp, an unknown source, an unknown record kind, or any `PLACEHOLDER` window classifies the record as `keep`.
- Legal hold wins over every window.
- Redaction is fail-closed. A sanitizer error, a biometric or media touch, or a consent-gated desk blocks the export payload.

`policy_version` is copied onto every `RetentionPlan` and every `RedactionReport`. Bump it when a `PLACEHOLDER` window becomes a day count, or when the redaction rules change.

## Dry-run RetentionPlan

`plan_retention(records, *, policy, now)` is pure. It evaluates the records it is given and returns a `RetentionPlan`. It does not open a database, delete a row, or write a file. `now` is an explicit UTC timestamp so the same inputs classify the same way.

Each input record is a mapping:

| Field | Rule |
| --- | --- |
| `kind` | `checkpoint` or `episode` |
| `thread_id` | Required when `kind` is `checkpoint` |
| `run_id` | Required when `kind` is `episode` |
| `source` | `dev_guild`, `trading`, `app`, or `clearance`. A Clearance run whose stored source is still `dev_guild` may pass `source: clearance` to the planner, or pass `role: clearance` |
| `created_at` | UTC timestamp. Missing or unreadable timestamps fail closed to `keep` |
| `legal_hold` | Bool. True classifies the record as `legal_hold` |

The plan has four lists. A record appears in exactly one:

| Bucket | Meaning in v0 |
| --- | --- |
| `keep` | Still inside the keep window, or the window is unconfirmed, or the record failed closed |
| `archive_eligible` | Past `archive_after_days` and not yet past `purge_after_days`. Eligibility only. Nothing is archived |
| `purge_eligible` | Past `purge_after_days`. Eligibility only. Nothing is deleted |
| `legal_hold` | Hold is set. The record stays, regardless of age |

Classification, first match wins:

1. `legal_hold` is true → `legal_hold`
2. `kind`, `source`, identity, or `created_at` is missing or unknown → `keep`
3. Any of that record class's three windows is `PLACEHOLDER` → `keep`
4. Age in whole days `< keep_days` → `keep`
5. Age `< purge_after_days` and age `>= archive_after_days` → `archive_eligible`
6. Age `>= purge_after_days` → `purge_eligible`
7. Otherwise → `keep`

Age is the UTC difference between `now` and `created_at`, floored to whole days. A timestamp equal to `now` is age 0.

Because every checked-in window is `PLACEHOLDER`, a plan built from the default policy puts every non-held record in `keep`. Tests that need `archive_eligible` or `purge_eligible` pass a policy whose windows are integers. Those integers are fixtures. They are not confirmed retention periods.

The plan object:

```json
{
  "dry_run": true,
  "policy_version": "retention-redaction-v0",
  "keep": [],
  "archive_eligible": [],
  "purge_eligible": [],
  "legal_hold": []
}
```

Each list item copies `kind`, the identity key, `source`, `created_at`, and a `reason` (`legal_hold`, `window_unconfirmed`, `within_keep_window`, `archive_window`, `purge_window`, or `fail_closed`). The planner never returns a mutation, a SQL statement, or a delete list that a caller could apply by accident. A later version that actually expires checkpoints needs confirmed windows, an explicit non-dry-run mode, and a separate review. That version is not this one.

## Pre-export stripping and redaction

`strip_episode_for_export(episode, *, policy=None)` is the sanitizer. `EpisodeRedactor` is the same contract as an object. Both are pure, deterministic, and fail-closed. They run on a copy of the episode. They do not write the store, and they do not call `midplane.export`.

This sanitizer is the step that a future export must run **before** any payload leaves the process. It does **not** enable training exports. It does **not** replace or bypass the legal sign-off gate. A sanitized episode is still not authorized for training, fine-tuning, or eval-set export. Sign-off, consent, and the closed export gate remain separate decisions.

Return value:

| Field | Meaning |
| --- | --- |
| `sanitized` | The stripped episode mapping, or `null` when the export is blocked |
| `report` | A `RedactionReport` |

When the sanitizer blocks, `sanitized` is `null` and `blocked_reasons` is non-empty. The original episode is not returned.

### Universal redaction

Every source, including Clearance after the allowlist projection, runs the same secret and PII pass on remaining strings.

Secrets and credentials, replaced with a labelled token such as `[REDACTED:api_key]`:

- API keys and secret-looking tokens (`sk-`, `AKIA`, `ghp_`, `xox`, and `api_key` / `secret` / `password` assignments)
- Bearer tokens and `Authorization` headers
- Cookies and `Set-Cookie` values
- PEM private keys
- Session tokens and `session_id` / `session_token` values

Common PII:

- Email addresses
- Phone numbers
- US Social Security numbers

Dict keys whose names are in the secret-key set (`api_key`, `authorization`, `cookie`, `password`, `private_key`, `secret`, `session_token`, `token`, and the same names with `-`) have their values replaced. Nested mappings and lists are walked. The walk is deterministic: mapping keys are processed in sorted order, and the same input yields the same output.

The replacement never copies the raw secret or the raw PII into the report.

### Clearance strict allowlist

For a Clearance episode, owner policy is an allowlist. The sanitizer keeps only stripped-down run metadata:

| Kept | Rule |
| --- | --- |
| `run_id` | Episode key |
| `source` | Provenance |
| `created_at` | Writer timestamp |
| `outcome` | Run outcome |
| `quality_score` | Score |
| `score_version` | Scorer version |
| `latency_ms` | Run latency |
| `cost` | Cost object, after the universal redaction pass |
| `step_digests` | SHA-256 digests of steps. Raw handoff text is not a digest |
| `desk_ids` | Desk / agent ids that ran |
| `gate_states` | Gate and proposed-state metadata |
| `approval_outcomes` | Outcome per approval. Each approver is reduced to `role` only |

Approvers lose names, emails, and personal ids. A string approver becomes `{"role": "unknown"}` unless the value is already a role token with no `@` and no whitespace. Brief text, handoff text, raw free-text inputs, and raw free-text outputs are stripped. `inputs`, `plan`, `tool_calls`, `model_choices`, `outputs`, and `trace` are not copied onto the sanitized Clearance payload. Digests, desk ids, and gate states are lifted from those fields when present.

### Biometric and media fail-closed block

Any episode that touches faces, voices, recordings, likeness, or a consent-gated desk is blocked. Consent-gated desks in this contract are `deepswap`, `eleven`, `did`, `cleanup`, `otter`, `sadtalker`, `kling`, and `runway`, matching the Clearance consent list. The named desks `sadtalker`, `kling`, and `runway` stay on that list until a review removes them.

Detection looks at desk ids, step agent ids, and string values. A match sets `sanitized` to `null` and adds `consent_required` to `blocked_reasons`. The block runs before the allowlist projection, so a blocked Clearance episode does not emit even the stripped metadata payload.

Other fail-closed blocks:

| Reason | When |
| --- | --- |
| `invalid_episode` | The input is not a mapping, or `run_id` is missing |
| `consent_required` | Faces, voices, recordings, likeness, or a consent-gated desk |
| `sanitizer_error` | The sanitizer cannot finish. The original payload is not returned |

### RedactionReport

The report is auditable and never carries a raw redacted value:

| Field | Contents |
| --- | --- |
| `policy_version` | Policy version that ran |
| `fields_stripped` | Sorted field paths that were removed or replaced |
| `patterns_redacted` | Mapping of pattern label to count. Labels only |
| `blocked_reasons` | Sorted reason strings. Empty when the payload is returned |
| `input_sha256` | SHA-256 of the canonical JSON of the input episode |
| `output_sha256` | SHA-256 of the canonical JSON of `sanitized`, or of JSON `null` when blocked |

Canonical JSON uses sorted keys and compact separators, the same form as `midplane.ids.canonical_json`. The same episode and policy produce the same sanitized payload and the same report.

## What this change leaves in place

- `midplane/graph.py`, `midplane/store.py`, `midplane/export.py`, and `midplane/trading.py` are unchanged.
- `docs/plan/90-day-tracker.md` and `docs/architecture/mid-plane.md` are unchanged, so this draft does not collide with open drafts that already edit those files.
- Trading stays paper-only. No broker client, no broker key, no exchange URL.
- Training export stays disabled. This module does not call the exporter and does not write JSONL.
- The legal sign-off gate is not implemented here and is not weakened here.
- No new dependency. PyYAML is already required.
- `PLACEHOLDER` windows are not filled in with guessed day counts.
- v0 retention is a plan. It is not a deleter.

## Open questions for William

These three decisions gate turning `MIDPLANE_RETENTION_REDACTION` on, and they gate any later change that would expire or delete a record.

1. What are the confirmed `keep_days`, `archive_after_days`, and `purge_after_days` for checkpoints (`thread_id`) and for episodes (`run_id`), per source (`dev_guild`, `trading`, `app`, `clearance`)? Every window in the checked-in policy is `PLACEHOLDER`.
2. May a Clearance episode leave the process at all after the strict allowlist strip, or must Clearance episodes stay in the store even in stripped form until a separate owner decision?
3. Who may set or clear a legal hold, and do consent-gated or biometric episodes stay blocked from every export even after consent is recorded?

## Related documents

- [Mid-plane architecture](mid-plane.md) (checkpoints, episodes, Open Question #12)
- [Episode flywheel v0](episode-flywheel.md) (the current JSONL export shape)
- [Integration points](integration-points.md) (Clearance gates and consent desks)
- [Pull request #30](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/30) (the `PLACEHOLDER` convention)
- [Pull request #32](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/32) (training export legal sign-off gate; this sanitizer does not replace it)
- [Pull request #36](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/36) (`PLACEHOLDER` caps and a default-off flag)
