# Consent recorder v0

Clearance desks that touch a face, a voice, a recording, or a likeness stay held until consent is on record. This document is the spec for that record. The store and the gate implement it. No e-sign vendor is connected. No gateway route writes consent.

Owner decision 2026-11-28: steps that touch faces, voices, or recordings are blocked until consent is recorded. `CLEARANCE_CONSENT_MODE` defaults to `block`. A request cannot weaken it. `warn` is refused outside `MIDPLANE_ENV=test`. With no recorder configured, the step stays held.

A consent record does not authorize training or export. Recording consent for a run does not put a face, a voice, a recording, or a likeness into a training set. Training exports stay disabled. Nothing enters training until a qualified lawyer signs off. Client authorization only (Option A) is the owner's direction for any future training use, and this recorder does not implement it. Each subject's own consent is still required before a face, voice, recording, or likeness step runs, including when a client has authorized a project.

Subjects may be in California, Illinois (BIPA), other US states, or the EU (GDPR). The record stores a jurisdiction hint. The hint does not change the gate. Retention and erasure are lawyer questions below. This version does not delete rows.

## Record

One row is one subject, one modality, and one evidence digest. The subject field is an id or a handle. It is not a face image, a voice sample, an embedding, or a biometric template. The recorder refuses a document body, a sample, or a template if a caller tries to attach one.

| Field | Rule |
| --- | --- |
| `id` | ULID assigned at insert. |
| `subject_id` | Handle, 1–128 characters, `[A-Za-z0-9][A-Za-z0-9._:@-]*`. Case-sensitive. Not a wildcard. |
| `subject_role` | Role slug such as `subject`, `client`, `guardian`, `performer`, or `representative`. The recorder stores the slug and does not decide who may consent for whom. |
| `modality` | One of `face`, `voice`, `recording`, or `likeness`. These are separate types. A row for one does not cover another. |
| `allowed_desks` | One or more desks from `CONSENT_DESKS`: `deepswap`, `eleven`, `did`, `cleanup`, `otter`, `sadtalker`, `kling`, `runway`. This is half of the scope. Adding a desk is a new signature, not an edit. |
| `allowed_uses` | One or more use tokens, matched exactly to the step's `scope` (`voice_clone`, `face_swap`, `transcription`, and other non-wildcard uses). This is the other half of the scope. Adding a use is a new signature, not an edit. |
| `consent_text_version` | Id of the consent text the subject signed. A different id is a different text and needs a new signature. |
| `training_use` | Always `false`. The column check is `training_use = 0`. A caller cannot set it true. |
| `export_authorized` | Always `false`. The column check is `export_authorized = 0`. A caller cannot set it true. |
| `method` | `esign` or `client_attestation`. E-sign is the record. Client attestation is the fallback when an e-sign packet is not available. Neither method calls a provider. |
| `evidence_ref` | Opaque id or hash from the signer or the attestation, at most 256 characters. Not a `data:` URL. Not the document. |
| `evidence_sha256` | 64 lowercase hex characters. The caller supplies the digest. This version does not hash a file, because it never accepts the file. Re-recording the same digest is idempotent. |
| `jurisdiction_hint` | Short token such as `US-CA`, `US-IL`, `US`, or `EU`. It is not a determination of applicable law. |
| `granted_at` | Timezone-aware UTC timestamp, stored as `YYYY-MM-DDTHH:MM:SS.ffffffZ`. |
| `expires_at` | Same timestamp form, or null. Null is not an approved "no expiry" policy. See [Withdrawal and expiry](#withdrawal-and-expiry-are-undecided). |
| `revoked_at` | Null until `revoke`. A later `record` of the same evidence does not clear it. What withdrawal means is undecided. |
| `supersedes_id` | Null on the first signature for this subject and modality. A renewal sets it to the earlier row's id. |
| `superseded_at` | Null until a later signature replaces this row. A replaced row is not active. |
| `superseded_by_id` | The id of the signature that replaced this row, or null. |
| `recorded_by_role` | Role slug of who recorded the row (`owner`, `counsel`, `operator`, `client_admin`). Not a biometric and not an authenticated principal. There is no HTTP writer in this version, so the caller is in-process code. |
| `created_at` | When the row was inserted. |

Scope is the pair `allowed_desks` plus `allowed_uses`, with training excluded. A use token of `training`, `train`, `export`, `training_export`, `model_training`, `fine_tune`, `finetune`, `dataset`, or `dataset_export` is refused. Wildcards are refused on the subject, the role, the modality, the consent-text version, every desk, every use, and the jurisdiction hint. The wildcard set is the existing `_CONSENT_WILDCARDS`: `anyone`, `anybody`, `everyone`, `everybody`, `anything`, `any`, `all`, `*`, `whatever`.

A changed consent text, a new use, a new desk, or a new modality does not update the old row. The same evidence digest with different fields is a conflict. Fresh consent is a new digest. For the same subject and the same modality, that new row sets `supersedes_id` to the current signature, and the earlier row stops matching. A new modality is an additional row. It does not replace a row of a different type: a voice row does not cover likeness, and a likeness row does not retire the voice row.

`training_use` and `export_authorized` are part of the record so a reader can see the exclusion. They are constants. They are not switches.

## Evidence

E-sign evidence is an opaque reference plus a sha256 digest. The recorder does not store the PDF, the image, the audio, or the signature blob, and it does not call an e-sign API. It checks that the digest is 64 hex characters. It cannot prove the digest matches a document it does not have. A future provider integration would check that. This version does not.

Client attestation uses the same two fields. `method` is `client_attestation`. The reference is still opaque. The recorder does not choose an e-sign provider and does not call one. Any signer the operator uses stays outside this process; only the opaque reference and the digest come in.

LAWYER QUESTION: `client_attestation` may not satisfy BIPA 740 ILCS 14/15(b)(3), a release signed by the subject or the subject's legally authorized representative. The method is a stored label. It is not a finding that a release was signed. This stays unresolved until a lawyer says otherwise.

The same evidence digest is one row:

- The same digest and the same normalized fields return the existing row. A second insert does not happen. Revocation is not undone.
- The same digest and different fields are a conflict. The stored row is left as it is, an audit row says `reject`, and the caller gets an error.
- One digest cannot be split into two subjects, two modalities, or two text versions. A packet that covers two subjects, or voice and likeness, is two evidence references.
- A renewal is a new digest. `supersedes_id` links it to the earlier row for the same subject and the same modality. The earlier row's `superseded_at` is set. Replaying the new digest does not clear that, and it does not clear `revoked_at`.

Desk order and duplicate desks are normalized before the comparison, so `["eleven", "otter"]` and `["otter", "eleven", "otter"]` are the same scope.

## Lifecycle

Status is derived. There is no status column that can drift away from the timestamps.

| Status | When |
| --- | --- |
| `active` | `granted_at` is at or before now, `revoked_at` is null, `superseded_at` is null, and `expires_at` is null or after now. Wildcards are never active. A null `expires_at` is a high open risk, not a chosen lifetime. |
| `not_yet_active` | `granted_at` is after now. |
| `expired` | `expires_at` is at or before now. |
| `revoked` | `revoked_at` is set. Revoked wins over expiry and over supersession. |
| `superseded` | A later signature set `superseded_at`. The row stays in the table and is not active. |

`record` validates, refuses training, export, documents, and wildcards, then inserts or returns the existing row.

`verify` answers one gate question: this subject, this modality, this desk, this use, this consent-text version, at this time. It returns the active row or nothing. It does not return a document. It writes an audit row for the match or the hold reason.

`revoke` sets `revoked_at`. Calling it again returns the same timestamp and does not write a second revocation. It does not delete the row.

`expire` records that `expires_at` has passed. It does not delete the row and it does not change `expires_at`. Calling it before `expires_at`, or on a row with no `expires_at`, is refused. Calling `expire` again does not add a second expire audit. `verify` treats a due `expires_at` as expired even if `expire` was never called. A null `expires_at` is not expired by the clock. That gap is a high open risk, not a decision that the grant lasts forever.

## How the gate consults a record

`perform_clearance` is the gate. The graph passes a recorder only when the caller supplies one. The default is no recorder.

1. Gates run only when the transport sets `transport_executes`. Otherwise the run is `not_executed` and consent is not consulted.
2. A desk outside `CONSENT_DESKS` does not need consent. The consent desks are still spend, so a match still opens the approval queue. Consent does not approve spend, deploy, post, or publish.
3. The step declares `subject` or `subjects`, one `scope` (the use), the modality set (`modality` and `modalities` together), and `consent_text_version`. A missing subject or scope fails the run. A wildcard subject, scope, modality, or text version fails the run. The request body cannot carry consent records, and `consent_mode` on the request is ignored.
4. A configured store recorder is asked through `verify_for_step` (the same check as `verify`). The older test double has no `verify_for_step`. It still matches agent, step-handoff digest, subject, and scope exactly, and a blank or wildcard never matches. New records do not use the handoff digest as their evidence digest. Those are different hashes.
5. Every declared subject must have an active row for every required modality, whose `allowed_desks` contain the desk, whose `allowed_uses` contain the scope, and whose `consent_text_version` equals the step's version. One miss holds the step. A voice row does not satisfy a step that also requires likeness.
6. Each modality is `face`, `voice`, `recording`, or `likeness`. A missing set, a name outside those four, a missing text version, or a version that does not equal the row holds the step when a store recorder is configured. The test double does not learn modality or text version; an invalid modality still does not pass the gate.
7. A hold skips that step and every step after it. No approval is opened for a held step.
8. No recorder, a store error, an expired row, a revoked row, a row that is not yet granted, a wildcard, the wrong desk, the wrong use, or a missing subject among several all stay held in `block`. The recorder's exception does not let the step through.
9. `CLEARANCE_CONSENT_MODE=warn` is allowed only when `MIDPLANE_ENV=test`. Outside test, startup raises and a read of the setting logs an error and acts as `block`. `warn` does not run in a shared environment. A missing recorder still holds the step even in test `warn` when the mode is `block` because no recorder is configured: the hold for "no recorder" happens before the warn branch. With a recorder configured, test `warn`, and no matching row, the step is not held. That remains a test-only path.
10. The clearance output always sets `consent_authorizes_training` and `consent_authorizes_export` to false. Those keys are literals. They are not copied from the task.

The clearance output and the step trace store the handoff digest and the step outcome. They do not copy the subject handle or the evidence document. The run's inputs remain the task the caller sent, which can include the subject the step declared.

## Fail closed

- No recorder configured: hold.
- Recorder lookup or verify raises: hold, and log the failure. Do not run the step.
- Wildcard subject, scope, modality, desk, or use: do not store it. A declaration of one fails the run. A row that already contains one is never active.
- `training_use`, export authorization, or a training use token: refuse the write. The database check rejects `training_use` or `export_authorized` other than 0 even if a writer bypasses the method.
- A document, sample, embedding, or template field: refuse the write.
- Digest already bound to different fields: keep the old row.
- Re-recording after revoke: return the revoked row. Do not clear `revoked_at`.
- `granted_at` in the future, `expires_at` in the past, or `revoked_at` set: not active.
- Any one of several subjects missing: hold. The others being on record does not cover the missing person.
- Desk not in `allowed_desks`, any required modality missing or not equal, use not in `allowed_uses`, or `consent_text_version` not equal: hold.
- A superseded row is not active. The replacement is the new digest, not a rewrite of the old one.
- Same subject and modality already has an active row: the new signature must set `supersedes_id` to that row. A different modality does not.
- Jurisdiction hint does not unlock a step and does not block a step. Unknown hints are still stored when the token shape is valid. The gate does not branch on California, Illinois, other US states, or the EU.
- `subject_role` is stored and is not interpreted. A guardian slug does not by itself satisfy a subject's consent.

## Audit

`consent_audit` is append-only. A row has an id, the consent id when one exists, `action` (`record`, `verify`, `revoke`, `expire`, `reject`), `actor_role`, `at`, `outcome`, `reason`, `evidence_sha256`, and a small JSON detail. The detail repeats the desk, subject handle, modality, and use. It does not contain a document or a biometric sample.

| Action | Outcome | When |
| --- | --- | --- |
| `record` | `stored` | First insert. |
| `record` | `idempotent` | Same digest, same fields. |
| `reject` | `conflict` | Same digest, different fields. |
| `verify` | `matched` | Active row covers the subject, modality, desk, use, and consent-text version. |
| `verify` | `held` | `missing`, `missing_modality`, `wrong_modality`, `missing_text_version`, `wrong_text_version`, `expired`, `revoked`, `superseded`, `not_yet_active`, `wrong_desk`, `wrong_use`, or `wildcard`. |
| `revoke` | `revoked` | First revocation. |
| `expire` | `expired` | First observation that `expires_at` has passed. |

`verify` from the gate uses actor role `gate`. `expire` uses `system` unless the caller passes another role slug.

## Withdrawal and expiry are undecided

Withdrawal and the expiry model are not decided. They wait on William and a lawyer. This version still stores `revoked_at` and `expires_at`, and `verify` treats a set `revoked_at` or a due `expires_at` as not active. That is a placeholder so a known fact can be recorded. It is not the policy for how a person withdraws, how long a grant lasts, or what a null `expires_at` means.

`expires_at` stays nullable.

**High open risk:** a null `expires_at` leaves the grant open until some other fact deactivates the row. This spec does not treat that as a safe default and does not invent a maximum lifetime. Do not rely on a null expiry. BIPA's retention schedule and any other limit are still open.

`revoke` does not delete the row and a renewal does not clear `revoked_at`. Whether withdrawal is a revocation, a superseding signature, an erasure, or something else is the open question.

## Retention and deletion

This version does not delete `consent_records` or `consent_audit`. `expire` and `revoke` leave the row in place so a later step can be shown why it was held. There is no erasure API.

LAWYER QUESTION: What retention schedule does BIPA require for Illinois biometric consent, and is a null `expires_at` lawful? This spec does not invent a maximum lifetime.

LAWYER QUESTION: How does a GDPR erasure request apply to `consent_records` and `consent_audit`? The evidence digest may need to remain as proof that a step was gated. Whether the audit row is a legal record that is exempt from erasure is not decided here. Do not delete rows until counsel answers this.

LAWYER QUESTION: Is client attestation enough in California, other US states, and the EU, or is a qualified electronic signature required? For Illinois, client attestation may not satisfy BIPA 740 ILCS 14/15(b)(3), a release signed by the subject or the subject's legally authorized representative. v0 accepts `esign` and `client_attestation` as labels and does not branch on `jurisdiction_hint`. No e-sign provider is selected. The recorder stays provider-agnostic.

LAWYER QUESTION: Does `recorded_by_role` need to be a specific person, a licensed counsel, or an authenticated owner before a record is valid? v0 stores a role slug and does not authenticate the writer. There is no public write route.

LAWYER QUESTION: Which `subject_role` values may consent for another person, and for which ages? v0 does not treat `guardian` as consent by the subject.

LAWYER QUESTION: Client authorization only (Option A) is the direction for training use. What document must a qualified lawyer sign before any training export is enabled? A consent row in this table is not that document. Do not enable `midplane.export` from this recorder.

## What this version does not do

- No e-sign provider, and no DocuSign, Adobe Sign, or other vendor API. Evidence stays an opaque reference plus a digest whoever the signer is.
- No gateway route that writes or reads consent. A later route, if one is added, has to sit behind the existing owner verifier and stay off unless a flag that defaults off is set. This pull request does not add that route.
- The graph does not construct a recorder. Callers pass `consent_recorder` into the run. Unset means held.
- No change to trading controls, paper-mode trading, or the approval queue's refusal of brokerage and live-money payloads.
- No training export is turned on. `training_use` and `export_authorized` cannot be stored as true.

## Contract and tables

The JSON Schema is `consent_record_schema` in `midplane/contracts/schemas.py`, snapshotted at `contracts/snapshots/consent-record-v0.schema.json`. It is an internal contract. `training_use` and `export_authorized` are `const: false`. Drift against that snapshot is covered by the contract checker and by the consent tests.

Postgres DDL is `migrations/006_consent_records.sql` plus `migrations/007_consent_text_version.sql`. The store's own statements already include `consent_text_version`, `supersedes_id`, `superseded_at`, and `superseded_by_id`. Tests and the default store use those statements on SQLite. The store creates the tables when it opens, the same way the approval queue does.
