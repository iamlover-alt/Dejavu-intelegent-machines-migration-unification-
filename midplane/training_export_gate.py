"""Training-export legal sign-off gate.

Deny unless one active qualified-lawyer sign-off covers the request.
Face, voice, recording, and likeness also need the consent hook to say yes.
The default hook says no. Nothing in the environment can open this gate.

This module does not store a sign-off, does not read a document, and does not
write an export. `recorded_sign_offs` is empty on purpose.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol, Sequence

from midplane.ids import new_ulid

SIGNER_ROLE = "qualified_lawyer"

DATA_INTERACTION = "interaction"
DATA_CLEARANCE_RUN = "clearance_run"
DATA_STRIPPED_CLEARANCE = "stripped_clearance"
DATA_FACE_VOICE_RECORDING_LIKENESS = "face_voice_recording_likeness"
DATA_EVAL_RESULTS_PUBLICATION = "eval_results_publication"

DATA_CLASSES = (
    DATA_INTERACTION,
    DATA_CLEARANCE_RUN,
    DATA_STRIPPED_CLEARANCE,
    DATA_FACE_VOICE_RECORDING_LIKENESS,
    DATA_EVAL_RESULTS_PUBLICATION,
)

PURPOSE_TRAINING = "training"
PURPOSE_FINE_TUNING = "fine_tuning"
PURPOSE_EVAL_SET = "eval_set_export"
PURPOSE_ROUTER_EVAL = "router_eval_training"
PURPOSE_PUBLISH_EVAL = "eval_results_publication"

PURPOSES = (
    PURPOSE_TRAINING,
    PURPOSE_FINE_TUNING,
    PURPOSE_EVAL_SET,
    PURPOSE_ROUTER_EVAL,
    PURPOSE_PUBLISH_EVAL,
)

# Classes a purpose may name, besides the biometric class the gate adds itself.
_PURPOSE_CLASSES = {
    PURPOSE_TRAINING: frozenset({DATA_INTERACTION, DATA_CLEARANCE_RUN}),
    PURPOSE_FINE_TUNING: frozenset({DATA_INTERACTION, DATA_CLEARANCE_RUN}),
    PURPOSE_EVAL_SET: frozenset({DATA_INTERACTION, DATA_CLEARANCE_RUN}),
    PURPOSE_ROUTER_EVAL: frozenset({DATA_STRIPPED_CLEARANCE}),
    PURPOSE_PUBLISH_EVAL: frozenset({DATA_EVAL_RESULTS_PUBLICATION}),
}

MODALITIES = ("face", "voice", "recording", "likeness")
TRAINING_USE_INSTRUMENTS = ("disclaimer", "disclosure", "waiver")
PROJECTION_FULL = "full"
PROJECTION_STRIPPED = "stripped"

# Same wildcard words Clearance refuses for a consent subject. A sign-off or a
# subject with one of these does not identify a jurisdiction or a person.
_WILDCARDS = frozenset(
    {"anyone", "anybody", "everyone", "everybody", "anything", "any", "all", "*", "whatever"}
)

_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_SIGN_OFF_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SUBJECT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")


class TrainingExportConsentHook(Protocol):
    """Whether one subject has recorded consent for training export of one modality.

    Draft PR #20 (not imported) stores training consent and export authorization
    as false. This hook is the question the gate asks. The default answer is no.
    """

    def subject_consents_to_training_export(self, *, subject_id: str, modality: str) -> bool:
        """Return True only for a recorded yes. Any other return, including a raise, denies."""


class NoTrainingExportConsent:
    """Default hook. No recorder is configured, so every subject is denied."""

    def subject_consents_to_training_export(self, *, subject_id: str, modality: str) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class LegalSignOff:
    """One lawyer sign-off. The document body is not a field.

    `signer_role` must be `qualified_lawyer` (the role "qualified lawyer").
    `document_ref` is an opaque reference. `document_sha256` is the digest of
    the document this record covers. `expires_at` and `revoked_at` are null
    when unset. A set `revoked_at` is a revocation.
    """

    sign_off_id: str
    signer_role: str
    jurisdiction_scope: tuple[str, ...]
    data_classes: tuple[str, ...]
    document_ref: str
    document_sha256: str
    signed_at: str
    expires_at: str | None
    revoked_at: str | None = None
    training_use_instruments: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ExportRequest:
    """What a caller wants to let leave. The gate does not receive the rows."""

    purpose: str
    data_classes: tuple[str, ...]
    jurisdictions: tuple[str, ...]
    modalities: tuple[str, ...] = ()
    subject_ids: tuple[str, ...] = ()
    projection: str = PROJECTION_FULL


@dataclass(frozen=True, slots=True)
class AuditEntry:
    """One allow or deny. No document text, subject id, or episode body."""

    audit_id: str
    at: str
    decision: str
    reason_codes: tuple[str, ...]
    purpose: str
    data_classes: tuple[str, ...]
    sign_off_ids: tuple[str, ...]
    document_sha256: tuple[str, ...]
    consent: str


@dataclass(frozen=True, slots=True)
class GateDecision:
    allowed: bool
    reason_codes: tuple[str, ...]
    purpose: str
    data_classes: tuple[str, ...]
    sign_off_id: str | None
    consent: str
    audit_entry: AuditEntry


class TrainingExportDenied(RuntimeError):
    """The gate refused. The message is reason codes only."""

    def __init__(self, decision: GateDecision):
        self.decision = decision
        super().__init__("training export denied: " + ",".join(decision.reason_codes))


class AuditLog:
    """Append-only in-process log. v0 does not write it to disk."""

    def __init__(self) -> None:
        self._entries: list[AuditEntry] = []

    def append(self, entry: AuditEntry) -> None:
        self._entries.append(entry)

    def entries(self) -> tuple[AuditEntry, ...]:
        return tuple(self._entries)


def recorded_sign_offs() -> tuple[LegalSignOff, ...]:
    """Sign-offs this process is allowed to trust.

    Empty. This function does not read the environment, a file, or a database.
    A later store can replace it. This version ships no record.
    """

    return ()


def _now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return datetime.now(timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.endswith("Z"):
        return None
    body = value[:-1]
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(body, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _wildcard(value: str) -> bool:
    return value.strip().lower() in _WILDCARDS


def _tokens(values: object) -> tuple[str, ...] | None:
    """A tuple of short tokens, or None when the shape is not a token list."""

    if not isinstance(values, tuple):
        return None
    cleaned: list[str] = []
    for item in values:
        if not isinstance(item, str) or _wildcard(item) or _TOKEN.fullmatch(item) is None:
            return None
        cleaned.append(item)
    return tuple(dict.fromkeys(cleaned))


def _safe_id(value: object) -> str | None:
    if isinstance(value, str) and _SIGN_OFF_ID.fullmatch(value):
        return value
    return None


def _safe_sha(value: object) -> str | None:
    if isinstance(value, str) and _SHA256.fullmatch(value):
        return value
    return None


def _audit(
    *,
    decision: str,
    reason_codes: tuple[str, ...],
    purpose: str,
    data_classes: tuple[str, ...],
    sign_off_ids: tuple[str, ...],
    document_sha256: tuple[str, ...],
    consent: str,
    now: datetime,
) -> AuditEntry:
    return AuditEntry(
        audit_id=new_ulid(int(now.timestamp() * 1000)),
        at=now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        decision=decision,
        reason_codes=reason_codes,
        purpose=purpose if purpose in PURPOSES else "unknown",
        data_classes=tuple(item for item in data_classes if item in DATA_CLASSES),
        sign_off_ids=tuple(item for item in sign_off_ids if _safe_id(item)),
        document_sha256=tuple(item for item in document_sha256 if _safe_sha(item)),
        consent=consent,
    )


def _finish(
    log: AuditLog,
    *,
    allowed: bool,
    reason_codes: tuple[str, ...],
    purpose: str,
    data_classes: tuple[str, ...],
    sign_off_id: str | None,
    sign_off_ids: tuple[str, ...],
    document_sha256: tuple[str, ...],
    consent: str,
    now: datetime,
) -> GateDecision:
    entry = _audit(
        decision="allow" if allowed else "deny",
        reason_codes=reason_codes,
        purpose=purpose,
        data_classes=data_classes,
        sign_off_ids=sign_off_ids,
        document_sha256=document_sha256,
        consent=consent,
        now=now,
    )
    log.append(entry)
    return GateDecision(
        allowed=allowed,
        reason_codes=reason_codes,
        purpose=entry.purpose,
        data_classes=entry.data_classes,
        sign_off_id=sign_off_id if _safe_id(sign_off_id) else None,
        consent=consent,
        audit_entry=entry,
    )


def _request_problem(request: ExportRequest) -> str | None:
    if request.purpose not in PURPOSES:
        return "unknown_purpose"
    if request.projection not in {PROJECTION_FULL, PROJECTION_STRIPPED}:
        return "projection_mismatch"
    classes = _tokens(request.data_classes)
    if classes is None or any(item not in DATA_CLASSES for item in request.data_classes):
        return "unknown_data_class"
    if not classes:
        return "missing_data_class"
    base = tuple(item for item in classes if item != DATA_FACE_VOICE_RECORDING_LIKENESS)
    allowed = _PURPOSE_CLASSES[request.purpose]
    if not base or any(item not in allowed for item in base):
        return "purpose_not_allowed"
    if request.purpose == PURPOSE_ROUTER_EVAL:
        if request.projection != PROJECTION_STRIPPED:
            return "not_stripped"
    elif request.projection != PROJECTION_FULL:
        return "projection_mismatch"
    jurisdictions = _tokens(request.jurisdictions)
    if jurisdictions is None:
        return "wildcard_jurisdiction" if _has_wildcard(request.jurisdictions) else "missing_jurisdiction"
    if not jurisdictions:
        return "missing_jurisdiction"
    if not isinstance(request.modalities, tuple):
        return "unknown_modality"
    for modality in request.modalities:
        if not isinstance(modality, str) or modality not in MODALITIES:
            return "unknown_modality"
    if DATA_FACE_VOICE_RECORDING_LIKENESS in classes and not request.modalities:
        return "missing_modality"
    return None


def _has_wildcard(values: object) -> bool:
    if not isinstance(values, tuple):
        return False
    return any(isinstance(item, str) and _wildcard(item) for item in values)


def _required_classes(request: ExportRequest) -> tuple[str, ...]:
    classes = list(request.data_classes)
    if request.modalities and DATA_FACE_VOICE_RECORDING_LIKENESS not in classes:
        classes.append(DATA_FACE_VOICE_RECORDING_LIKENESS)
    return tuple(dict.fromkeys(classes))


def _record_reason(record: LegalSignOff, request: ExportRequest, now: datetime) -> str | None:
    """None when this record covers the request. One reason code otherwise."""

    if _tokens(record.jurisdiction_scope) is None or not record.jurisdiction_scope:
        return "malformed_sign_off"
    if _has_wildcard(record.jurisdiction_scope):
        return "wildcard_jurisdiction"
    classes = _tokens(record.data_classes)
    if classes is None or not classes or any(item not in DATA_CLASSES for item in record.data_classes):
        return "malformed_sign_off"
    instruments = _tokens(record.training_use_instruments)
    if instruments is None or any(item not in TRAINING_USE_INSTRUMENTS for item in record.training_use_instruments):
        return "malformed_sign_off"
    if _safe_id(record.sign_off_id) is None:
        return "malformed_sign_off"
    if not isinstance(record.document_ref, str):
        return "malformed_sign_off"
    ref = record.document_ref
    if (
        not ref
        or ref != ref.strip()
        or len(ref) > 256
        or any(char in ref for char in "\n\r")
        or ref.lower().startswith("data:")
    ):
        return "malformed_sign_off"
    if _safe_sha(record.document_sha256) is None:
        return "malformed_sign_off"
    if record.signer_role != SIGNER_ROLE:
        return "wrong_signer_role"
    if record.revoked_at is not None:
        return "revoked"
    signed_at = _parse_utc(record.signed_at)
    if signed_at is None:
        return "malformed_sign_off"
    if signed_at > now:
        return "not_yet_active"
    if record.expires_at is not None:
        expires_at = _parse_utc(record.expires_at)
        if expires_at is None or expires_at <= signed_at:
            return "malformed_sign_off"
        if expires_at <= now:
            return "expired"
    required = set(_required_classes(request))
    if not required <= set(classes):
        return "wrong_data_class"
    if not set(request.jurisdictions) <= set(record.jurisdiction_scope):
        return "jurisdiction_gap"
    if DATA_STRIPPED_CLEARANCE in required and not set(TRAINING_USE_INSTRUMENTS) <= set(instruments):
        return "missing_training_use_instruments"
    return None


def _consent(
    request: ExportRequest,
    hook: TrainingExportConsentHook,
) -> str:
    """`granted`, `missing`, `error`, or a subject reason code.

    `not_required` is handled by the caller when no modality is on the request.
    """

    if not isinstance(request.subject_ids, tuple) or not request.subject_ids:
        return "missing_subject"
    for subject_id in request.subject_ids:
        if not isinstance(subject_id, str) or _wildcard(subject_id):
            return "wildcard_subject"
        if _SUBJECT_ID.fullmatch(subject_id) is None:
            return "invalid_subject"
        for modality in request.modalities:
            try:
                allowed = hook.subject_consents_to_training_export(
                    subject_id=subject_id,
                    modality=modality,
                )
            except Exception:
                return "consent_hook_error"
            if allowed is not True:
                return "missing_consent"
    return "granted"


def _consulted(records: Sequence[LegalSignOff]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    ids: list[str] = []
    digests: list[str] = []
    for record in records:
        sign_off_id = _safe_id(record.sign_off_id) if isinstance(record, LegalSignOff) else None
        digest = _safe_sha(record.document_sha256) if isinstance(record, LegalSignOff) else None
        if sign_off_id is not None:
            ids.append(sign_off_id)
        if digest is not None:
            digests.append(digest)
    return tuple(ids), tuple(digests)


def _as_records(sign_offs: object) -> tuple[LegalSignOff, ...] | None:
    if sign_offs is None:
        return ()
    if isinstance(sign_offs, LegalSignOff):
        return (sign_offs,)
    if not isinstance(sign_offs, (list, tuple)):
        return None
    records: list[LegalSignOff] = []
    for item in sign_offs:
        if not isinstance(item, LegalSignOff):
            return None
        records.append(item)
    return tuple(records)


def evaluate(
    request: ExportRequest,
    *,
    sign_offs: Sequence[LegalSignOff] | None = None,
    consent_hook: TrainingExportConsentHook | None = None,
    audit_log: AuditLog | None = None,
    now: datetime | None = None,
) -> GateDecision:
    """Decide one export. Append exactly one audit entry. Fail closed.

    `sign_offs` defaults to `recorded_sign_offs()`, which is empty.
    `consent_hook` defaults to a hook that always returns no.
    The environment is not read.
    """

    log = audit_log if audit_log is not None else AuditLog()
    clock = _now(now)
    try:
        return _evaluate(request, sign_offs=sign_offs, consent_hook=consent_hook, log=log, now=clock)
    except Exception:
        return _finish(
            log,
            allowed=False,
            reason_codes=("gate_error",),
            purpose=request.purpose if isinstance(request, ExportRequest) else "unknown",
            data_classes=(),
            sign_off_id=None,
            sign_off_ids=(),
            document_sha256=(),
            consent="error",
            now=clock,
        )


def _evaluate(
    request: ExportRequest,
    *,
    sign_offs: Sequence[LegalSignOff] | None,
    consent_hook: TrainingExportConsentHook | None,
    log: AuditLog,
    now: datetime,
) -> GateDecision:
    hook = consent_hook if consent_hook is not None else NoTrainingExportConsent()
    if not isinstance(request, ExportRequest):
        return _finish(
            log,
            allowed=False,
            reason_codes=("unknown_purpose",),
            purpose="unknown",
            data_classes=(),
            sign_off_id=None,
            sign_off_ids=(),
            document_sha256=(),
            consent="not_required",
            now=now,
        )
    problem = _request_problem(request)
    if problem is not None:
        return _finish(
            log,
            allowed=False,
            reason_codes=(problem,),
            purpose=request.purpose,
            data_classes=request.data_classes if isinstance(request.data_classes, tuple) else (),
            sign_off_id=None,
            sign_off_ids=(),
            document_sha256=(),
            consent="not_required",
            now=now,
        )
    records = () if sign_offs is None else _as_records(sign_offs)
    if records is None:
        return _finish(
            log,
            allowed=False,
            reason_codes=("malformed_sign_off",),
            purpose=request.purpose,
            data_classes=_required_classes(request),
            sign_off_id=None,
            sign_off_ids=(),
            document_sha256=(),
            consent="not_required",
            now=now,
        )
    consulted_ids, consulted_digests = _consulted(records)
    if not records:
        return _finish(
            log,
            allowed=False,
            reason_codes=("no_sign_off",),
            purpose=request.purpose,
            data_classes=_required_classes(request),
            sign_off_id=None,
            sign_off_ids=(),
            document_sha256=(),
            consent="not_required",
            now=now,
        )
    cover: LegalSignOff | None = None
    failure = "no_sign_off"
    for record in records:
        reason = _record_reason(record, request, now)
        if reason is None:
            cover = record
            break
        failure = reason
    if cover is None:
        return _finish(
            log,
            allowed=False,
            reason_codes=(failure,),
            purpose=request.purpose,
            data_classes=_required_classes(request),
            sign_off_id=None,
            sign_off_ids=consulted_ids,
            document_sha256=consulted_digests,
            consent="not_required",
            now=now,
        )
    if request.modalities:
        consent = _consent(request, hook)
        if consent != "granted":
            if consent == "consent_hook_error":
                consent_label = "error"
                reason = "consent_hook_error"
            elif consent == "missing_consent":
                consent_label = "missing"
                reason = "missing_consent"
            else:
                consent_label = "missing"
                reason = consent
            return _finish(
                log,
                allowed=False,
                reason_codes=(reason,),
                purpose=request.purpose,
                data_classes=_required_classes(request),
                sign_off_id=cover.sign_off_id,
                sign_off_ids=consulted_ids,
                document_sha256=consulted_digests,
                consent=consent_label,
                now=now,
            )
        consent_label = "granted"
    else:
        consent_label = "not_required"
    return _finish(
        log,
        allowed=True,
        reason_codes=("covered",),
        purpose=request.purpose,
        data_classes=_required_classes(request),
        sign_off_id=cover.sign_off_id,
        sign_off_ids=consulted_ids,
        document_sha256=consulted_digests,
        consent=consent_label,
        now=now,
    )
