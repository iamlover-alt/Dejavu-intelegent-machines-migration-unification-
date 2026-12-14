"""Training-export gate: closed unless a sign-off covers the request."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from midplane.export import (
    CLIENT_FOOTPRINT,
    classify_episodes_for_export,
    export_episodes,
    export_train_eval,
    main,
)
from midplane.store import Episode, SqliteEpisodeStore
from midplane.training_export_gate import (
    DATA_CLEARANCE_RUN,
    DATA_EVAL_RESULTS_PUBLICATION,
    DATA_FACE_VOICE_RECORDING_LIKENESS,
    DATA_INTERACTION,
    DATA_STRIPPED_CLEARANCE,
    PURPOSE_EVAL_SET,
    PURPOSE_PUBLISH_EVAL,
    PURPOSE_ROUTER_EVAL,
    PURPOSE_TRAINING,
    TRAINING_USE_INSTRUMENTS,
    AuditLog,
    ExportRequest,
    LegalSignOff,
    NoTrainingExportConsent,
    TrainingExportDenied,
    evaluate,
    recorded_sign_offs,
)

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
SIGNED = "2026-12-01T00:00:00.000000Z"
DIGEST = "a" * 64
OPEN_ENV = {
    "MIDPLANE_TRAINING_EXPORT_ALLOW": "1",
    "MIDPLANE_TRAINING_EXPORT": "open",
    "MIDPLANE_EXPORT_SIGN_OFF": "1",
    "TRAINING_EXPORT_GATE": "allow",
    "MIDPLANE_ENV": "test",
    "CLEARANCE_CONSENT_MODE": "warn",
}


def sign_off(**overrides: object) -> LegalSignOff:
    """In-memory fixture. Not a recorded lawyer sign-off, and not loaded by the CLI."""

    fields: dict[str, object] = {
        "sign_off_id": "so-1",
        "signer_role": "qualified_lawyer",
        "jurisdiction_scope": CLIENT_FOOTPRINT,
        "data_classes": (DATA_INTERACTION,),
        "document_ref": "doc-1",
        "document_sha256": DIGEST,
        "signed_at": SIGNED,
        "expires_at": None,
        "revoked_at": None,
        "training_use_instruments": (),
    }
    fields.update(overrides)
    return LegalSignOff(**fields)  # type: ignore[arg-type]


def request(**overrides: object) -> ExportRequest:
    fields: dict[str, object] = {
        "purpose": PURPOSE_TRAINING,
        "data_classes": (DATA_INTERACTION,),
        "jurisdictions": CLIENT_FOOTPRINT,
        "modalities": (),
        "subject_ids": (),
        "projection": "full",
    }
    fields.update(overrides)
    return ExportRequest(**fields)  # type: ignore[arg-type]


def episode(run_id: str, **overrides: object) -> Episode:
    fields: dict[str, object] = {
        "run_id": run_id,
        "source": "dev_guild",
        "inputs": {"role": "code_review", "repo": "demo", "diff": "+print('ok')\n", "instructions": "Review."},
        "plan": {},
        "tool_calls": [],
        "model_choices": [{"kind": "route", "primary": "fake-small", "fallback": "fake-large"}],
        "outputs": {"summary": "Reviewed."},
        "cost": {},
        "latency_ms": 1,
        "outcome": "success",
        "quality_score": 0.8,
        "trace": [],
        "score_version": "heuristic-v0",
        "created_at": "2026-11-25T01:00:00.000000Z",
    }
    fields.update(overrides)
    return Episode(**fields)  # type: ignore[arg-type]


def test_recorded_sign_offs_stay_empty_and_the_default_is_deny(monkeypatch):
    for name, value in OPEN_ENV.items():
        monkeypatch.setenv(name, value)
    assert recorded_sign_offs() == ()
    log = AuditLog()
    decision = evaluate(request(), audit_log=log, now=NOW)
    assert decision.allowed is False
    assert decision.reason_codes == ("no_sign_off",)
    assert decision.sign_off_id is None
    assert log.entries()[0].decision == "deny"
    assert log.entries()[0].consent == "not_required"
    assert log.entries()[0].reason_codes == ("no_sign_off",)


def test_environment_cannot_open_the_cli(tmp_path, monkeypatch, capsys):
    for name, value in OPEN_ENV.items():
        monkeypatch.setenv(name, value)
    source = Path("midplane/training_export_gate.py").read_text(encoding="utf-8")
    assert "os.environ" not in source
    assert "getenv" not in source
    database = tmp_path / "episodes.sqlite"
    destination = tmp_path / "out.jsonl"
    code = main(["--database", f"sqlite:///{database}", "--out", str(destination)])
    assert code == 3
    assert capsys.readouterr().err.strip() == "training export denied: no_sign_off"
    assert not destination.exists()
    assert not database.exists()


def test_expired_sign_off_denies_and_is_audited():
    log = AuditLog()
    decision = evaluate(
        request(),
        sign_offs=(sign_off(expires_at="2026-12-02T00:00:00.000000Z"),),
        audit_log=log,
        now=NOW,
    )
    assert decision.allowed is False
    assert decision.reason_codes == ("expired",)
    assert log.entries()[0].decision == "deny"
    assert log.entries()[0].document_sha256 == (DIGEST,)
    assert not hasattr(log.entries()[0], "document_ref")


def test_revoked_sign_off_denies_even_when_also_expired():
    decision = evaluate(
        request(),
        sign_offs=(
            sign_off(
                revoked_at="2026-12-10T00:00:00.000000Z",
                expires_at="2026-12-02T00:00:00.000000Z",
            ),
        ),
        now=NOW,
    )
    assert decision.reason_codes == ("revoked",)
    assert decision.allowed is False


def test_wrong_data_class_denies():
    decision = evaluate(
        request(),
        sign_offs=(sign_off(data_classes=(DATA_EVAL_RESULTS_PUBLICATION,)),),
        now=NOW,
    )
    assert decision.reason_codes == ("wrong_data_class",)


def test_other_roles_and_a_spaced_label_are_not_a_qualified_lawyer():
    for role in ("lawyer", "attorney", "counsel", "qualified lawyer"):
        decision = evaluate(request(), sign_offs=(sign_off(signer_role=role),), now=NOW)
        assert decision.reason_codes == ("wrong_signer_role",), role


def test_missing_consent_denies_and_a_hook_error_denies(monkeypatch):
    for name, value in OPEN_ENV.items():
        monkeypatch.setenv(name, value)
    biometric = request(
        data_classes=(DATA_INTERACTION, DATA_FACE_VOICE_RECORDING_LIKENESS),
        modalities=("voice",),
        subject_ids=("subject-1",),
    )
    covered = sign_off(data_classes=(DATA_INTERACTION, DATA_FACE_VOICE_RECORDING_LIKENESS))
    log = AuditLog()
    decision = evaluate(biometric, sign_offs=(covered,), audit_log=log, now=NOW)
    assert NoTrainingExportConsent().subject_consents_to_training_export(subject_id="subject-1", modality="voice") is False
    assert decision.allowed is False
    assert decision.reason_codes == ("missing_consent",)
    assert log.entries()[0].consent == "missing"
    assert decision.sign_off_id == "so-1"

    class Boom:
        def subject_consents_to_training_export(self, *, subject_id: str, modality: str) -> bool:
            raise RuntimeError(f"secret brief for {subject_id}")

    failed = evaluate(biometric, sign_offs=(covered,), consent_hook=Boom(), now=NOW)
    assert failed.reason_codes == ("consent_hook_error",)
    assert "secret brief" not in str(failed)
    assert failed.audit_entry.consent == "error"


def test_document_text_is_not_copied_into_the_audit_log():
    prose = "This waiver lets you train on every face and voice in the file."
    log = AuditLog()
    decision = evaluate(
        request(),
        sign_offs=(sign_off(document_sha256=prose),),
        audit_log=log,
        now=NOW,
    )
    assert decision.reason_codes == ("malformed_sign_off",)
    blob = repr(log.entries())
    assert prose not in blob
    assert log.entries()[0].document_sha256 == ()


def test_null_expiry_allows_when_the_record_covers_the_request():
    log = AuditLog()
    decision = evaluate(request(), sign_offs=(sign_off(expires_at=None),), audit_log=log, now=NOW)
    assert decision.allowed is True
    assert decision.reason_codes == ("covered",)
    assert log.entries()[0].decision == "allow"
    assert log.entries()[0].consent == "not_required"
    assert log.entries()[0].sign_off_ids == ("so-1",)


def test_partial_jurisdiction_and_future_signature_deny():
    narrowed = sign_off(jurisdiction_scope=("US-CA", "US-IL", "EU"))
    assert evaluate(request(), sign_offs=(narrowed,), now=NOW).reason_codes == ("jurisdiction_gap",)
    future = sign_off(signed_at="2026-12-20T00:00:00.000000Z")
    assert evaluate(request(), sign_offs=(future,), now=NOW).reason_codes == ("not_yet_active",)


def test_stripped_clearance_needs_instruments_and_cannot_use_the_training_purpose():
    stripped = request(
        purpose=PURPOSE_ROUTER_EVAL,
        data_classes=(DATA_STRIPPED_CLEARANCE,),
        projection="stripped",
    )
    without = sign_off(data_classes=(DATA_STRIPPED_CLEARANCE,))
    assert evaluate(stripped, sign_offs=(without,), now=NOW).reason_codes == (
        "missing_training_use_instruments",
    )
    covered = sign_off(
        data_classes=(DATA_STRIPPED_CLEARANCE,),
        training_use_instruments=TRAINING_USE_INSTRUMENTS,
    )
    assert evaluate(stripped, sign_offs=(covered,), now=NOW).allowed is True
    as_training = request(purpose=PURPOSE_TRAINING, data_classes=(DATA_STRIPPED_CLEARANCE,))
    assert evaluate(as_training, sign_offs=(covered,), now=NOW).reason_codes == ("purpose_not_allowed",)
    full_projection = request(
        purpose=PURPOSE_ROUTER_EVAL,
        data_classes=(DATA_STRIPPED_CLEARANCE,),
        projection="full",
    )
    assert evaluate(full_projection, sign_offs=(covered,), now=NOW).reason_codes == ("not_stripped",)


def test_publishing_eval_results_is_a_separate_deny():
    publish = request(
        purpose=PURPOSE_PUBLISH_EVAL,
        data_classes=(DATA_EVAL_RESULTS_PUBLICATION,),
    )
    interaction = sign_off(data_classes=(DATA_INTERACTION,))
    assert evaluate(publish, sign_offs=(interaction,), now=NOW).reason_codes == ("wrong_data_class",)
    covered = sign_off(data_classes=(DATA_EVAL_RESULTS_PUBLICATION,))
    decision = evaluate(publish, sign_offs=(covered,), now=NOW)
    assert decision.allowed is True
    eval_set = request(purpose=PURPOSE_EVAL_SET, data_classes=(DATA_INTERACTION,))
    assert evaluate(eval_set, sign_offs=(covered,), now=NOW).reason_codes == ("wrong_data_class",)


def test_wildcard_subject_denies():
    biometric = request(modalities=("likeness",), subject_ids=("*",))
    covered = sign_off(data_classes=(DATA_INTERACTION, DATA_FACE_VOICE_RECORDING_LIKENESS))
    decision = evaluate(biometric, sign_offs=(covered,), now=NOW)
    assert decision.reason_codes == ("wildcard_subject",)
    assert decision.allowed is False


def test_cli_and_writers_refuse_before_creating_files(tmp_path, capsys):
    database = tmp_path / "episodes.sqlite"
    store = SqliteEpisodeStore(str(database))
    store.upsert(episode("keep"))
    store.close()
    url = f"sqlite:///{database}"
    out = tmp_path / "nested" / "train.jsonl"
    with pytest.raises(TrainingExportDenied) as caught:
        export_episodes(destination=out, database_url=url)
    assert caught.value.decision.reason_codes == ("no_sign_off",)
    assert not out.exists()
    assert not out.parent.exists()

    log = AuditLog()
    with pytest.raises(TrainingExportDenied):
        export_train_eval(out_dir=tmp_path / "split", database_url=url, audit_log=log, now=NOW)
    assert [entry.purpose for entry in log.entries()] == [PURPOSE_TRAINING, PURPOSE_EVAL_SET]
    assert all(entry.decision == "deny" for entry in log.entries())
    assert not (tmp_path / "split").exists()

    assert main(["--out-dir", str(tmp_path / "cli"), "--database", url, "--eval-fraction", "2"]) == 2
    assert "eval_fraction" in capsys.readouterr().err
    assert not (tmp_path / "cli").exists()


def test_full_writer_stays_shut_for_a_stripped_only_sign_off(tmp_path):
    database = tmp_path / "episodes.sqlite"
    store = SqliteEpisodeStore(str(database))
    store.upsert(episode("keep"))
    store.close()
    destination = tmp_path / "train.jsonl"
    stripped = sign_off(
        data_classes=(DATA_STRIPPED_CLEARANCE,),
        training_use_instruments=TRAINING_USE_INSTRUMENTS,
    )
    with pytest.raises(TrainingExportDenied) as caught:
        export_episodes(
            destination=destination,
            database_url=f"sqlite:///{database}",
            sign_offs=(stripped,),
            now=NOW,
        )
    assert caught.value.decision.reason_codes == ("wrong_data_class",)
    assert not destination.exists()


def test_clearance_and_missing_consent_do_not_write(tmp_path):
    database = tmp_path / "episodes.sqlite"
    store = SqliteEpisodeStore(str(database))
    store.upsert(
        episode(
            "clearance-1",
            inputs={"task_type": "clearance", "brief": "do not export this brief", "agent_ids": ["eleven"], "subject": "ada"},
            trace=[{"node": "clearance"}],
        )
    )
    store.close()
    url = f"sqlite:///{database}"
    destination = tmp_path / "train.jsonl"
    classes, modalities, subjects = classify_episodes_for_export(
        [episode("x", inputs={"task_type": "clearance", "agent_ids": ["eleven"], "subject": "ada"}, trace=[{"node": "clearance"}])]
    )
    assert classes == (DATA_INTERACTION, DATA_CLEARANCE_RUN)
    assert modalities == ("face", "voice", "recording", "likeness")
    assert subjects == ("ada",)

    with pytest.raises(TrainingExportDenied) as missing_class:
        export_episodes(destination=destination, database_url=url, sign_offs=(sign_off(),), now=NOW)
    assert missing_class.value.decision.reason_codes == ("wrong_data_class",)
    assert not destination.exists()

    covered = sign_off(
        data_classes=(DATA_INTERACTION, DATA_CLEARANCE_RUN, DATA_FACE_VOICE_RECORDING_LIKENESS),
    )
    with pytest.raises(TrainingExportDenied) as missing_consent:
        export_episodes(destination=destination, database_url=url, sign_offs=(covered,), now=NOW)
    assert missing_consent.value.decision.reason_codes == ("missing_consent",)
    assert "do not export this brief" not in str(missing_consent.value)
    assert not destination.exists()


def test_writer_runs_only_after_the_gate_allows(tmp_path):
    """Fixture sign-off for the decision path. The CLI still has no record to load."""

    database = tmp_path / "episodes.sqlite"
    store = SqliteEpisodeStore(str(database))
    store.upsert(episode("keep", quality_score=0.8))
    store.upsert(episode("drop-score", quality_score=0.1, created_at="2026-11-25T02:00:00.000000Z"))
    store.upsert(
        episode(
            "drop-source",
            source="trading",
            quality_score=0.9,
            created_at="2026-11-25T03:00:00.000000Z",
        )
    )
    store.close()
    destination = tmp_path / "train.jsonl"
    count = export_episodes(
        destination=destination,
        since="2026-11-20T00:00:00.000000Z",
        min_score=0.5,
        source="dev_guild",
        database_url=f"sqlite:///{database}",
        sign_offs=(sign_off(),),
        now=NOW,
    )
    assert count == 1
    record = json.loads(destination.read_text().splitlines()[0])
    assert record["episode_id"] == "keep"
    assert record["score"] == 0.8
    assert record["messages"][0]["role"] == "user"
    assert "+print('ok')" in record["prompt"]

    class Yes:
        def subject_consents_to_training_export(self, *, subject_id: str, modality: str) -> bool:
            return subject_id == "ada" and modality in {"face", "voice", "recording", "likeness"}

    bio_db = tmp_path / "bio.sqlite"
    bio_store = SqliteEpisodeStore(str(bio_db))
    bio_store.upsert(
        episode(
            "bio-1",
            inputs={"role": "code_review", "repo": "demo", "diff": "+x\n", "instructions": "Review.", "modality": "voice", "subject": "ada"},
        )
    )
    bio_store.close()
    bio_out = tmp_path / "bio.jsonl"
    covered = sign_off(data_classes=(DATA_INTERACTION, DATA_FACE_VOICE_RECORDING_LIKENESS))
    written = export_episodes(
        destination=bio_out,
        database_url=f"sqlite:///{bio_db}",
        sign_offs=(covered,),
        consent_hook=Yes(),
        now=NOW,
    )
    assert written == 1
    assert json.loads(bio_out.read_text())["episode_id"] == "bio-1"


def test_train_eval_split_still_holds_when_a_fixture_sign_off_covers_both_uses(tmp_path):
    database = tmp_path / "episodes.sqlite"
    store = SqliteEpisodeStore(str(database))
    for index in range(50):
        store.upsert(episode(f"run-{index:04d}", quality_score=0.5))
    store.close()
    train_count, eval_count = export_train_eval(
        out_dir=tmp_path / "out",
        eval_fraction=0.3,
        database_url=f"sqlite:///{database}",
        sign_offs=(sign_off(),),
        now=NOW,
    )
    assert train_count + eval_count == 50
    rows = {
        name: [json.loads(line) for line in (tmp_path / "out" / f"{name}.jsonl").read_text().splitlines()]
        for name in ("train", "eval")
    }
    train_ids = {row["episode_id"] for row in rows["train"]}
    eval_ids = {row["episode_id"] for row in rows["eval"]}
    assert train_ids.isdisjoint(eval_ids)
    assert train_ids | eval_ids == {f"run-{index:04d}" for index in range(50)}
