"""Device-bound approval verification.

The private key stays on the enrolled device. This module checks a P-256
signature over a challenge. It does not open a socket, issue an HTTP route,
or write an approval row. ``APPROVAL_DEVICE_BINDING`` defaults to ``off``.
The gateway does not call this module.

A result counts as an owner approval only when ``code`` is ``ok``.
``binding_off`` means the check was skipped.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Mapping, Protocol, Sequence

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from midplane.ids import canonical_json

logger = logging.getLogger(__name__)

# NIST P-256 order (FIPS 186-4). Low-s is s <= N/2. N is odd, so N//2 is the cut.
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ROLE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
_NONCE = re.compile(r"^[A-Za-z0-9_-]{22,128}$")
_B64 = re.compile(r"^[A-Za-z0-9_-]+$")
_TIME_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$"

ALGORITHM = "ES256"
CURVE = "P-256"
CHALLENGE_VERSION = 1
DEFAULT_TTL_SECONDS = 300
MODES = ("off", "warn", "block")
RESULT_CODES = (
    "ok",
    "binding_off",
    "validation_error",
    "run_mismatch",
    "step_mismatch",
    "digest_mismatch",
    "client_mismatch",
    "approval_expired",
    "expiry_too_long",
    "unknown_device",
    "device_revoked",
    "not_yet_enrolled",
    "role_mismatch",
    "bad_signature",
    "nonce_reused",
)

_CHALLENGE_ID = "https://schemas.midplane.local/device-approval-challenge/v0"
_SIGNED_ID = "https://schemas.midplane.local/device-approval-signed/v0"
_ENROLLMENT_ID = "https://schemas.midplane.local/device-enrollment/v0"


class DeviceApprovalConfigError(ValueError):
    """APPROVAL_DEVICE_BINDING is not off, warn, or block."""


class DeviceBindingModeRefused(RuntimeError):
    """``APPROVAL_DEVICE_BINDING=warn`` is only allowed when ``MIDPLANE_ENV=test``."""


def _env_source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _warn_allowed(source: Mapping[str, str]) -> bool:
    return source.get("MIDPLANE_ENV", "").strip().lower() == "test"


def binding_mode_from_env(env: Mapping[str, str] | None = None) -> str:
    """Read APPROVAL_DEVICE_BINDING. A missing variable is off.

    ``warn`` is allowed only when ``MIDPLANE_ENV=test``. Outside test a read
    returns ``block`` and logs an error. An unknown value raises, so a typo
    does not silently disable a mode the operator meant to set.
    """

    source = _env_source(env)
    if "APPROVAL_DEVICE_BINDING" not in source:
        return "off"
    raw = source["APPROVAL_DEVICE_BINDING"].strip().lower()
    if raw in {"off", "block"}:
        return raw
    if raw == "warn":
        if _warn_allowed(source):
            return "warn"
        logger.error(
            "APPROVAL_DEVICE_BINDING=warn is refused outside MIDPLANE_ENV=test; treating it as block"
        )
        return "block"
    raise DeviceApprovalConfigError("APPROVAL_DEVICE_BINDING must be off, warn, or block.")


def refuse_device_binding_warn_outside_test(env: Mapping[str, str] | None = None) -> None:
    """Startup check. ``warn`` must not boot outside the test environment."""

    source = _env_source(env)
    raw = source.get("APPROVAL_DEVICE_BINDING", "off").strip().lower()
    if raw == "warn" and not _warn_allowed(source):
        raise DeviceBindingModeRefused(
            "APPROVAL_DEVICE_BINDING=warn is refused outside MIDPLANE_ENV=test."
        )


def _resolve_mode(mode: str) -> str:
    """Apply an explicit mode, still refusing warn outside MIDPLANE_ENV=test."""

    return binding_mode_from_env(
        {
            "APPROVAL_DEVICE_BINDING": mode,
            "MIDPLANE_ENV": os.environ.get("MIDPLANE_ENV", ""),
        }
    )


def format_timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise DeviceApprovalConfigError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_timestamp(value: str) -> datetime:
    if not _TIME.fullmatch(value):
        raise ValueError("timestamp must be YYYY-MM-DDTHH:MM:SS.ffffffZ")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise DeviceApprovalConfigError("now must be timezone-aware")
    return value.astimezone(timezone.utc)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(value: str) -> bytes:
    if not _B64.fullmatch(value):
        raise ValueError("expected unpadded base64url")
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except Exception as exc:
        raise ValueError("expected unpadded base64url") from exc


def encode_p256_public_key(public_key: ec.EllipticCurvePublicKey) -> str:
    """65-byte SEC1 uncompressed point, unpadded base64url.

    CryptoKit exposes the same bytes as ``P256.Signing.PublicKey.x963Representation``.
    """

    if not isinstance(public_key.curve, ec.SECP256R1):
        raise ValueError("public key must be P-256")
    raw = public_key.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    if len(raw) != 65 or raw[0] != 0x04:
        raise ValueError("public key must be an uncompressed P-256 point")
    return _b64url_encode(raw)


def _load_public_key(encoded: str) -> ec.EllipticCurvePublicKey:
    raw = _b64url_decode(encoded)
    if len(raw) != 65 or raw[0] != 0x04:
        raise ValueError("public key must be an uncompressed P-256 point")
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)


def _split_signature(signature: str) -> tuple[int, int] | None:
    try:
        raw = _b64url_decode(signature)
    except ValueError:
        return None
    if len(raw) != 64:
        return None
    r = int.from_bytes(raw[:32], "big")
    s = int.from_bytes(raw[32:], "big")
    if not (1 <= r < _N and 1 <= s < _N):
        return None
    # CryptoKit does not force low-s. Fold s into the low half and accept it.
    # A second encoding of the same signature still shares the nonce.
    if s > _N // 2:
        s = _N - s
    return r, s


def _signature_matches(public_key: ec.EllipticCurvePublicKey, payload: bytes, signature: str) -> bool:
    pair = _split_signature(signature)
    if pair is None:
        return False
    der = utils.encode_dss_signature(*pair)
    try:
        public_key.verify(der, payload, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        return False
    return True


def _check_slug(value: str) -> str:
    if not _SLUG.fullmatch(value):
        raise ValueError("expected a slug of 1 to 128 characters")
    return value


def _check_role(value: str) -> str:
    if not _ROLE.fullmatch(value):
        raise ValueError("role must be a lowercase slug")
    return value


def _check_digest(value: str) -> str:
    if not _DIGEST.fullmatch(value):
        raise ValueError("action_digest must be 64 lowercase hex characters")
    return value


def _check_time(value: str) -> str:
    _parse_timestamp(value)
    return value


def _check_nonce(value: str) -> str:
    if not _NONCE.fullmatch(value):
        raise ValueError("nonce must be 22 to 128 base64url characters")
    return value


def _check_public_key(value: str) -> str:
    _load_public_key(value)
    return value


def _check_signature_shape(value: str) -> str:
    raw = _b64url_decode(value)
    if len(raw) != 64:
        raise ValueError("signature must be 64 bytes")
    return value


class ApprovalChallenge(BaseModel):
    """Bytes covered by the device signature. Key order on the wire is canonical JSON."""

    model_config = ConfigDict(extra="forbid")

    action_digest: str
    client_id: str
    device_id: str
    expires_at: str
    nonce: str
    role: str
    run_id: str
    step: str
    v: int

    @field_validator("action_digest")
    @classmethod
    def digest_is_hex(cls, value: str) -> str:
        return _check_digest(value)

    @field_validator("client_id", "device_id", "run_id", "step")
    @classmethod
    def slug(cls, value: str) -> str:
        return _check_slug(value)

    @field_validator("role")
    @classmethod
    def role_slug(cls, value: str) -> str:
        return _check_role(value)

    @field_validator("expires_at")
    @classmethod
    def expiry_form(cls, value: str) -> str:
        return _check_time(value)

    @field_validator("nonce")
    @classmethod
    def nonce_form(cls, value: str) -> str:
        return _check_nonce(value)

    @field_validator("v")
    @classmethod
    def version_is_one(cls, value: int) -> int:
        if value != CHALLENGE_VERSION:
            raise ValueError("v must be 1")
        return value

    def canonical_bytes(self) -> bytes:
        body = {
            "action_digest": self.action_digest,
            "client_id": self.client_id,
            "device_id": self.device_id,
            "expires_at": self.expires_at,
            "nonce": self.nonce,
            "role": self.role,
            "run_id": self.run_id,
            "step": self.step,
            "v": self.v,
        }
        return canonical_json(body).encode("utf-8")


class SignedDeviceApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")

    challenge: ApprovalChallenge
    signature: str

    @field_validator("signature")
    @classmethod
    def signature_shape(cls, value: str) -> str:
        return _check_signature_shape(value)


class DeviceEnrollment(BaseModel):
    """Public enrollment record. No private key and no person's name."""

    model_config = ConfigDict(extra="forbid")

    device_id: str
    public_key: str
    role: str
    enrolled_at: str
    revoked_at: str | None

    @field_validator("device_id")
    @classmethod
    def device_slug(cls, value: str) -> str:
        return _check_slug(value)

    @field_validator("public_key")
    @classmethod
    def key_is_p256(cls, value: str) -> str:
        return _check_public_key(value)

    @field_validator("role")
    @classmethod
    def role_slug(cls, value: str) -> str:
        return _check_role(value)

    @field_validator("enrolled_at")
    @classmethod
    def enrolled_form(cls, value: str) -> str:
        return _check_time(value)

    @field_validator("revoked_at")
    @classmethod
    def revoked_form(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _check_time(value)


class ExpectedStep(BaseModel):
    """The gated step the server already stored. Do not copy this from the signature."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    step: str
    action_digest: str
    client_id: str
    role: str = "owner"

    @field_validator("run_id", "step", "client_id")
    @classmethod
    def slug(cls, value: str) -> str:
        return _check_slug(value)

    @field_validator("action_digest")
    @classmethod
    def digest_is_hex(cls, value: str) -> str:
        return _check_digest(value)

    @field_validator("role")
    @classmethod
    def role_slug(cls, value: str) -> str:
        return _check_role(value)


@dataclass(frozen=True)
class VerificationResult:
    mode: str
    code: str
    device_id: str | None = None
    role: str | None = None

    @property
    def verified(self) -> bool:
        return self.code == "ok"

    @property
    def blocks(self) -> bool:
        """True only in block mode when the signature was not accepted."""

        return self.mode == "block" and not self.verified


class NonceLedger(Protocol):
    def seen(self, nonce: str) -> bool:
        """Return whether this nonce was already accepted."""

    def consume(self, nonce: str) -> bool:
        """Remember a nonce that just verified. Return False if it was already accepted."""


class MemoryNonceLedger:
    """Process-local replay set. Not shared across machines or restarts."""

    def __init__(self) -> None:
        self._seen: set[str] = set()
        self._lock = threading.Lock()

    def seen(self, nonce: str) -> bool:
        with self._lock:
            return nonce in self._seen

    def consume(self, nonce: str) -> bool:
        with self._lock:
            if nonce in self._seen:
                return False
            self._seen.add(nonce)
            return True


def build_challenge(
    *,
    run_id: str,
    step: str,
    action_digest: str,
    client_id: str,
    device_id: str,
    now: datetime,
    role: str = "owner",
    nonce: str | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> ApprovalChallenge:
    """Build the object a device signs. There is no HTTP issuer in v0.

    ``ttl_seconds`` cannot exceed ``DEFAULT_TTL_SECONDS`` (300). The verifier
    rejects a later ``expires_at`` on that same window.
    """

    if ttl_seconds < 1 or ttl_seconds > DEFAULT_TTL_SECONDS:
        raise DeviceApprovalConfigError(f"ttl_seconds must be from 1 to {DEFAULT_TTL_SECONDS}.")
    issued = _as_utc(now)
    return ApprovalChallenge(
        action_digest=action_digest,
        client_id=client_id,
        device_id=device_id,
        expires_at=format_timestamp(issued + timedelta(seconds=ttl_seconds)),
        nonce=secrets.token_urlsafe(32) if nonce is None else nonce,
        role=role,
        run_id=run_id,
        step=step,
        v=CHALLENGE_VERSION,
    )


def _object_schema(schema_id: str, title: str, properties: dict, required: list[str]) -> dict:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": schema_id,
        "title": title,
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
    }


def _slug_prop() -> dict:
    return {"type": "string", "minLength": 1, "maxLength": 128, "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"}


def _time_prop() -> dict:
    return {"type": "string", "pattern": _TIME_PATTERN}


def challenge_json_schema() -> dict:
    return _object_schema(
        _CHALLENGE_ID,
        "ApprovalChallenge",
        {
            "action_digest": {"type": "string", "pattern": r"^[0-9a-f]{64}$"},
            "client_id": _slug_prop(),
            "device_id": _slug_prop(),
            "expires_at": _time_prop(),
            "nonce": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{22,128}$"},
            "role": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,31}$"},
            "run_id": _slug_prop(),
            "step": _slug_prop(),
            "v": {"type": "integer", "const": 1},
        },
        [
            "action_digest",
            "client_id",
            "device_id",
            "expires_at",
            "nonce",
            "role",
            "run_id",
            "step",
            "v",
        ],
    )


def signed_approval_json_schema() -> dict:
    challenge = challenge_json_schema()
    nested = {key: value for key, value in challenge.items() if key not in {"$schema", "$id"}}
    return _object_schema(
        _SIGNED_ID,
        "SignedDeviceApproval",
        {
            "challenge": nested,
            "signature": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{86}$"},
        },
        ["challenge", "signature"],
    )


def enrollment_json_schema() -> dict:
    return _object_schema(
        _ENROLLMENT_ID,
        "DeviceEnrollment",
        {
            "device_id": _slug_prop(),
            "public_key": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{87}$"},
            "role": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,31}$"},
            "enrolled_at": _time_prop(),
            "revoked_at": {
                "anyOf": [
                    {"type": "string", "pattern": _TIME_PATTERN},
                    {"type": "null"},
                ]
            },
        },
        ["device_id", "public_key", "role", "enrolled_at", "revoked_at"],
    )


def verify_device_approval(
    approval: SignedDeviceApproval | Mapping,
    *,
    expected: ExpectedStep | Mapping,
    enrollments: Sequence[DeviceEnrollment | Mapping],
    ledger: NonceLedger,
    now: datetime,
    mode: str = "off",
    max_ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> VerificationResult:
    """Check one signed approval. No clock read and no network.

    ``mode`` defaults to ``off``, which returns ``binding_off`` without
    reading the signature or the ledger. ``warn`` reports the failure code
    and does not block, and only when ``MIDPLANE_ENV=test``. Outside test,
    ``warn`` runs as ``block``. ``block`` blocks unless ``code`` is ``ok``.

    The action digest is compared to ``expected``. It is not recomputed.
    """

    mode_name = _resolve_mode(mode)
    if mode_name == "off":
        return VerificationResult(mode="off", code="binding_off")

    def finish(code: str, *, device_id: str | None = None, role: str | None = None) -> VerificationResult:
        recorded_role = role if code == "ok" else None
        return VerificationResult(mode=mode_name, code=code, device_id=device_id, role=recorded_role)

    if max_ttl_seconds < 1:
        return finish("validation_error")
    try:
        checked_now = _as_utc(now)
    except DeviceApprovalConfigError:
        return finish("validation_error")

    try:
        signed = approval if isinstance(approval, SignedDeviceApproval) else SignedDeviceApproval.model_validate(approval)
        expect = (
            expected if isinstance(expected, ExpectedStep) else ExpectedStep.model_validate(expected)
        )
        rows = _index_enrollments(enrollments)
    except (ValidationError, ValueError):
        return finish("validation_error")

    challenge = signed.challenge
    device_id = challenge.device_id
    if challenge.run_id != expect.run_id:
        return finish("run_mismatch", device_id=device_id)
    if challenge.step != expect.step:
        return finish("step_mismatch", device_id=device_id)
    if challenge.action_digest != expect.action_digest:
        return finish("digest_mismatch", device_id=device_id)
    if challenge.client_id != expect.client_id:
        return finish("client_mismatch", device_id=device_id)

    expires = _parse_timestamp(challenge.expires_at)
    if expires <= checked_now:
        return finish("approval_expired", device_id=device_id)
    if expires > checked_now + timedelta(seconds=max_ttl_seconds):
        return finish("expiry_too_long", device_id=device_id)

    device = rows.get(device_id)
    if device is None:
        return finish("unknown_device", device_id=device_id)
    if device.revoked_at is not None:
        return finish("device_revoked", device_id=device_id)
    enrolled_at = _parse_timestamp(device.enrolled_at)
    if enrolled_at > checked_now:
        return finish("not_yet_enrolled", device_id=device_id)
    if challenge.role != device.role or challenge.role != expect.role:
        return finish("role_mismatch", device_id=device_id)

    try:
        public_key = _load_public_key(device.public_key)
    except ValueError:
        return finish("validation_error", device_id=device_id)
    if not _signature_matches(public_key, challenge.canonical_bytes(), signed.signature):
        return finish("bad_signature", device_id=device_id)
    if not ledger.consume(challenge.nonce):
        return finish("nonce_reused", device_id=device_id)
    return finish("ok", device_id=device.device_id, role=device.role)


def _index_enrollments(enrollments: Sequence[DeviceEnrollment | Mapping]) -> dict[str, DeviceEnrollment]:
    rows: dict[str, DeviceEnrollment] = {}
    for item in enrollments:
        row = item if isinstance(item, DeviceEnrollment) else DeviceEnrollment.model_validate(item)
        if row.device_id in rows:
            raise ValueError("duplicate device_id")
        rows[row.device_id] = row
    return rows
