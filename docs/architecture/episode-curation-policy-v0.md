# Episode curation and human-acceptance policy v0

This document is the v0 contract for [Open Question #14](mid-plane.md#open-questions) in `docs/architecture/mid-plane.md`: whether a human must accept an episode into a training export, or a quality bar is sufficient.

The default answer in this contract is fail-closed: a human must accept. A quality bar is defined so William can choose it later, and it is not the checked-in default. Numeric thresholds stay the sentinel `null` until William confirms them. A `null` threshold is not a score, a pass mark, or an implied `0.5`.

`MIDPLANE_EPISODE_CURATION` defaults off. This change does not edit the graph, the store, the exporter, or the trading control path. With the flag off, runs, listings, and the existing export command behave as they do today. The evaluator is a pure function a later export path can call. It does not enable training exports.

Curation eligibility is **necessary but never sufficient** for a training export. Passing this policy does not authorize training, fine-tuning, or eval-set export. Eligibility still has to compose under qualified-lawyer sign-off, consent recording for faces, voices, recordings, and likeness, and pre-export redaction.

## Feature flag

`is_curation_enabled` reads `MIDPLANE_EPISODE_CURATION`.

| Value after strip and lowercasing | Enabled |
| --- | --- |
| `1`, `true`, `yes`, `on` | yes |
| missing, empty, or any other string | no |

The default is off. Loading `config/curation_policy.yaml` is always allowed so tests can validate the file. The flag is the switch a later wiring change reads before it treats a curation verdict as an input to a future export. Turning the variable on does not by itself write a training file, record consent, or record a lawyer sign-off.

When the flag is off, `evaluate_curation_eligibility` returns `eligible=False` with reason `feature_flag_disabled`. Tests may pass `enabled=True` to exercise the policy without changing the process environment.

## Policy modes

`config/curation_policy.yaml` names one `default_mode` and an optional per-source override. The effective mode for an episode is the source override when that source is listed, otherwise `default_mode`. An unknown source fails closed.

| Mode | Rule |
| --- | --- |
| `human_required` | **Default, fail-closed.** Every episode needs an explicit human `accept` whose `episode_id`, `run_id`, `score_version`, and `policy_version` match the candidate and the active policy. A missing, stale, `reject`, or `hold` decision is not eligible. |
| `quality_bar` | Automatic eligibility when `quality_score` is at least an explicitly confirmed numeric `min_quality_score` and `score_version` is in `allowed_score_versions`. Sensitive data classes (`face`, `voice`, `recording`, `likeness`) still require both explicit human acceptance and verified consent, regardless of score. |
| `hybrid` | Auto-eligible above an explicitly confirmed high threshold (`min_quality_score`) for non-sensitive classes and non-high-risk sources. Human review is required for the borderline band (`borderline_min_quality_score` inclusive up to, but not including, the high threshold) and for sensitive data classes or high-risk sources such as `trading` and `clearance`. A score below the borderline band is not eligible. |

Checked-in defaults:

- `default_mode` is `human_required`.
- Every listed source (`dev_guild`, `app`, `trading`, `clearance`) overrides to `mode: human_required`.
- Every `min_quality_score` and `borderline_min_quality_score` is `null`.
- `allowed_score_versions` is empty. An empty list is unconfirmed, not an implicit allow-all.

`quality_bar` and `hybrid` fail closed with `unconfirmed_quality_threshold` when a required numeric threshold is `null`. Tests that need a passing quality bar pass a fixture policy whose thresholds are numbers. Those numbers are fixtures. They are not confirmed production thresholds.

## Necessary but never sufficient

A `CurationVerdict` with `eligible=True` means only that this curation policy would admit the episode. It is not an export authorization.

The evaluator always fail-closes unless the candidate attests the composing gates:

| Attestation on the candidate | Fail-closed reason when false |
| --- | --- |
| `redaction_passed` | `redaction_not_verified` |
| `legal_signoff_confirmed` | `legal_signoff_missing` |
| `consent_recorded` when any of `face`, `voice`, `recording`, `likeness` is present | `consent_not_recorded` |

Those booleans default to `False`. A caller that omits them cannot obtain `eligible=True`. This module does not call the redactor, the consent recorder, or the legal sign-off gate. It only refuses to mark an episode export-eligible when those attestations are missing.

Sensitive classes also require a valid human `accept`, even under `quality_bar` or `hybrid`. Consent without acceptance is not enough. Acceptance without consent is not enough.

## CurationDecision

A decision is an immutable record. Records are append-only. A later decision does not edit an earlier one.

| Field | Rule |
| --- | --- |
| `decision_id` | Non-empty stable id |
| `episode_id` | Episode key |
| `run_id` | Run key. One run, one episode |
| `decision` | `accept`, `reject`, or `hold` |
| `reviewer_id` | Non-empty. v0 does not yet enforce an allowlist |
| `reason` | Non-empty human reason |
| `score_version` | Scorer version the reviewer saw |
| `policy_version` | Curation policy version the reviewer applied |
| `decided_at` | Timezone-aware timestamp |

A decision matches a candidate when `episode_id` and `run_id` match, `score_version` equals the candidate's `score_version`, and `policy_version` equals the active `policy.policy_version`.

### Tie-breaking, revocation, and stale versions

1. Ignore decisions that do not match `(episode_id, run_id)`.
2. A matching `episode_id`/`run_id` whose `score_version` or `policy_version` differs is stale. Stale decisions do not grant eligibility. A prior `accept` is invalidated when the candidate's `score_version` or the active `policy_version` changes.
3. Among remaining valid decisions, the latest `decided_at` wins.
4. If two valid decisions share `decided_at`, fail closed: `reject` beats `hold` beats `accept`. `decision_id` is the last stable sort key.
5. Any valid `reject` or `hold` that is newer than a valid `accept` revokes eligibility.
6. In `quality_bar` and `hybrid`, an explicit valid `reject` or `hold` always blocks, even when `quality_score` exceeds the threshold. A later valid `accept` can restore eligibility only when every other gate still passes.

`applied_decision_id` on the verdict is the `decision_id` of the latest valid decision, or `null` when none matched.

## Evaluation

`evaluate_curation_eligibility(candidate, decisions, policy, *, enabled=None)` is pure and deterministic. It performs no I/O and does not mutate a database.

Order, collecting every applicable fail-closed reason:

1. Feature flag off → `feature_flag_disabled` (returned alone).
2. Unknown source → `unknown_source`.
3. `legal_signoff_confirmed` is not true → `legal_signoff_missing`.
4. `redaction_passed` is not true → `redaction_not_verified`.
5. Sensitive data class present and `consent_recorded` is not true → `consent_not_recorded`.
6. Sensitive data class present, or effective mode is `human_required`, or (`hybrid` and the source is high-risk) → require latest valid decision `accept`. Missing → `human_accept_missing`. Latest `reject` → `human_rejected`. Latest `hold` → `human_hold`.
7. `quality_bar` or `hybrid` on a non-sensitive, non-human-forced path:
   - required threshold is `null` → `unconfirmed_quality_threshold`
   - `quality_score` is `null` → `quality_score_missing`
   - `score_version` not in `allowed_score_versions` → `score_version_not_allowed`
   - `quality_bar` and score below `min_quality_score` → `quality_below_threshold`
   - `hybrid` and score below `borderline_min_quality_score` → `quality_below_threshold`
   - `hybrid` and score in the borderline band without a valid `accept` → the human-accept reasons above
   - latest valid `reject` or `hold` → `human_rejected` or `human_hold`

`eligible` is true only when the reason list is empty. Reasons are unique and sorted.

## Composition order

A future export path, if one is ever authorized, runs these open draft contracts in this order. None of them is on `main` today. This module does not import them.

1. Rubric Scorer v1 ([pull request #31](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/31)) writes `quality_score` and `score_version`.
2. Retention & Redaction v0 ([pull request #37](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/37)) decides retention and strips the export payload. Curation requires `redaction_passed`.
3. Episode Curation v0 (this contract) decides whether the episode may be considered for export.
4. Consent Recorder v0 ([pull request #20](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/20)) records consent for `face`, `voice`, `recording`, and `likeness`. A consent row does not authorize training or export.
5. Training Export Legal Sign-off Gate v0 ([pull request #32](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/32)) stays closed until a qualified lawyer signs off. Curation requires `legal_signoff_confirmed` so a caller cannot skip that gate by treating a curation pass as sufficient.

Curation sits in the middle of that list as a necessary filter. The later consent and legal gates still have to pass. The earlier scorer and redaction steps still have to have run.

## What this change leaves in place

- `midplane/graph.py`, `midplane/store.py`, `midplane/export.py`, and `midplane/trading.py` are unchanged.
- `docs/plan/90-day-tracker.md`, `docs/architecture/mid-plane.md`, `README.md`, and `pyproject.toml` are unchanged, so this draft does not collide with open drafts that already edit those files.
- Trading stays paper-only. No broker client, no broker key, no exchange URL.
- Training export stays disabled. This module does not call the exporter and does not write JSONL.
- The legal sign-off gate is not implemented here and is not weakened here.
- Consent recording is not implemented here and is not weakened here.
- No new dependency. Pydantic v2 and PyYAML are already required.
- `null` thresholds are not filled in with guessed scores.
- v0 curation is a verdict. It is not an exporter.

## Open decisions for William

These decisions gate turning `MIDPLANE_EPISODE_CURATION` on, and they gate any later change that would treat a quality bar as sufficient for a non-sensitive episode.

1. Default mode per source (`dev_guild`, `app`, `trading`, `clearance`): keep `human_required`, or switch a source to `quality_bar` or `hybrid`.
2. If `quality_bar` or `hybrid` is chosen: the confirmed numeric `min_quality_score`, the hybrid `borderline_min_quality_score`, and the `allowed_score_versions` list. Every checked-in threshold is `null`.
3. The reviewer allowlist: who may record `accept`, `reject`, or `hold`. v0 requires a non-empty `reviewer_id` and does not yet restrict which ids are valid.

## Related documents

- [Mid-plane architecture](mid-plane.md) (episodes, training export, Open Question #14)
- [Episode flywheel v0](episode-flywheel.md) (the current JSONL export shape)
- [Pull request #20](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/20) (consent recorder; a consent row is not an export authorization)
- [Pull request #31](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/31) (rubric scorer v1)
- [Pull request #32](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/32) (training export legal sign-off gate; curation does not replace it)
- [Pull request #37](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/37) (retention and pre-export redaction)
