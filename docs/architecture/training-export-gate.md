# Training export legal sign-off gate v0

No episode or run data leaves this repository for training, fine-tuning, or an eval-set export unless a recorded qualified-lawyer sign-off covers that data class. The gate is closed by default. This version stores no sign-off and enables no export.

The rules below are engineering controls. They are not legal conclusions about California, Illinois, any other US state, or the EU. Questions that need a lawyer are listed at the end and are not answered here.

## Purpose

The weekly review left "training exports with no legal sign-off gate" open. On `main`, `python -m midplane.export` will read the episode table and write JSONL for training and eval with no check for a lawyer, a waiver, or consent.

Owner policy, encoded in `midplane/training_export_gate.py` and enforced in front of that command:

- Clearance run records and other interaction data stay out of training until a qualified lawyer signs off on the legal drafts.
- Stripped Clearance records may feed router/eval training only after that sign-off and only when the sign-off attests that a disclaimer, a disclosure, and a waiver cover training use. Stripped means step digests, desk ids, outcomes, gate states, and approval outcomes. It does not mean brief text or handoff text. Approvers are by role only.
- Any record that touches a face, a voice, a recording, or a likeness also needs each subject's recorded consent. The consent hook defaults to no, which blocks.
- Publishing eval results is a separate data use. It needs its own lawyer sign-off and is blocked by default.

A consent row is not a lawyer sign-off. Draft [consent recorder v0](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/20) (`docs/architecture/consent-recorder.md`, not merged) says a consent record does not authorize training or export, and it stores `training_use` and `export_authorized` as false. This gate does not import that draft. It defines the hook the export path calls. Until a recorder is wired to that hook and a lawyer sign-off is recorded, the answer stays no.

## What main already does

Inspected on `main` at `00d66a8`. There is one real writer. The other paths read episodes or describe an export. They do not write a training file.

| Path | What it does | Gate in this version |
| --- | --- | --- |
| `python -m midplane.export`, `export_episodes`, `export_train_eval` in `midplane/export.py` | Reads the episode store and writes JSONL. `--out` writes one training file. `--out-dir` writes `train.jsonl` and `eval.jsonl`. The lines contain reconstructed prompts and outputs. | Wired in front. With no recorded sign-off the command exits 3, does not open the database, and does not create a file. |
| `training_record` in `midplane/export.py` | Builds one JSON object in memory. The schema registry reads this function's source for `export.jsonl`. | Called only after the gate allows a write. Calling it in-process is not an export. |
| `split_episodes`, `is_eval` | Hash split of run ids. No database and no file. | Not an export. |
| `read-episode-flywheel` in `midplane/agents/plan.py` | Planner text: "project the JSONL record the flywheel would export." It does not read the store and does not call the exporter. | Not an export. |
| `GET /v1/episodes`, `GET /v1/episodes/{episode_id}` in `midplane/gateway/app.py` | Client-scoped read API. The list returns a summary. The detail returns the episode, including trace. | Not gated. This is a product read, not the training writer. Whether it is a separate data use is an open question. `midplane/gateway/app.py` is already edited by draft PR #24. |
| `midplane/retrieval/episodes.py` | Chunks episode inputs, outputs, and findings into the retrieval index. | Not gated. Retrieval is not a training or eval-set export. |
| `midplane/connectors/registry.yaml` and `midplane/retrieval/connectors.yaml` | Describe the episode store as something that can export JSONL. | Catalog text. The writer is `midplane/export.py`. |
| Scripts, `render.yaml`, `fly.toml`, CI | No training job, no fine-tune, no eval publisher, no model-composition export. | Nothing to wire. |

`DATABASE_URL` and `MIDPLANE_DATABASE_URL` choose which database the writer would open. They do not grant a sign-off. `CLEARANCE_CONSENT_MODE` is not read by this gate. There is no flag that opens it.

No stripped-Clearance projector exists. No publisher of eval results exists. This version does not add either one.

`README.md` and `docs/architecture/episode-flywheel.md` still describe the unguarded command. Those files are already edited by open drafts (#24, #27, #31 for the README; #27 and #31 for the flywheel doc). This spec is the description that matches the command.

## Data classes

A request names one purpose and one or more data classes. The gate does not infer a class from prose inside a brief or a diff.

| Data class | What it is | Purpose that can name it |
| --- | --- | --- |
| `interaction` | Episode and other interaction data, including the full JSONL this command writes (prompts and outputs). | `training`, `fine_tuning`, `eval_set_export` |
| `clearance_run` | A Clearance run record, not the stripped projection. | `training`, `fine_tuning`, `eval_set_export` |
| `stripped_clearance` | Step digests, desk ids, outcomes, gate states, approval outcomes. No brief or handoff text. Approvers by role only. | `router_eval_training` only, and the projection must be `stripped` |
| `face_voice_recording_likeness` | The request touches a face, a voice, a recording, or a likeness. Required in addition to the class above, not instead of it. | The purpose of the underlying class |
| `eval_results_publication` | Publishing eval results. Not the `eval.jsonl` file, which is `eval_set_export` of the underlying rows. | `eval_results_publication` |

`export_train_eval` asks twice: once for `training` and once for `eval_set_export`. Both must allow. Neither request is `eval_results_publication`.

The command classifies rows it would write, and only when a caller passed sign-off records in process (the tests, or a future store). Markers are structural:

- `clearance_run` when `source` is `clearance`, an input `task_type`, `role`, or `agent` is `clearance`, a trace node or role is `clearance`, or a plan step is `clearance`.
- A modality when an input or trace field `modality` or `modalities` names one.
- A consent desk (`deepswap`, `eleven`, `did`, `cleanup`, `otter`, `sadtalker`, `kling`, `runway` from `CONSENT_DESKS`) forces all four modalities, because the desk says the row touches a person and this version will not guess which modality.
- Subject ids come from `subject`, `subjects`, `subject_id`, or `subject_ids` on the input or the trace. A desk or a modality with no subject id is `missing_subject` and denies.

Free text is not scanned. A face described only inside a brief is not detected. That gap is an open question, not a finding that the brief is safe to export.

With no sign-off records the command does not classify and does not open the database. The deny is recorded as `interaction` for the full projection, which is the class this command emits.

## Sign-off record

One record is one signature. There is no document body, sample, or template field. The gate refuses a reference that contains a newline or a `data:` URL, and it refuses a digest that is not 64 lowercase hex characters. It does not hash a file. It cannot prove the digest matches a document it does not have.

| Field | Rule |
| --- | --- |
| `sign_off_id` | Stable id, 1–128 characters, `[A-Za-z0-9][A-Za-z0-9._:-]*`. |
| `signer_role` | Exactly `qualified_lawyer`. That token is the role "qualified lawyer". `lawyer`, `attorney`, `counsel`, and `qualified lawyer` (with a space) do not match. |
| `jurisdiction_scope` | Tokens the lawyer listed, matched exactly. A wildcard does not cover a request. |
| `data_classes` | One or more classes from the table above. One record must cover every class the request requires. Partial records are not combined. |
| `document_ref` | Opaque reference, 1–256 characters, no leading or trailing space, no newline, not a `data:` URL. Not the document. |
| `document_sha256` | 64 lowercase hex characters. Not the document. |
| `signed_at` | UTC `YYYY-MM-DDTHH:MM:SSZ` or with microseconds, suffix `Z` only. Must be at or before the decision time. |
| `expires_at` | The same timestamp form, or null. Null is not treated as expired. A value at or before the decision time is expired. A value at or before `signed_at` is malformed. |
| `revoked_at` | Null, or a revocation. Any non-null value denies, including a future timestamp. Revocation wins over expiry. |
| `training_use_instruments` | Subset of `disclaimer`, `disclosure`, `waiver`. All three are required when the request includes `stripped_clearance`. They attest that the digest covers those instruments. They are not the text. |

No record is shipped. `recorded_sign_offs()` returns an empty tuple. It does not read the environment, a file, or a database.

The jurisdictions the export command puts on every request are the owner-stated client footprint: `US-CA`, `US-IL`, `US-OTHER`, `EU`. A sign-off must list every one of those tokens before this command can write. The tokens are labels, not a determination of applicable law, and not a finding that the list is complete.

## Consent hook

```python
class TrainingExportConsentHook(Protocol):
    def subject_consents_to_training_export(self, *, subject_id: str, modality: str) -> bool:
        ...
```

`modality` is one of `face`, `voice`, `recording`, `likeness`. The default implementation is `NoTrainingExportConsent`, which returns `False`. The export command uses that default. A returned value other than `True`, or any exception, denies. The exception text is not copied into the audit log.

The hook is not `CLEARANCE_CONSENT_MODE`. `MIDPLANE_ENV=test` does not change it. Draft PR #20 is not imported. A future adapter may call that recorder, and that draft's own rule is that training use and export stay false, so an adapter that followed the draft would still return no until a lawyer changes that rule.

Subject ids are handles: `[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}`. Wildcards (`anyone`, `anybody`, `everyone`, `everybody`, `anything`, `any`, `all`, `*`, `whatever`, any case) deny. Every subject must pass for every modality on the request. One miss denies the batch.

## Decision rules

`evaluate` returns deny unless every rule below passes. The environment is not an input.

1. Purpose is one of `training`, `fine_tuning`, `eval_set_export`, `router_eval_training`, `eval_results_publication`.
2. The purpose may name only the classes in the table. `face_voice_recording_likeness` is additional. A request that has only that class is `purpose_not_allowed`.
3. `router_eval_training` requires `stripped_clearance` and projection `stripped`. Any other projection is `not_stripped`.
4. Every other purpose requires projection `full`. A stripped projection on a full class is `projection_mismatch`.
5. Jurisdictions are non-empty tokens. A wildcard is `wildcard_jurisdiction`. An empty list is `missing_jurisdiction`.
6. Modalities, when present, are the four names. Anything else is `unknown_modality`. Naming the biometric class without a modality is `missing_modality`. Naming a modality adds `face_voice_recording_likeness` to the classes the sign-off must cover.
7. At least one sign-off record was supplied. Otherwise `no_sign_off`.
8. One record must itself be active and must cover every required class, every requested jurisdiction, and, for stripped Clearance, all three training-use instruments. Otherwise the reason is `malformed_sign_off`, `wrong_signer_role`, `revoked`, `not_yet_active`, `expired`, `wrong_data_class`, `jurisdiction_gap`, or `missing_training_use_instruments`. When several records fail, the audit keeps going until one covers or the list ends. The reason on a deny is the last record's reason. Records are not merged.
9. If the request has modalities, every subject must have a hook answer of `True` for every modality. Otherwise `missing_subject`, `wildcard_subject`, `invalid_subject`, `missing_consent`, or `consent_hook_error`.

An unexpected exception inside the gate is `gate_error` and denies. It does not open the gate.

There is no test-only switch. Tests pass in-memory `LegalSignOff` values into `evaluate` or into the export functions. Those values are not a recorded sign-off, they are not loaded by the CLI, and `recorded_sign_offs()` does not return them. The CLI has no argument for a sign-off path, a document, or an override.

## Failure mode

Fail closed.

- No record: deny, before the episode database is opened and before any output path is created.
- Expired, revoked, not yet signed, wrong role, wrong class, missing jurisdiction, missing instrument: deny.
- Hook missing, hook returns no, hook raises: deny.
- Malformed record or malformed request: deny.
- The command exits 3 and prints `training export denied:` plus the reason codes. It does not print a document, a prompt, or an episode body.
- A bad `--eval-fraction` is still exit 2, and it is checked before the gate. It also creates no file.
- Exit 0 is the write path. The CLI cannot reach it in this version, because it does not pass records.

A deny does not delete a file that was already on disk. It does not open the destination, so it does not truncate one either.

## Audit log

Every `evaluate` appends one entry to an in-process `AuditLog`. Allow and deny both append. The entry has:

| Field | What it holds |
| --- | --- |
| `audit_id` | ULID. |
| `at` | Decision time, UTC, `Z` suffix. |
| `decision` | `allow` or `deny`. |
| `reason_codes` | One code from the rules above. An allow is `covered`. |
| `purpose` | The purpose, or `unknown` when the purpose was not one of the five. |
| `data_classes` | Known class tokens only. A string that is not a class is dropped, not copied. |
| `sign_off_ids` | Ids that match the id rule. Anything else is dropped. |
| `document_sha256` | Digests that are 64 lowercase hex characters. A document stuffed into this field is dropped. |
| `consent` | `not_required`, `granted`, `missing`, or `error`. |

The log does not store `document_ref`, document text, subject ids, prompts, or episode bodies. It is not written to disk and it is not a table. The CLI prints reason codes and discards the log when the process exits. Where a durable audit sink should live is an open question for the owner.

## What this version does not do

- No sign-off record is added, in code, in a migration, or in a fixture loaded by the command.
- No export is enabled. The CLI refuses.
- Trading controls are unchanged.
- No gateway route, no publisher of eval results, and no stripped-Clearance writer.
- No e-sign provider and no copy of a legal draft.
- `README.md`, the flywheel doc, the mid-plane doc, the 90-day tracker, and `pyproject.toml` are left as they are because open drafts already edit them.

## Open lawyer questions

These are questions. This spec does not answer them.

- Clients are in California, Illinois, other US states, and the EU. Is the label set `US-CA`, `US-IL`, `US-OTHER`, `EU` the right scope to require on a sign-off, or must each other US state be named? Does a lawyer need to be qualified in each of those places?
- Which statute applies to training on interaction data and on Clearance runs for those clients (including CCPA/CPRA, BIPA, and GDPR), and what must the legal drafts say before a sign-off is enough?
- Does a sign-off on interaction data also cover a Clearance run, or does a Clearance run need its own sign-off? The gate requires `clearance_run` when it sees a Clearance marker, in addition to `interaction`. That is an engineering default.
- For stripped Clearance records, is router/eval training a permitted use after a disclaimer, a disclosure, and a waiver? What must each instrument say, who must it bind, and is "approvers by role only" enough to keep a person from being identifiable?
- Is a null `expires_at` acceptable, or does a sign-off need a maximum lifetime? The field is nullable because that is the schema. Null is not a decision that the signature lasts forever.
- Is publishing eval results a separate data use from writing an eval-set file? The gate treats it as separate and blocks it by default. That is not a conclusion that every jurisdiction draws the same line.
- Does each subject's recorded consent, on top of the lawyer sign-off, satisfy face, voice, recording, and likeness rules in California, Illinois (including BIPA), other US states, and the EU? The consent draft's client-attestation question is still open there. This gate only asks the hook.
- The consent draft's direction for training is client authorization only (Option A), and that draft refuses training-use tokens. Does Option A replace, narrow, or sit beside per-subject consent for a training export?
- Do `GET /v1/episodes`, episode detail, and the retrieval index count as a training export, a disclosure, or a different use that this gate should also block?
- What is the retention and erasure rule for the allow/deny audit log if it is later stored? May it keep a sign-off id and a document digest after a deletion request?
- May several partial sign-offs be combined, or must one signature cover the whole request? The gate requires one signature.

## Open questions for the owner

- Where should a qualified lawyer's sign-off be recorded so `recorded_sign_offs()` can return it without an environment flag? This version has no store.
- Should the episode read API and the retrieval index sit behind this gate in a later change? They are not wired here, partly because `midplane/gateway/app.py` is already in draft PR #24.
- Should a durable audit log list run ids and subject handles, or keep omitting them so the log is not a second copy of personal data?
- Should free text in briefs, handoffs, and diffs be classified for faces, voices, recordings, and likeness before an allow, given that this version only sees structural fields?
