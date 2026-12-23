"""Device-bound approval verification. Keys are generated in the test, not stored."""

from __future__ import annotations

import ast
import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

from midplane.gateway.app import create_app
from midplane.integrations.device_approval import (
    _N,
    RESULT_CODES,
    ApprovalChallenge,
    DeviceApprovalConfigError,
    DeviceBindingModeRefused,
    DeviceEnrollment,
    ExpectedStep,
    MemoryNonceLedger,
    SignedDeviceApproval,
    binding_mode_from_env,
    build_challenge,
    challenge_json_schema,
    encode_p256_public_key,
    enrollment_json_schema,
    refuse_device_binding_warn_outside_test,
    signed_approval_json_schema,
    verify_device_approval,
)
from midplane.ids import payload_digest

NOW = datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc)
NONCE = "nonce-0123456789abcdef"
CANONICAL = (
    '{"action_digest":"f1cfe7373e141b9b66711b6b668dcb90a914ac4f8079c6d84a16f4a6fb39501c",'
    '"client_id":"ios-dev","device_id":"iphone-1","expires_at":"2026-12-08T20:05:00.000000Z",'
    '"nonce":"nonce-0123456789abcdef","role":"owner","run_id":"run-1","step":"step-1","v":1}'
)


def _sign(private_key, challenge: ApprovalChallenge, *, high_s: bool = False) -> str:
    der = private_key.sign(challenge.canonical_bytes(), ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der)
    if s > _N // 2:
        s = _N - s
    if high_s:
        s = _N - s
    raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _material(now: datetime = NOW, *, ttl_seconds: int = 300, nonce: str = NONCE):
    private_key = ec.generate_private_key(ec.SECP256R1())
    digest = payload_digest({"step_id": "step-1"})
    challenge = build_challenge(
        run_id="run-1",
        step="step-1",
        action_digest=digest,
        client_id="ios-dev",
        device_id="iphone-1",
        now=now,
        nonce=nonce,
        ttl_seconds=ttl_seconds,
    )
    enrollment = DeviceEnrollment(
        device_id="iphone-1",
        public_key=encode_p256_public_key(private_key.public_key()),
        role="owner",
        enrolled_at="2026-01-01T00:00:00.000000Z",
        revoked_at=None,
    )
    expected = ExpectedStep(
        run_id="run-1",
        step="step-1",
        action_digest=digest,
        client_id="ios-dev",
        role="owner",
    )
    signed = SignedDeviceApproval(challenge=challenge, signature=_sign(private_key, challenge))
    return private_key, enrollment, expected, signed


def _verify(signed, expected, enrollment, ledger, *, mode="block", now=NOW, enrollments=None):
    return verify_device_approval(
        signed,
        expected=expected,
        enrollments=[enrollment] if enrollments is None else enrollments,
        ledger=ledger,
        now=now,
        mode=mode,
    )


def test_canonical_challenge_matches_the_spec_vector():
    _key, enrollment, _expected, signed = _material()
    assert signed.challenge.canonical_bytes() == CANONICAL.encode()
    assert len(signed.signature) == 86
    assert len(enrollment.public_key) == 87


def test_valid_signature_records_the_role_and_consumes_the_nonce():
    _key, enrollment, expected, signed = _material()
    ledger = MemoryNonceLedger()
    result = _verify(signed, expected, enrollment, ledger)
    assert result.verified is True
    assert result.code == "ok"
    assert result.blocks is False
    assert result.role == "owner"
    assert result.device_id == "iphone-1"
    assert ledger.seen(NONCE) is True


def test_replayed_nonce_is_rejected():
    _key, enrollment, expected, signed = _material()
    ledger = MemoryNonceLedger()
    assert _verify(signed, expected, enrollment, ledger).code == "ok"
    again = _verify(signed, expected, enrollment, ledger)
    assert again.code == "nonce_reused"
    assert again.blocks is True
    assert again.role is None


def test_expired_challenge_is_rejected_and_does_not_consume_the_nonce():
    _key, enrollment, expected, signed = _material(now=NOW - timedelta(seconds=300))
    ledger = MemoryNonceLedger()
    result = _verify(signed, expected, enrollment, ledger, now=NOW)
    assert result.code == "approval_expired"
    assert result.blocks is True
    assert ledger.seen(signed.challenge.nonce) is False


def test_wrong_key_is_rejected():
    _key, enrollment, expected, signed = _material()
    other = ec.generate_private_key(ec.SECP256R1())
    forged = signed.model_copy(update={"signature": _sign(other, signed.challenge)})
    ledger = MemoryNonceLedger()
    result = _verify(forged, expected, enrollment, ledger)
    assert result.code == "bad_signature"
    assert result.blocks is True
    assert ledger.seen(NONCE) is False


def test_high_s_rewrite_verifies_and_replay_is_rejected():
    private_key, enrollment, expected, signed = _material()
    malleable = signed.model_copy(update={"signature": _sign(private_key, signed.challenge, high_s=True)})
    assert malleable.signature != signed.signature
    ledger = MemoryNonceLedger()
    accepted = _verify(malleable, expected, enrollment, ledger)
    assert accepted.code == "ok"
    assert accepted.verified is True
    assert accepted.role == "owner"
    replay = _verify(signed, expected, enrollment, ledger)
    assert replay.code == "nonce_reused"
    assert replay.blocks is True
    again = _verify(malleable, expected, enrollment, ledger)
    assert again.code == "nonce_reused"


def test_revoked_device_is_rejected():
    _key, enrollment, expected, signed = _material()
    ledger = MemoryNonceLedger()
    for revoked_at in ("2026-06-01T00:00:00.000000Z", "2027-01-01T00:00:00.000000Z"):
        revoked = enrollment.model_copy(update={"revoked_at": revoked_at})
        result = _verify(signed, expected, revoked, ledger)
        assert result.code == "device_revoked"
        assert result.blocks is True
        assert result.role is None
    assert ledger.seen(NONCE) is False


def test_mismatched_digest_is_rejected():
    _key, enrollment, expected, signed = _material()
    other = expected.model_copy(update={"action_digest": payload_digest({"step_id": "changed"})})
    ledger = MemoryNonceLedger()
    result = _verify(signed, other, enrollment, ledger)
    assert result.code == "digest_mismatch"
    assert result.blocks is True
    assert ledger.seen(NONCE) is False


def test_wrong_run_and_step_are_rejected():
    _key, enrollment, expected, signed = _material()
    ledger = MemoryNonceLedger()
    wrong_run = expected.model_copy(update={"run_id": "run-2"})
    assert _verify(signed, wrong_run, enrollment, ledger).code == "run_mismatch"
    wrong_step = expected.model_copy(update={"step": "step-2"})
    assert _verify(signed, wrong_step, enrollment, ledger).code == "step_mismatch"
    assert ledger.seen(NONCE) is False


def test_unknown_device_and_other_role_are_rejected():
    _key, enrollment, expected, signed = _material()
    ledger = MemoryNonceLedger()
    missing = _verify(signed, expected, enrollment, ledger, enrollments=[])
    assert missing.code == "unknown_device"
    operator = enrollment.model_copy(update={"role": "operator"})
    assert _verify(signed, expected, operator, ledger).code == "role_mismatch"
    assert ledger.seen(NONCE) is False


def test_flag_off_is_passthrough_and_ignores_a_process_env_block(monkeypatch):
    _key, enrollment, expected, signed = _material(now=NOW - timedelta(hours=2))
    revoked = enrollment.model_copy(update={"revoked_at": "2026-06-01T00:00:00.000000Z"})
    ledger = MemoryNonceLedger()
    monkeypatch.setenv("APPROVAL_DEVICE_BINDING", "block")
    skipped = verify_device_approval(
        {"signature": "not-a-signature"},
        expected=expected,
        enrollments=[revoked],
        ledger=ledger,
        now=NOW,
    )
    assert skipped.code == "binding_off"
    assert skipped.mode == "off"
    assert skipped.blocks is False
    assert skipped.verified is False
    assert skipped.role is None
    assert ledger.seen(signed.challenge.nonce) is False
    blocked = _verify(signed, expected, revoked, ledger, mode=binding_mode_from_env())
    assert blocked.blocks is True
    assert blocked.code == "approval_expired"


def test_warn_reports_the_failure_and_does_not_block(monkeypatch):
    monkeypatch.setenv("MIDPLANE_ENV", "test")
    _key, enrollment, expected, signed = _material()
    other = ec.generate_private_key(ec.SECP256R1())
    forged = signed.model_copy(update={"signature": _sign(other, signed.challenge)})
    ledger = MemoryNonceLedger()
    warned = _verify(forged, expected, enrollment, ledger, mode="warn")
    assert warned.code == "bad_signature"
    assert warned.blocks is False
    assert ledger.seen(NONCE) is False
    accepted = _verify(signed, expected, enrollment, ledger, mode="warn")
    assert accepted.code == "ok"
    assert accepted.role == "owner"
    replay = _verify(signed, expected, enrollment, ledger, mode="warn")
    assert replay.code == "nonce_reused"
    assert replay.blocks is False


def test_client_mismatch_far_expiry_future_enrollment_and_bad_clock():
    _key, enrollment, expected, signed = _material()
    ledger = MemoryNonceLedger()
    other_client = expected.model_copy(update={"client_id": "ios-other"})
    assert _verify(signed, other_client, enrollment, ledger).code == "client_mismatch"
    far = signed.challenge.model_copy(update={"expires_at": "2026-12-08T21:00:00.000000Z"})
    far_signed = SignedDeviceApproval(challenge=far, signature=_sign(_key, far))
    assert _verify(far_signed, expected, enrollment, ledger).code == "expiry_too_long"
    future = enrollment.model_copy(update={"enrolled_at": "2027-01-01T00:00:00.000000Z"})
    assert _verify(signed, expected, future, ledger).code == "not_yet_enrolled"
    duplicate = _verify(signed, expected, enrollment, ledger, enrollments=[enrollment, enrollment])
    assert duplicate.code == "validation_error"
    naive = _verify(signed, expected, enrollment, ledger, now=datetime(2026, 12, 8, 20, 0))
    assert naive.code == "validation_error"
    assert ledger.seen(NONCE) is False


def test_binding_mode_defaults_to_off_and_rejects_unknown_values():
    assert binding_mode_from_env({}) == "off"
    assert binding_mode_from_env({"APPROVAL_DEVICE_BINDING": "off"}) == "off"
    assert binding_mode_from_env({"APPROVAL_DEVICE_BINDING": "warn", "MIDPLANE_ENV": "test"}) == "warn"
    assert binding_mode_from_env({"APPROVAL_DEVICE_BINDING": "block"}) == "block"
    with pytest.raises(DeviceApprovalConfigError):
        binding_mode_from_env({"APPROVAL_DEVICE_BINDING": "on"})
    with pytest.raises(DeviceApprovalConfigError):
        verify_device_approval(
            {},
            expected={},
            enrollments=[],
            ledger=MemoryNonceLedger(),
            now=NOW,
            mode="true",
        )


def test_schema_snapshots_match_the_models():
    root = Path("contracts/snapshots")
    pairs = {
        "device-approval-challenge-v0.schema.json": challenge_json_schema(),
        "device-approval-signed-v0.schema.json": signed_approval_json_schema(),
        "device-enrollment-v0.schema.json": enrollment_json_schema(),
    }
    for name, live in pairs.items():
        assert json.loads((root / name).read_text()) == live
    challenge_fields = set(ApprovalChallenge.model_fields)
    assert set(challenge_json_schema()["required"]) == challenge_fields
    assert set(SignedDeviceApproval.model_fields) == set(signed_approval_json_schema()["required"])
    assert set(DeviceEnrollment.model_fields) == set(enrollment_json_schema()["required"])


def test_spec_names_every_result_code_and_the_flag():
    text = Path("docs/architecture/device-approval-verifier.md").read_text()
    for code in RESULT_CODES:
        assert f"`{code}`" in text
    assert "APPROVAL_DEVICE_BINDING" in text
    assert "off` | `warn` | `block" in text or "off|warn|block" in text or "`off` | `warn` | `block`" in text


def test_warn_is_refused_outside_test(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("MIDPLANE_ENV", raising=False)
    monkeypatch.setenv("APPROVAL_DEVICE_BINDING", "warn")
    with caplog.at_level("ERROR"):
        assert binding_mode_from_env() == "block"
    assert "warn" in caplog.text
    try:
        refuse_device_binding_warn_outside_test()
    except DeviceBindingModeRefused as exc:
        assert "MIDPLANE_ENV" in str(exc)
    else:
        raise AssertionError("warn was accepted outside test")
    try:
        create_app(database_url=f"sqlite:///{tmp_path / 'refused.sqlite'}")
    except DeviceBindingModeRefused:
        pass
    else:
        raise AssertionError("the app started with warn outside test")
    _key, enrollment, expected, signed = _material()
    outside = _verify(signed, expected, enrollment, MemoryNonceLedger(), mode="warn")
    assert outside.mode == "block"
    assert outside.code == "ok"
    monkeypatch.setenv("MIDPLANE_ENV", "test")
    assert binding_mode_from_env() == "warn"
    refuse_device_binding_warn_outside_test()


def test_verifier_is_not_on_the_decision_route_and_does_not_import_network():
    gateway = Path("midplane/gateway/app.py").read_text()
    approvals = Path("midplane/integrations/approvals.py").read_text()
    assert "verify_device_approval" not in gateway
    assert "APPROVAL_DEVICE_BINDING" not in gateway
    assert "refuse_device_binding_warn_outside_test()" in gateway
    assert "device_approval" not in approvals
    tree = ast.parse(Path("midplane/integrations/device_approval.py").read_text())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported.isdisjoint({"urllib", "socket", "http", "requests", "httpx", "ssl"})
