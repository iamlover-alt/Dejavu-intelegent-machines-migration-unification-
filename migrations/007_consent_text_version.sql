-- Upgrade consent rows created by 006.
-- consent_text_version names the text the subject signed. A later text, desk,
-- use, or modality is a new signature with a new digest, not an edit.
-- supersedes_id links that new signature to the earlier row. The earlier row
-- gets superseded_at and superseded_by_id and stops being active.
-- expires_at stays nullable. A null expiry is a high open risk, not a decision.
-- LAWYER QUESTION: withdrawal, expiry, and BIPA 15(b)(3). This migration does not delete.

alter table consent_records add column consent_text_version text not null default '';

alter table consent_records alter column consent_text_version drop default;

alter table consent_records add column supersedes_id text;

alter table consent_records add column superseded_at text;

alter table consent_records add column superseded_by_id text;
