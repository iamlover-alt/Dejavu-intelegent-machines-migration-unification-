-- Consent records for Clearance desks that touch a face, voice, recording, or likeness.
-- A row does not authorize training or export. training_use and export_authorized stay 0.
-- Evidence is an opaque reference and a sha256 digest. The document is not stored.
-- RECONCILE retention and erasure with counsel before deleting rows (BIPA, GDPR).
-- LAWYER QUESTION: BIPA retention schedule and GDPR erasure. This migration does not delete.

create table if not exists consent_records (
  id text primary key,
  subject_id text not null,
  subject_role text not null,
  modality text not null check (modality in ('face', 'voice', 'recording', 'likeness')),
  allowed_desks_json text not null,
  allowed_uses_json text not null,
  training_use integer not null check (training_use = 0),
  export_authorized integer not null check (export_authorized = 0),
  method text not null check (method in ('esign', 'client_attestation')),
  evidence_ref text not null,
  evidence_sha256 text not null unique,
  jurisdiction_hint text not null,
  granted_at text not null,
  expires_at text,
  revoked_at text,
  recorded_by_role text not null,
  created_at text not null
);

create index if not exists consent_records_subject_modality_idx
  on consent_records (subject_id, modality);

create table if not exists consent_audit (
  id text primary key,
  consent_id text,
  action text not null check (action in ('record', 'verify', 'revoke', 'expire', 'reject')),
  actor_role text not null,
  at text not null,
  outcome text not null,
  reason text,
  evidence_sha256 text not null,
  detail_json text not null
);

create index if not exists consent_audit_evidence_idx
  on consent_audit (evidence_sha256, at);
