# Risk register

Risks to the Unified AI Platform mid-plane that are evidenced in this repository or its pull requests. This register is a working list, not a plan of record. It does not change any control: trading stays paper-only, Clearance face/voice/recording steps stay held until consent is recorded, and nothing goes into a training export until a qualified lawyer signs off.

`tests/test_risk_register.py` checks the table format below, so CI fails if a row is malformed. The same test file also holds the dependency drift guard for R-001.

## Spec

Each risk is one row in the [register table](#register). Every column is required.

| Column | Meaning | Allowed values |
| --- | --- | --- |
| ID | Stable identifier. Never reused, even after a risk is closed. | `R-` followed by three digits, for example `R-001` |
| Risk | What could go wrong and what it would cause. One or two sentences. | Free text |
| Likelihood | How likely the risk is to happen in the next 90 days if nothing changes. | `low`, `medium`, `high` |
| Impact | How bad it is if it happens. | `low`, `medium`, `high` |
| Owner bot | Who watches the risk and proposes the mitigation. Decisions that need William (merges, spending, account access, legal, real money) still go to him. | `Platform Architect`, `Neutral Ops`, `Skeptic Lab`, `Clearance Orchestrator`, `William Peterson` |
| Mitigation | What reduces the risk, and what is already in place. | Free text |
| Status | Where the risk stands. | `open`, `mitigating`, `accepted`, `closed` |
| Evidence | A repo path, pull request, or issue that shows the risk is real. | Link or path |

Status meanings:

- `open`: known, no mitigation in place yet.
- `mitigating`: a mitigation exists in review or is partly in place.
- `accepted`: William decided to live with it. Record the date in the Mitigation column.
- `closed`: the mitigation is merged on `main` and verified. Keep the row.

Severity is not a separate column. Read it as likelihood × impact. Any `high`/`high` row is reviewed first.

Review: the weekly status report re-reads this register. Add a row when a pull request, incident, or CI failure shows a new risk. Do not delete rows.

## Register

| ID | Risk | Likelihood | Impact | Owner bot | Mitigation | Status | Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| R-001 | Unpinned transitive dependencies drift on a fresh install. `opentelemetry-api` 1.46.0 (2026-12-04) made `get_logger` arguments keyword-only, and `fastapi==0.165.0` calls it positionally, so every gateway request raises `TypeError` and CI goes red on branches that did nothing wrong. | high | high | Neutral Ops | Pin `opentelemetry-api>=1.44.0,<1.46` (PR #22, also carried by #20 and this branch). `tests/test_risk_register.py` fails fast with this risk ID if the bad pair is installed. Follow-up: a lock file or constraints file for CI, and lift the pin when FastAPI ships a keyword-call fix (fastapi/fastapi#16871). | mitigating | [PR #22](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/22) |
| R-002 | Unmerged pull request backlog. Nothing merged to `main` this week; drafts #19, #20, #21, and #22 are open, and #19 and #21 are red until #22 lands. Branches drift from `main` and from each other, and later merges conflict. | high | medium | Platform Architect | Merge #22 first (William's call), then rebase #19 and #21. Keep new pull requests small and off files that open drafts touch. | open | [open pull requests](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pulls) |
| R-003 | The 90-day tracker is stale. Every row is marked `PLACEHOLDER`, several `in review` links point at the old stack (#2, #3, #7, #8, #9), and `dejavu_90day_plan.xlsx` is not in the repo, so status reports cannot be checked against a plan of record. | high | medium | Platform Architect | Transcribe the spreadsheet over the placeholder rows. PR #20 already edits the tracker, so tracker changes wait for #20 rather than being duplicated here. | open | [docs/plan/90-day-tracker.md](90-day-tracker.md) |
| R-004 | Training data without legal sign-off. `python -m midplane.export` can write train/eval JSONL from any episode today. Nothing in the command checks for consent or a lawyer's sign-off, so a run could put personal or third-party material into a training set. | medium | high | Platform Architect | Policy: nothing goes into training until a qualified lawyer signs off. No training export is enabled or scheduled. Proposed (not in this change): an export gate that refuses to write without a recorded sign-off. | open | [midplane/export.py](../../midplane/export.py) |
| R-005 | Face, voice, and recording steps run without consent. Clearance desks such as `deepswap`, `eleven`, `did`, `cleanup`, and `otter` alter or capture people. | medium | high | Clearance Orchestrator | Owner decision 2026-11-28: `CLEARANCE_CONSENT_MODE` defaults to `block`, a request cannot weaken it, and with no `ConsentRecorder` the step stays held. Consent recorder v0 is in review in PR #20. | mitigating | [integration points](../architecture/integration-points.md) |
| R-006 | Paper-only trading is enforced only by an in-repo stub. `PaperOnlyTradingControlClient` refuses non-paper modes, but the external trading control service with hard limits and a kill switch does not exist yet. | low | high | Skeptic Lab | No broker SDK or credentials in the repo, `real_money` is false on every connector, and the approval queue refuses brokerage payloads. The tracker row "Enforce the trading control boundary in paper mode" is untouched. Real money stays off until hard external controls exist. | open | [midplane/trading.py](../../midplane/trading.py) |
| R-007 | Episodes do not match the team episode schema. `episode_schema.sql` and `episode_example.json` are not in the repo, so field names such as `quality_score`, `score_version`, and `created_at` are guesses, and exports built on them may need rebuilding. | medium | medium | Platform Architect | Reconcile against the team schema once it is checked in, then apply it as a migration. Exports keep `run_id` provenance so a dataset can be rebuilt. | open | [episode flywheel](../architecture/episode-flywheel.md) |
| R-008 | No per-run cost or trace export. Runs record trace events on the episode, but there is no tracing backend and no per-run cost, so spend from model calls cannot be seen or capped. | medium | medium | Neutral Ops | Tracker row "Stand up traces, metrics, and per-run cost" is untouched. No paid tracing service is set up from this repo. | open | [observability](../architecture/mid-plane.md#observability) |
| R-009 | Production auth verifiers are missing. `FakeOwnerVerifier` loads only in `MIDPLANE_ENV=test`, and there is no device-bound owner verifier, so approvals cannot be turned on in any shared environment. | low | high | Platform Architect | `MIDPLANE_APPROVALS` stays off in shared environments, and the decision route fails closed without a verifier. | mitigating | [multi-agent readiness](../status/multi-agent-readiness.md) |

## Proposed tracker change (not made here)

PR #20 edits `docs/plan/90-day-tracker.md`. To avoid a conflict, this change does not touch the tracker. After #20 merges, add this to the tracker's related documents:

- [Risk register](risk-register.md)
