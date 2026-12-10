"""Store-backed consent records for Clearance desks.

A row is a subject handle, a modality, and a scope (desks and uses). It stores
an opaque evidence reference and a sha256 digest, never the document. It does
not authorize training or export. The spec is docs/architecture/consent-recorder.md.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Mapping

from midplane.ids import new_ulid
from midplane.integrations.clearance import (
    CONSENT_DESKS,
    CONSENT_METHODS,
    CONSENT_MODALITIES,
    consent_wildcard,
)
from midplane.store import episode_timestamp

_SUBJECT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_ROLE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_HINT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_DOCUMENT_KEYS = frozenset(
    {
        "document",
        "document_body",
        "document_bytes",
        "document_b64",
        "pdf",
        "image",
        "audio",
        "video",
        "biometric",
        "biometric_data",
        "biometric_template",
        "template",
        "face_embedding",
        "voiceprint",
        "voice_print",
        "raw_biometric",
        "sample",
        "file",
        "content",
        "payload_b64",
    }
)
_TRAINING_USES = frozenset(
    {
        "training",
        "train",
        "export",
        "training_export",
        "model_training",
        "fine_tune",
        "finetune",
        "dataset",
        "dataset_export",
    }
)
_FORBIDDEN_TRUE_KEYS = frozenset(
    {
        "training_authorized",
        "training_export",
        "export_enabled",
        "authorize_training",
        "authorize_export",
    }
)

SQLITE_DDL = """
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
  consent_text_version text not null,
  granted_at text not null,
  expires_at text,
  revoked_at text,
  supersedes_id text,
  superseded_at text,
  superseded_by_id text,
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
"""

POSTGRES_DDL = SQLITE_DDL


class ConsentRefused(ValueError):
    """The write was refused. The step must not treat this as consent."""


class ConsentConflict(ConsentRefused):
    """This evidence digest is already bound to a different record."""


class ConsentNotFound(ConsentRefused):
    """No row has this evidence digest."""


@dataclass(frozen=True)
class StoredConsent:
    """One stored consent row. Training and export stay false."""

    id: str
    subject_id: str
    subject_role: str
    modality: str
    allowed_desks: tuple[str, ...]
    allowed_uses: tuple[str, ...]
    method: str
    evidence_ref: str
    evidence_sha256: str
    jurisdiction_hint: str
    consent_text_version: str
    granted_at: str
    expires_at: str | None
    revoked_at: str | None
    supersedes_id: str | None
    superseded_at: str | None
    superseded_by_id: str | None
    recorded_by_role: str
    created_at: str

    @property
    def training_use(self) -> bool:
        return False

    @property
    def export_authorized(self) -> bool:
        return False

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "subject_id": self.subject_id,
            "subject_role": self.subject_role,
            "modality": self.modality,
            "allowed_desks": list(self.allowed_desks),
            "allowed_uses": list(self.allowed_uses),
            "training_use": False,
            "export_authorized": False,
            "method": self.method,
            "evidence_ref": self.evidence_ref,
            "evidence_sha256": self.evidence_sha256,
            "jurisdiction_hint": self.jurisdiction_hint,
            "consent_text_version": self.consent_text_version,
            "granted_at": self.granted_at,
            "expires_at": self.expires_at,
            "revoked_at": self.revoked_at,
            "supersedes_id": self.supersedes_id,
            "superseded_at": self.superseded_at,
            "superseded_by_id": self.superseded_by_id,
            "recorded_by_role": self.recorded_by_role,
            "created_at": self.created_at,
        }

    def status_at(self, moment: str) -> str:
        if consent_wildcard(self.subject_id):
            return "wildcard"
        if any(consent_wildcard(item) for item in self.allowed_desks + self.allowed_uses):
            return "wildcard"
        if consent_wildcard(self.consent_text_version):
            return "wildcard"
        if self.revoked_at:
            return "revoked"
        if self.superseded_at:
            return "superseded"
        if self.granted_at > moment:
            return "not_yet_active"
        if self.expires_at is not None and self.expires_at <= moment:
            return "expired"
        return "active"


def _normalize_time(value: object, *, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ConsentRefused(f"{label} is required")
    try:
        if text.endswith(("Z", "z")):
            parsed = datetime.fromisoformat(text[:-1] + "+00:00")
        else:
            parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ConsentRefused(f"{label} is not a timestamp") from exc
    if parsed.tzinfo is None:
        raise ConsentRefused(f"{label} must be timezone-aware")
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _optional_time(value: object, *, label: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return _normalize_time(value, label=label)


def _role(value: object, *, label: str) -> str:
    text = str(value or "").strip().lower()
    if consent_wildcard(text) or not _ROLE.fullmatch(text):
        raise ConsentRefused(f"{label} must be a role slug")
    return text


def _token_list(value: object, *, label: str, allowed: frozenset[str] | None) -> tuple[str, ...]:
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise ConsentRefused(f"{label} must be a list")
    if not items:
        raise ConsentRefused(f"{label} must name at least one value")
    normalized: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if not text or consent_wildcard(text) or len(text) > 128:
            raise ConsentRefused(f"{label} cannot be a wildcard")
        if label == "allowed_uses" and text.casefold() in _TRAINING_USES:
            raise ConsentRefused("a consent record cannot authorize training or export")
        if allowed is not None and text not in allowed:
            raise ConsentRefused(f"{label} contains an unknown value: {text}")
        if text not in normalized:
            normalized.append(text)
    normalized.sort()
    return tuple(normalized)


def _parse_record(fields: Mapping) -> dict:
    if not isinstance(fields, Mapping):
        raise ConsentRefused("consent record must be an object")
    present = {str(key) for key in fields}
    if present & _DOCUMENT_KEYS:
        raise ConsentRefused("consent evidence is an opaque reference; the document is not stored")
    for key in _FORBIDDEN_TRUE_KEYS:
        if key in fields:
            raise ConsentRefused("a consent record cannot authorize training or export")
    if "training_use" in fields and fields.get("training_use") is not False:
        raise ConsentRefused("a consent record cannot authorize training")
    if "export_authorized" in fields and fields.get("export_authorized") is not False:
        raise ConsentRefused("a consent record cannot authorize export")
    subject_id = str(fields.get("subject_id") or fields.get("subject") or "").strip()
    if consent_wildcard(subject_id) or not _SUBJECT_ID.fullmatch(subject_id):
        raise ConsentRefused("subject_id must be a handle, not a wildcard or a biometric")
    modality = str(fields.get("modality") or "").strip().lower()
    if consent_wildcard(modality) or modality not in CONSENT_MODALITIES:
        raise ConsentRefused("modality must be face, voice, recording, or likeness")
    method = str(fields.get("method") or "").strip().lower()
    if method not in CONSENT_METHODS:
        raise ConsentRefused("method must be esign or client_attestation")
    evidence_ref = str(fields.get("evidence_ref") or "").strip()
    if not evidence_ref or len(evidence_ref) > 256 or any(ch in evidence_ref for ch in "\n\r\x00"):
        raise ConsentRefused("evidence_ref must be an opaque id or hash")
    if evidence_ref.lower().startswith("data:"):
        raise ConsentRefused("consent evidence is an opaque reference; the document is not stored")
    digest = str(fields.get("evidence_sha256") or "").strip().lower()
    if not _DIGEST.fullmatch(digest):
        raise ConsentRefused("evidence_sha256 must be a sha256 hex digest")
    text_version = str(fields.get("consent_text_version") or "").strip()
    if consent_wildcard(text_version) or not _SUBJECT_ID.fullmatch(text_version):
        raise ConsentRefused("consent_text_version must be a version id")
    raw_prior = fields.get("supersedes_id")
    if raw_prior is None or not str(raw_prior).strip():
        supersedes_id = None
    else:
        supersedes_id = str(raw_prior).strip()
        if consent_wildcard(supersedes_id) or not _SUBJECT_ID.fullmatch(supersedes_id):
            raise ConsentRefused("supersedes_id must name a consent row")
    hint = str(fields.get("jurisdiction_hint") or "").strip()
    if consent_wildcard(hint) or not _HINT.fullmatch(hint):
        raise ConsentRefused("jurisdiction_hint must be a short token")
    granted_at = _normalize_time(fields.get("granted_at"), label="granted_at")
    expires_at = _optional_time(fields.get("expires_at"), label="expires_at")
    if expires_at is not None and expires_at < granted_at:
        raise ConsentRefused("expires_at cannot be before granted_at")
    return {
        "subject_id": subject_id,
        "subject_role": _role(fields.get("subject_role"), label="subject_role"),
        "modality": modality,
        "allowed_desks": _token_list(fields.get("allowed_desks"), label="allowed_desks", allowed=CONSENT_DESKS),
        "allowed_uses": _token_list(fields.get("allowed_uses"), label="allowed_uses", allowed=None),
        "method": method,
        "evidence_ref": evidence_ref,
        "evidence_sha256": digest,
        "jurisdiction_hint": hint,
        "consent_text_version": text_version,
        "supersedes_id": supersedes_id,
        "granted_at": granted_at,
        "expires_at": expires_at,
        "recorded_by_role": _role(fields.get("recorded_by_role"), label="recorded_by_role"),
    }


def _same_record(stored: StoredConsent, parsed: Mapping) -> bool:
    return (
        stored.subject_id == parsed["subject_id"]
        and stored.subject_role == parsed["subject_role"]
        and stored.modality == parsed["modality"]
        and stored.allowed_desks == parsed["allowed_desks"]
        and stored.allowed_uses == parsed["allowed_uses"]
        and stored.method == parsed["method"]
        and stored.evidence_ref == parsed["evidence_ref"]
        and stored.evidence_sha256 == parsed["evidence_sha256"]
        and stored.jurisdiction_hint == parsed["jurisdiction_hint"]
        and stored.consent_text_version == parsed["consent_text_version"]
        and stored.supersedes_id == parsed["supersedes_id"]
        and stored.granted_at == parsed["granted_at"]
        and stored.expires_at == parsed["expires_at"]
        and stored.recorded_by_role == parsed["recorded_by_role"]
    )


def _dumps(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class StoreConsentRecorder:
    """SQLite or Postgres consent store. Opens its own tables. Does not serve HTTP."""

    def __init__(self, url: str, *, now: Callable[[], str] | None = None) -> None:
        self.url = url
        self._now = now or episode_timestamp
        self._lock = threading.RLock()
        self._conn, self.dialect = _connect(url)
        ddl = SQLITE_DDL if self.dialect == "sqlite" else POSTGRES_DDL
        if self.dialect == "sqlite":
            self._conn.executescript(ddl)
        else:
            for statement in ddl.split(";"):
                sql = statement.strip()
                if sql:
                    self._conn.execute(sql)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def _execute(self, sql: str, params: tuple = ()):
        statement = sql if self.dialect == "sqlite" else sql.replace("?", "%s")
        return self._conn.execute(statement, params)

    def _moment(self, at: str | None) -> str:
        if at is None:
            return _normalize_time(self._now(), label="now")
        return _normalize_time(at, label="at")

    def record(self, fields: Mapping) -> StoredConsent:
        """Insert a consent row, or return the row this evidence digest already names."""

        parsed = _parse_record(fields)
        with self._lock:
            existing = self._by_digest(parsed["evidence_sha256"])
            if existing is not None:
                if _same_record(existing, parsed):
                    self._audit(
                        consent_id=existing.id,
                        action="record",
                        actor_role=parsed["recorded_by_role"],
                        outcome="idempotent",
                        reason=None,
                        evidence_sha256=parsed["evidence_sha256"],
                        detail={"subject_id": parsed["subject_id"], "modality": parsed["modality"]},
                    )
                    self._conn.commit()
                    return existing
                self._audit(
                    consent_id=existing.id,
                    action="reject",
                    actor_role=parsed["recorded_by_role"],
                    outcome="conflict",
                    reason="evidence digest is already bound",
                    evidence_sha256=parsed["evidence_sha256"],
                    detail={"subject_id": parsed["subject_id"], "modality": parsed["modality"]},
                )
                self._conn.commit()
                raise ConsentConflict("evidence digest is already bound to a different consent record")
            created_at = self._moment(None)
            prior = self._prior_signature(parsed, created_at)
            row_id = new_ulid()
            self._execute(
                """
                insert into consent_records (
                  id, subject_id, subject_role, modality, allowed_desks_json, allowed_uses_json,
                  training_use, export_authorized, method, evidence_ref, evidence_sha256,
                  jurisdiction_hint, consent_text_version, granted_at, expires_at, revoked_at,
                  supersedes_id, superseded_at, superseded_by_id, recorded_by_role, created_at
                ) values (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?, ?, ?, null, ?, null, null, ?, ?)
                """,
                (
                    row_id,
                    parsed["subject_id"],
                    parsed["subject_role"],
                    parsed["modality"],
                    _dumps(list(parsed["allowed_desks"])),
                    _dumps(list(parsed["allowed_uses"])),
                    parsed["method"],
                    parsed["evidence_ref"],
                    parsed["evidence_sha256"],
                    parsed["jurisdiction_hint"],
                    parsed["consent_text_version"],
                    parsed["granted_at"],
                    parsed["expires_at"],
                    parsed["supersedes_id"],
                    parsed["recorded_by_role"],
                    created_at,
                ),
            )
            if prior is not None:
                replaced = self._execute(
                    """
                    update consent_records
                    set superseded_at = ?, superseded_by_id = ?
                    where id = ? and superseded_at is null
                    """,
                    (created_at, row_id, prior.id),
                )
                if replaced.rowcount != 1:
                    self._conn.rollback()
                    raise ConsentRefused("the earlier signature was already replaced")
            self._audit(
                consent_id=row_id,
                action="record",
                actor_role=parsed["recorded_by_role"],
                outcome="stored",
                reason=None,
                evidence_sha256=parsed["evidence_sha256"],
                detail={"subject_id": parsed["subject_id"], "modality": parsed["modality"]},
            )
            self._conn.commit()
            stored = self._by_digest(parsed["evidence_sha256"])
        if stored is None:
            raise ConsentRefused("consent record was not stored")
        return stored

    def get(self, evidence_sha256: str) -> StoredConsent | None:
        digest = str(evidence_sha256 or "").strip().lower()
        with self._lock:
            return self._by_digest(digest)

    def verify(
        self,
        *,
        agent_id: str,
        subject: str,
        scope: str,
        modality: str | None,
        consent_text_version: str | None = None,
        at: str | None = None,
    ) -> StoredConsent | None:
        """Return the active row for this subject, modality, desk, use, and text version."""

        return self.verify_for_step(
            agent_id=agent_id,
            subject=subject,
            scope=scope,
            modality=modality,
            consent_text_version=consent_text_version,
            at=at,
        )

    def verify_for_step(
        self,
        *,
        agent_id: str,
        subject: str,
        scope: str,
        modality: str | None,
        consent_text_version: str | None = None,
        at: str | None = None,
    ) -> StoredConsent | None:
        moment = self._moment(at)
        subject_text = str(subject or "").strip()
        scope_text = str(scope or "").strip()
        modality_text = str(modality or "").strip().lower()
        version_text = str(consent_text_version or "").strip()
        desk = str(agent_id or "").strip()
        with self._lock:
            found, reason = self._match(
                subject=subject_text,
                scope=scope_text,
                modality=modality_text,
                consent_text_version=version_text,
                desk=desk,
                moment=moment,
            )
            self._audit(
                consent_id=None if found is None else found.id,
                action="verify",
                actor_role="gate",
                outcome="matched" if found is not None else "held",
                reason=None if found is not None else reason,
                evidence_sha256="" if found is None else found.evidence_sha256,
                detail={
                    "subject_id": subject_text,
                    "modality": modality_text,
                    "desk": desk,
                    "use": scope_text,
                    "consent_text_version": version_text,
                },
            )
            self._conn.commit()
            return found

    def revoke(self, *, evidence_sha256: str, actor_role: str, reason: str | None = None, at: str | None = None) -> StoredConsent:
        digest = str(evidence_sha256 or "").strip().lower()
        role = _role(actor_role, label="actor_role")
        moment = self._moment(at)
        with self._lock:
            existing = self._by_digest(digest)
            if existing is None:
                raise ConsentNotFound("no consent record has this evidence digest")
            if existing.revoked_at:
                return existing
            self._execute(
                "update consent_records set revoked_at = ? where id = ? and revoked_at is null",
                (moment, existing.id),
            )
            self._audit(
                consent_id=existing.id,
                action="revoke",
                actor_role=role,
                outcome="revoked",
                reason=(str(reason).strip() if reason else None),
                evidence_sha256=digest,
                detail={"subject_id": existing.subject_id, "modality": existing.modality},
            )
            self._conn.commit()
            updated = self._by_digest(digest)
        if updated is None:
            raise ConsentRefused("consent record was not revoked")
        return updated

    def expire(self, *, evidence_sha256: str, at: str | None = None, actor_role: str = "system") -> StoredConsent:
        """Record that expires_at has passed. The row stays."""

        digest = str(evidence_sha256 or "").strip().lower()
        role = _role(actor_role, label="actor_role")
        moment = self._moment(at)
        with self._lock:
            existing = self._by_digest(digest)
            if existing is None:
                raise ConsentNotFound("no consent record has this evidence digest")
            if existing.expires_at is None:
                raise ConsentRefused("a record with no expires_at cannot be expired")
            if existing.expires_at > moment:
                raise ConsentRefused("the record is not yet due to expire")
            if not self._has_audit(existing.id, "expire"):
                self._audit(
                    consent_id=existing.id,
                    action="expire",
                    actor_role=role,
                    outcome="expired",
                    reason=None,
                    evidence_sha256=digest,
                    detail={"subject_id": existing.subject_id, "expires_at": existing.expires_at},
                )
                self._conn.commit()
            return existing

    def audit_rows(self, evidence_sha256: str | None = None) -> list[dict]:
        with self._lock:
            if evidence_sha256 is None:
                cursor = self._execute(
                    "select id, consent_id, action, actor_role, at, outcome, reason, evidence_sha256, detail_json "
                    "from consent_audit order by at, id"
                )
            else:
                cursor = self._execute(
                    "select id, consent_id, action, actor_role, at, outcome, reason, evidence_sha256, detail_json "
                    "from consent_audit where evidence_sha256 = ? order by at, id",
                    (str(evidence_sha256).strip().lower(),),
                )
            return [_audit_dict(row) for row in cursor.fetchall()]

    def lookup(self, *, agent_id: str, digest: str, subject: str, scope: str, modality: str | None = None):
        """Protocol shape. ``digest`` is the step handoff and is not the evidence digest.

        The gate uses ``verify_for_step`` for this store. This method does not
        treat the handoff digest as consent.
        """

        del digest
        return self.verify_for_step(agent_id=agent_id, subject=subject, scope=scope, modality=modality)

    def _prior_signature(self, parsed: Mapping, moment: str) -> StoredConsent | None:
        """A new signature for the same subject and modality replaces the current one.

        A different modality is its own row. It does not replace the other type.
        """

        rows = [
            self._from_row(row)
            for row in self._execute(
                "select * from consent_records where subject_id = ? and modality = ?",
                (parsed["subject_id"], parsed["modality"]),
            ).fetchall()
        ]
        current = [row for row in rows if row.status_at(moment) == "active"]
        prior_id = parsed["supersedes_id"]
        if prior_id is None:
            if current:
                raise ConsentRefused(
                    "fresh consent must supersede the current signature for this subject and modality"
                )
            return None
        prior = next((row for row in rows if row.id == prior_id), None)
        if prior is None:
            other = self._execute("select * from consent_records where id = ?", (prior_id,)).fetchone()
            if other is None:
                raise ConsentRefused("supersedes_id does not name a consent row")
            prior = self._from_row(other)
        if prior.subject_id != parsed["subject_id"] or prior.modality != parsed["modality"]:
            raise ConsentRefused("a renewal must name the same subject and modality")
        if prior.evidence_sha256 == parsed["evidence_sha256"]:
            raise ConsentRefused("a renewal needs a new evidence digest")
        if prior.superseded_at:
            raise ConsentRefused("renew the current signature, not one that was already replaced")
        if current and (len(current) != 1 or current[0].id != prior.id):
            raise ConsentRefused(
                "fresh consent must supersede the current signature for this subject and modality"
            )
        return prior

    def _match(
        self,
        *,
        subject: str,
        scope: str,
        modality: str,
        consent_text_version: str,
        desk: str,
        moment: str,
    ) -> tuple[StoredConsent | None, str]:
        if (
            not subject
            or not scope
            or consent_wildcard(subject)
            or consent_wildcard(scope)
            or consent_wildcard(modality)
            or consent_wildcard(desk)
            or consent_wildcard(consent_text_version)
        ):
            return None, "wildcard"
        if not consent_text_version:
            return None, "missing_text_version"
        if modality not in CONSENT_MODALITIES:
            return None, "missing_modality" if not modality else "wrong_modality"
        if scope.casefold() in _TRAINING_USES:
            return None, "wrong_use"
        rows = [
            self._from_row(row)
            for row in self._execute(
                "select * from consent_records where subject_id = ?",
                (subject,),
            ).fetchall()
        ]
        if not rows:
            return None, "missing"
        same_modality = [row for row in rows if row.modality == modality and row.status_at(moment) != "wildcard"]
        if not same_modality:
            if any(row.status_at(moment) == "wildcard" for row in rows):
                return None, "wildcard"
            return None, "wrong_modality"
        same_version = [row for row in same_modality if row.consent_text_version == consent_text_version]
        if not same_version:
            return None, "wrong_text_version"
        active = [row for row in same_version if row.status_at(moment) == "active"]
        if not active:
            statuses = {row.status_at(moment) for row in same_version}
            inactive = {"revoked", "superseded", "expired", "not_yet_active"}
            for name in ("revoked", "superseded", "expired", "not_yet_active"):
                if statuses == {name}:
                    return None, name
            for name in ("revoked", "superseded", "expired", "not_yet_active"):
                if name in statuses and statuses <= inactive:
                    return None, name
            return None, "missing"
        on_desk = [row for row in active if desk in row.allowed_desks]
        if not on_desk:
            return None, "wrong_desk"
        on_use = [row for row in on_desk if scope in row.allowed_uses]
        if not on_use:
            return None, "wrong_use"
        on_use.sort(key=lambda row: (row.granted_at, row.id), reverse=True)
        return on_use[0], "matched"

    def _by_digest(self, digest: str) -> StoredConsent | None:
        row = self._execute("select * from consent_records where evidence_sha256 = ?", (digest,)).fetchone()
        if row is None:
            return None
        return self._from_row(row)

    def _has_audit(self, consent_id: str, action: str) -> bool:
        row = self._execute(
            "select id from consent_audit where consent_id = ? and action = ? limit 1",
            (consent_id, action),
        ).fetchone()
        return row is not None

    def _from_row(self, row) -> StoredConsent:
        data = _row_dict(row)
        training = data.get("training_use")
        export_flag = data.get("export_authorized")
        if training not in {0, False} or export_flag not in {0, False}:
            raise ConsentRefused("a consent record cannot authorize training or export")
        desks = json.loads(data["allowed_desks_json"])
        uses = json.loads(data["allowed_uses_json"])
        return StoredConsent(
            id=data["id"],
            subject_id=data["subject_id"],
            subject_role=data["subject_role"],
            modality=data["modality"],
            allowed_desks=tuple(desks),
            allowed_uses=tuple(uses),
            method=data["method"],
            evidence_ref=data["evidence_ref"],
            evidence_sha256=data["evidence_sha256"],
            jurisdiction_hint=data["jurisdiction_hint"],
            consent_text_version=str(data.get("consent_text_version") or ""),
            granted_at=data["granted_at"],
            expires_at=data["expires_at"],
            revoked_at=data["revoked_at"],
            supersedes_id=data.get("supersedes_id"),
            superseded_at=data.get("superseded_at"),
            superseded_by_id=data.get("superseded_by_id"),
            recorded_by_role=data["recorded_by_role"],
            created_at=data["created_at"],
        )

    def _audit(
        self,
        *,
        consent_id: str | None,
        action: str,
        actor_role: str,
        outcome: str,
        reason: str | None,
        evidence_sha256: str,
        detail: Mapping,
    ) -> None:
        self._execute(
            """
            insert into consent_audit (
              id, consent_id, action, actor_role, at, outcome, reason, evidence_sha256, detail_json
            ) values (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_ulid(),
                consent_id,
                action,
                actor_role,
                self._moment(None),
                outcome,
                reason,
                evidence_sha256,
                _dumps(dict(detail)),
            ),
        )


def _connect(url: str):
    from midplane.ops.outbox import _connect as connect

    return connect(url)


def _row_dict(row) -> dict:
    if isinstance(row, sqlite3.Row):
        return {key: row[key] for key in row.keys()}
    return dict(row)


def _audit_dict(row) -> dict:
    data = _row_dict(row)
    detail = data.get("detail_json")
    if isinstance(detail, str):
        detail = json.loads(detail)
    return {
        "id": data["id"],
        "consent_id": data["consent_id"],
        "action": data["action"],
        "actor_role": data["actor_role"],
        "at": data["at"],
        "outcome": data["outcome"],
        "reason": data["reason"],
        "evidence_sha256": data["evidence_sha256"],
        "detail": detail,
    }
