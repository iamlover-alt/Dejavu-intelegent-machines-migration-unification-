from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

import yaml

from midplane.contracts.diff import collect_report
from midplane.contracts.schemas import consent_record_schema
from midplane.graph import run_review
from midplane.ids import sha256_text
from midplane.integrations.approvals import ApprovalQueue
from midplane.integrations.clearance import (
    CONSENT_AUTHORIZES_EXPORT,
    CONSENT_AUTHORIZES_TRAINING,
    ConsentModeRefused,
    FakeClearanceAdapter,
    consent_mode_from_env,
    perform_clearance,
    refuse_consent_warn_outside_test,
)
from midplane.integrations.consent import (
    SQLITE_DDL,
    ConsentConflict,
    ConsentRefused,
    StoreConsentRecorder,
)
from midplane.models import FakeModelProvider
from midplane.store import SqliteEpisodeStore

NOW = "2026-06-01T00:00:00.000000Z"
DIGEST = "ab" * 32
OTHER_DIGEST = "cd" * 32


def _fields(**overrides) -> dict:
    base = {
        "subject_id": "speaker-1",
        "subject_role": "subject",
        "modality": "recording",
        "allowed_desks": ["otter"],
        "allowed_uses": ["transcription"],
        "method": "esign",
        "evidence_ref": "esign-packet-1",
        "evidence_sha256": DIGEST,
        "jurisdiction_hint": "US-CA",
        "consent_text_version": "text-v1",
        "granted_at": "2026-01-01T00:00:00.000000Z",
        "expires_at": "2027-01-01T00:00:00.000000Z",
        "recorded_by_role": "owner",
    }
    base.update(overrides)
    return base


def _open(tmp_path, name="consent.sqlite"):
    path = tmp_path / name
    recorder = StoreConsentRecorder(f"sqlite:///{path}", now=lambda: NOW)
    return path, recorder


def _task(
    subjects=("speaker-1",),
    scope="transcription",
    modality="recording",
    modalities=None,
    consent_text_version="text-v1",
    desk="otter",
    **extra,
) -> dict:
    binding: dict = {"subjects": list(subjects), "scope": scope}
    if consent_text_version is not None:
        binding["consent_text_version"] = consent_text_version
    if modalities is not None:
        binding["modalities"] = list(modalities)
    elif modality is not None:
        binding["modality"] = modality
    task = {
        "brief": "Read this aloud",
        "agent_ids": [desk],
        "transport_executes": True,
        "step_actions": {desk: binding},
    }
    task.update(extra)
    return task


def _run(task, recorder, queue=None, enabled=False):
    return perform_clearance(
        task,
        run_id="run-consent",
        adapter=FakeClearanceAdapter(),
        approvals=queue,
        approvals_enabled=enabled,
        client_id="ios-dev",
        recorder=recorder,
    )


def _held(result) -> None:
    assert result.output["proposed_state"] == "skipped"
    assert result.output["steps"][0]["proposed_state"] == "skipped"
    assert result.output["approval_ids"] == []
    assert result.output["consent_authorizes_training"] is False
    assert result.output["consent_authorizes_export"] is False
    assert result.outcome == "success"


def test_default_block_with_no_recorder(monkeypatch):
    monkeypatch.delenv("CLEARANCE_CONSENT_MODE", raising=False)
    monkeypatch.delenv("MIDPLANE_ENV", raising=False)
    assert consent_mode_from_env() == "block"
    result = _run(_task(), None)
    _held(result)
    assert result.output["consent_mode"] == "block"
    assert result.output["steps"][0]["needs_consent"] is True


def test_matching_active_consent_lets_the_step_proceed(tmp_path, monkeypatch):
    monkeypatch.delenv("CLEARANCE_CONSENT_MODE", raising=False)
    path, recorder = _open(tmp_path)
    queue = ApprovalQueue(f"sqlite:///{path}", enabled=True)
    try:
        stored = recorder.record(_fields())
        assert stored.training_use is False
        assert stored.export_authorized is False
        result = _run(_task(), recorder, queue, True)
        both = recorder.record(
            _fields(
                subject_id="speaker-2",
                evidence_ref="esign-packet-2",
                evidence_sha256=OTHER_DIGEST,
            )
        )
        covered = _run(_task(subjects=("speaker-1", "speaker-2")), recorder, queue, True)
        reasons = [row["reason"] for row in recorder.audit_rows() if row["action"] == "verify"]
    finally:
        recorder.close()
        queue.close()
    assert result.output["proposed_state"] == "awaiting_approval"
    assert result.output["steps"][0]["proposed_state"] == "awaiting_approval"
    assert result.output["steps"][0]["consent_warning"] is None
    assert result.output["consent_authorizes_training"] is False
    assert result.output["consent_authorizes_export"] is False
    assert result.output["approval_ids"]
    assert covered.output["steps"][0]["proposed_state"] == "awaiting_approval"
    assert None in reasons
    assert stored.id
    assert both.subject_id == "speaker-2"


def test_expired_revoked_and_not_yet_granted_stay_held(tmp_path, monkeypatch):
    monkeypatch.delenv("CLEARANCE_CONSENT_MODE", raising=False)
    _path, recorder = _open(tmp_path)
    try:
        expired = recorder.record(_fields(expires_at="2026-05-01T00:00:00.000000Z", evidence_ref="exp"))
        assert recorder.verify(
            agent_id="otter",
            subject="speaker-1",
            scope="transcription",
            modality="recording",
            consent_text_version="text-v1",
        ) is None
        expired_run = _run(_task(), recorder)
        future = recorder.record(
            _fields(
                subject_id="speaker-9",
                evidence_ref="future",
                evidence_sha256="12" * 32,
                granted_at="2026-12-01T00:00:00.000000Z",
                expires_at="2027-12-01T00:00:00.000000Z",
            )
        )
        future_run = _run(_task(subjects=("speaker-9",)), recorder)
        live = recorder.record(
            _fields(subject_id="speaker-3", evidence_ref="live", evidence_sha256="34" * 32, expires_at=None)
        )
        assert recorder.verify(
            agent_id="otter",
            subject="speaker-3",
            scope="transcription",
            modality="recording",
            consent_text_version="text-v1",
        ) is not None
        revoked = recorder.revoke(evidence_sha256=live.evidence_sha256, actor_role="owner", reason="withdrawn")
        again = recorder.revoke(evidence_sha256=live.evidence_sha256, actor_role="owner")
        revoked_run = _run(_task(subjects=("speaker-3",)), recorder)
        replay = recorder.record(
            _fields(subject_id="speaker-3", evidence_ref="live", evidence_sha256="34" * 32, expires_at=None)
        )
        held_reasons = {row["reason"] for row in recorder.audit_rows() if row["outcome"] == "held"}
    finally:
        recorder.close()
    _held(expired_run)
    _held(future_run)
    _held(revoked_run)
    assert expired.expires_at == "2026-05-01T00:00:00.000000Z"
    assert future.granted_at == "2026-12-01T00:00:00.000000Z"
    assert again.revoked_at == revoked.revoked_at
    assert replay.revoked_at == revoked.revoked_at
    assert replay.id == live.id
    assert {"expired", "not_yet_active", "revoked"} <= held_reasons


def test_wildcard_wrong_desk_wrong_modality_and_missing_subject_stay_held(tmp_path, monkeypatch):
    monkeypatch.delenv("CLEARANCE_CONSENT_MODE", raising=False)
    path, recorder = _open(tmp_path)
    try:
        try:
            recorder.record(_fields(subject_id="anyone"))
        except ConsentRefused as exc:
            assert "wildcard" in str(exc) or "handle" in str(exc)
        else:
            raise AssertionError("wildcard subject was stored")
        try:
            recorder.record(_fields(allowed_uses=["*"]))
        except ConsentRefused as exc:
            assert "wildcard" in str(exc)
        else:
            raise AssertionError("wildcard use was stored")
        recorder.record(_fields())
        declared = _run(_task(subjects=("anyone",), scope="anything"), recorder)
        wrong_desk = _run(_task(desk="eleven"), recorder)
        wrong_modality = _run(_task(modality="face"), recorder)
        missing_modality = _run(_task(modality=None), recorder)
        missing_subject = _run(_task(subjects=("speaker-1", "speaker-2")), recorder)
        conn = sqlite3.connect(path)
        conn.execute(
            """
            insert into consent_records (
              id, subject_id, subject_role, modality, allowed_desks_json, allowed_uses_json,
              training_use, export_authorized, method, evidence_ref, evidence_sha256,
              jurisdiction_hint, consent_text_version, granted_at, expires_at, revoked_at,
              supersedes_id, superseded_at, superseded_by_id, recorded_by_role, created_at
            ) values (
              'wild-1', 'speaker-4', 'subject', 'recording', '["otter"]', '["*"]',
              0, 0, 'esign', 'wild-ref', ?, 'US-IL', 'text-v1', ?, null, null,
              null, null, null, 'owner', ?
            )
            """,
            ("ef" * 32, "2026-01-01T00:00:00.000000Z", NOW),
        )
        conn.commit()
        conn.close()
        wildcard_row = recorder.verify(
            agent_id="otter",
            subject="speaker-4",
            scope="transcription",
            modality="recording",
            consent_text_version="text-v1",
        )
        wildcard_run = _run(_task(subjects=("speaker-4",)), recorder)
        held_reasons = {row["reason"] for row in recorder.audit_rows() if row["outcome"] == "held"}
    finally:
        recorder.close()
    assert declared.outcome == "error"
    assert "wildcard" in declared.error
    _held(wrong_desk)
    _held(wrong_modality)
    _held(missing_modality)
    _held(missing_subject)
    assert wildcard_row is None
    _held(wildcard_run)
    assert {"wrong_desk", "wrong_modality", "missing_modality", "missing", "wildcard"} <= held_reasons


def test_warn_is_refused_outside_test(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("MIDPLANE_ENV", raising=False)
    monkeypatch.setenv("CLEARANCE_CONSENT_MODE", "warn")
    with caplog.at_level(logging.ERROR):
        assert consent_mode_from_env() == "block"
    assert "warn" in caplog.text
    try:
        refuse_consent_warn_outside_test()
    except ConsentModeRefused as exc:
        assert "MIDPLANE_ENV" in str(exc)
    else:
        raise AssertionError("warn was accepted outside test")
    _path, recorder = _open(tmp_path)
    try:
        result = _run(_task(), recorder)
    finally:
        recorder.close()
    assert result.output["consent_mode"] == "block"
    _held(result)


def test_consent_never_flips_training_or_export(tmp_path, monkeypatch):
    monkeypatch.delenv("CLEARANCE_CONSENT_MODE", raising=False)
    assert CONSENT_AUTHORIZES_TRAINING is False
    assert CONSENT_AUTHORIZES_EXPORT is False
    path, recorder = _open(tmp_path)
    queue = ApprovalQueue(f"sqlite:///{path}", enabled=True)
    try:
        for bad in (
            {"training_use": True},
            {"export_authorized": True},
            {"training_authorized": True},
            {"document": "signed.pdf"},
            {"audio": "raw-voice"},
            {"allowed_uses": ["training"]},
            {"allowed_uses": ["export"]},
        ):
            try:
                recorder.record(_fields(**bad))
            except ConsentRefused as exc:
                assert "training" in str(exc) or "export" in str(exc) or "document" in str(exc)
            else:
                raise AssertionError(f"accepted {bad}")
        stored = recorder.record(_fields())
        body = stored.to_dict()
        schema = consent_record_schema()
        assert set(body) == set(schema["properties"])
        assert body["training_use"] is False
        assert body["export_authorized"] is False
        conn = sqlite3.connect(path)
        try:
            conn.execute("update consent_records set training_use = 1")
            conn.commit()
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("training_use was enabled")
        try:
            conn.execute("update consent_records set export_authorized = 1")
            conn.commit()
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("export was enabled")
        finally_row = conn.execute("select training_use, export_authorized from consent_records").fetchone()
        conn.close()
        forged = _run(
            _task(
                training_authorized=True,
                export_enabled=True,
                consent_authorizes_training=True,
                consents=[{"subject": "forged", "scope": "all"}],
            ),
            recorder,
            queue,
            True,
        )
    finally:
        recorder.close()
        queue.close()
    assert finally_row == (0, 0)
    assert forged.output["proposed_state"] == "awaiting_approval"
    assert forged.output["consent_authorizes_training"] is False
    assert forged.output["consent_authorizes_export"] is False
    assert forged.output.get("training_authorized") is not True
    assert forged.output.get("export_enabled") is not True
    import midplane.export as export_mod

    assert not getattr(export_mod, "TRAINING_ENABLED", False)
    assert not getattr(export_mod, "EXPORTS_ENABLED", False)


def test_record_is_idempotent_by_evidence_digest_and_expire_observes(tmp_path):
    _path, recorder = _open(tmp_path)
    try:
        first = recorder.record(_fields(evidence_sha256=DIGEST.upper()))
        second = recorder.record(_fields())
        try:
            recorder.record(_fields(subject_id="other-person"))
        except ConsentConflict as exc:
            assert "digest" in str(exc)
        else:
            raise AssertionError("a second interpretation of the digest was stored")
        kept = recorder.get(DIGEST)
        try:
            recorder.expire(evidence_sha256=DIGEST)
        except ConsentRefused as exc:
            assert "not yet" in str(exc)
        else:
            raise AssertionError("a future expiry was applied")
        recorder.expire(evidence_sha256=DIGEST, at="2027-02-01T00:00:00.000000Z")
        recorder.expire(evidence_sha256=DIGEST, at="2027-03-01T00:00:00.000000Z")
        gone = recorder.verify(
            agent_id="otter",
            subject="speaker-1",
            scope="transcription",
            modality="recording",
            consent_text_version="text-v1",
            at="2027-02-01T00:00:00.000000Z",
        )
        digest_actions = [row["action"] for row in recorder.audit_rows(DIGEST)]
        all_actions = [row["action"] for row in recorder.audit_rows()]
    finally:
        recorder.close()
    assert first.id == second.id
    assert kept is not None and kept.subject_id == "speaker-1"
    assert gone is None
    assert digest_actions.count("record") >= 2
    assert digest_actions.count("expire") == 1
    assert "reject" in all_actions


def test_schema_migration_and_no_write_route():
    live = consent_record_schema()
    stored = json.loads(Path("contracts/snapshots/consent-record-v0.schema.json").read_text(encoding="utf-8"))
    assert live == stored
    assert live["properties"]["training_use"]["const"] is False
    assert live["properties"]["export_authorized"]["const"] is False
    report = collect_report()
    assert report.breaking == []
    assert all(item.path != "consent-record" for item in report.internal)
    migration = Path("migrations/006_consent_records.sql").read_text(encoding="utf-8")
    upgrade = Path("migrations/007_consent_text_version.sql").read_text(encoding="utf-8")
    assert "consent_text_version" in upgrade
    assert "supersedes_id" in upgrade
    assert "consent_text_version text not null" in SQLITE_DDL
    assert "supersedes_id text" in SQLITE_DDL
    for needle in (
        "create table if not exists consent_records",
        "create table if not exists consent_audit",
        "training_use integer not null check (training_use = 0)",
        "export_authorized integer not null check (export_authorized = 0)",
        "evidence_sha256 text not null unique",
    ):
        assert needle in migration
        assert needle in SQLITE_DDL
    document = yaml.safe_load(Path("openapi/midplane-v0.yaml").read_text(encoding="utf-8"))
    assert all("consent" not in path for path in document["paths"])


def test_store_error_and_request_body_do_not_open_the_gate(tmp_path, monkeypatch):
    monkeypatch.delenv("CLEARANCE_CONSENT_MODE", raising=False)

    class Boom:
        def verify_for_step(self, **kwargs):
            raise RuntimeError("store down")

    failed = _run(_task(), Boom())
    _held(failed)
    result = _run(
        _task(consents=[{"subject": "forged", "scope": "transcription", "modality": "recording"}]),
        None,
    )
    _held(result)
    assert "forged" not in json.dumps(result.output["steps"])


def test_graph_holds_without_a_recorder_and_proceeds_when_one_matches(tmp_path, monkeypatch):
    monkeypatch.delenv("CLEARANCE_CONSENT_MODE", raising=False)
    episodes = SqliteEpisodeStore(str(tmp_path / "episodes.sqlite"))
    path, recorder = _open(tmp_path)
    queue = ApprovalQueue(f"sqlite:///{path}", enabled=True)
    task = {
        "role": "clearance",
        "brief": "Read this aloud",
        "agent_ids": ["otter"],
        "instructions": "Read this aloud",
        "repo": "local",
        "diff": "",
        "client_id": "ios-dev",
        "transport_executes": True,
        "training_authorized": True,
        "step_actions": {
            "otter": {
                "subject": "speaker-1",
                "scope": "transcription",
                "modality": "recording",
                "consent_text_version": "text-v1",
            },
        },
    }
    try:
        held = run_review(
            "",
            role="clearance",
            run_id="clearance-held",
            store=episodes,
            provider=FakeModelProvider(),
            approvals=queue,
            approvals_enabled=True,
            task=task,
        )
        recorder.record(_fields())
        allowed = run_review(
            "",
            role="clearance",
            run_id="clearance-allowed",
            store=episodes,
            provider=FakeModelProvider(),
            approvals=queue,
            approvals_enabled=True,
            consent_recorder=recorder,
            task=dict(task),
        )
    finally:
        recorder.close()
        queue.close()
        episodes.close()
    assert held.episode.outputs["proposed_state"] == "skipped"
    assert held.episode.outputs["consent_authorizes_training"] is False
    assert held.episode.outputs["consent_authorizes_export"] is False
    assert allowed.episode.outputs["proposed_state"] == "awaiting_approval"
    assert allowed.episode.outputs["consent_authorizes_training"] is False
    assert allowed.episode.outputs["consent_authorizes_export"] is False
    assert allowed.episode.outputs["steps"][0]["handoff_digest"] == sha256_text("fake handoff otter 1")
    assert allowed.episode.outputs["steps"][0]["handoff_digest"] != DIGEST
    dumped = json.dumps(allowed.episode.outputs)
    assert "esign-packet-1" not in dumped
    assert "speaker-1" not in dumped


def test_every_required_modality_must_match(tmp_path, monkeypatch):
    monkeypatch.delenv("CLEARANCE_CONSENT_MODE", raising=False)
    path, recorder = _open(tmp_path)
    queue = ApprovalQueue(f"sqlite:///{path}", enabled=True)
    try:
        recorder.record(
            _fields(
                modality="voice",
                allowed_desks=["eleven"],
                allowed_uses=["voice_clone"],
                evidence_ref="voice-sig",
                evidence_sha256="11" * 32,
            )
        )
        voice_only = _run(
            _task(modalities=("voice", "likeness"), scope="voice_clone", desk="eleven"),
            recorder,
            queue,
            True,
        )
        recorder.record(
            _fields(
                modality="likeness",
                allowed_uses=["voice_clone"],
                allowed_desks=["eleven"],
                evidence_ref="likeness-sig",
                evidence_sha256="22" * 32,
            )
        )
        both = _run(
            _task(modalities=("voice", "likeness"), scope="voice_clone", desk="eleven"),
            recorder,
            queue,
            True,
        )
    finally:
        recorder.close()
        queue.close()
    _held(voice_only)
    assert both.output["proposed_state"] == "awaiting_approval"
    assert both.output["consent_authorizes_training"] is False
    assert both.output["consent_authorizes_export"] is False


def test_changed_text_desk_or_use_needs_a_new_signature(tmp_path, monkeypatch):
    monkeypatch.delenv("CLEARANCE_CONSENT_MODE", raising=False)
    path, recorder = _open(tmp_path)
    queue = ApprovalQueue(f"sqlite:///{path}", enabled=True)
    try:
        current = recorder.record(_fields())
        try:
            recorder.record(_fields(consent_text_version="text-v2"))
        except ConsentConflict as exc:
            assert "digest" in str(exc)
        else:
            raise AssertionError("the same digest accepted a new text version")
        try:
            recorder.record(_fields(allowed_desks=["otter", "eleven"], evidence_sha256="33" * 32, evidence_ref="wider"))
        except ConsentRefused as exc:
            assert "supersede" in str(exc)
        else:
            raise AssertionError("a new desk was added without a new signature link")
        stale = _run(_task(consent_text_version="text-v2"), recorder, queue, True)
        missing_version = _run(_task(consent_text_version=None), recorder, queue, True)
        renewed = recorder.record(
            _fields(
                consent_text_version="text-v2",
                allowed_desks=["otter", "eleven"],
                evidence_ref="text-v2-sig",
                evidence_sha256="44" * 32,
                supersedes_id=current.id,
            )
        )
        old_text = _run(_task(consent_text_version="text-v1"), recorder, queue, True)
        new_desk = _run(_task(consent_text_version="text-v2", desk="eleven"), recorder, queue, True)
    finally:
        recorder.close()
        queue.close()
    _held(stale)
    _held(missing_version)
    _held(old_text)
    assert renewed.supersedes_id == current.id
    assert renewed.consent_text_version == "text-v2"
    assert new_desk.output["proposed_state"] == "awaiting_approval"


def test_renewal_is_a_new_digest_linked_to_the_earlier_row(tmp_path):
    _path, recorder = _open(tmp_path)
    try:
        first = recorder.record(_fields())
        try:
            recorder.record(_fields(evidence_sha256="55" * 32, evidence_ref="again", supersedes_id="speaker-1"))
        except ConsentRefused as exc:
            assert "supersedes_id" in str(exc) or "subject" in str(exc)
        else:
            raise AssertionError("a renewal pointed at a subject handle")
        renewed = recorder.record(
            _fields(evidence_sha256="55" * 32, evidence_ref="again", supersedes_id=first.id)
        )
        replay = recorder.record(
            _fields(evidence_sha256="55" * 32, evidence_ref="again", supersedes_id=first.id)
        )
        earlier = recorder.get(DIGEST)
        try:
            recorder.record(
                _fields(evidence_sha256="66" * 32, evidence_ref="third", supersedes_id=first.id)
            )
        except ConsentRefused as exc:
            assert "already replaced" in str(exc) or "current signature" in str(exc)
        else:
            raise AssertionError("an already replaced row was renewed again")
    finally:
        recorder.close()
    assert renewed.id == replay.id
    assert renewed.evidence_sha256 != first.evidence_sha256
    assert renewed.supersedes_id == first.id
    assert earlier is not None
    assert earlier.superseded_at == NOW
    assert earlier.superseded_by_id == renewed.id
    assert earlier.revoked_at is None
