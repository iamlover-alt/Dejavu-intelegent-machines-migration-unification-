"""Episode curation and human-acceptance policy v0."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from midplane.curation import (
    CurationDecision,
    CurationPolicy,
    CurationPolicyError,
    EpisodeCurationCandidate,
    SourceCurationRule,
    evaluate_curation_eligibility,
    is_curation_enabled,
    load_curation_policy,
)

ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "config" / "curation_policy.yaml"
SPEC_PATH = ROOT / "docs" / "architecture" / "episode-curation-policy-v0.md"
MODULE_PATH = ROOT / "midplane" / "curation.py"
AWARE = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
SCORE_VERSION = "heuristic-v0"
POLICY_VERSION = "curation-policy-v0"


def _source_rule(**overrides) -> dict:
    rule = {
        "mode": "human_required",
        "min_quality_score": None,
        "borderline_min_quality_score": None,
        "allowed_score_versions": [],
    }
    rule.update(overrides)
    return rule


def policy_document(**overrides) -> dict:
    document = {
        "schema_version": "curation-policy/v0",
        "policy_version": POLICY_VERSION,
        "default_mode": "human_required",
        "fail_closed": True,
        "require_legal_signoff": True,
        "require_redaction_passed": True,
        "always_require_human_data_classes": ["face", "voice", "recording", "likeness"],
        "always_require_human_sources": ["trading", "clearance"],
        "allowed_score_versions": [],
        "reviewer_allowlist": [],
        "sources": {
            "dev_guild": _source_rule(),
            "app": _source_rule(),
            "trading": _source_rule(),
            "clearance": _source_rule(),
        },
    }
    document.update(overrides)
    return document


def confirmed_quality_policy(*, mode: str = "quality_bar") -> CurationPolicy:
    document = policy_document(default_mode=mode, allowed_score_versions=[SCORE_VERSION])
    for source in document["sources"].values():
        source["mode"] = mode
        source["min_quality_score"] = 0.8
        source["borderline_min_quality_score"] = 0.6
        source["allowed_score_versions"] = [SCORE_VERSION]
    return CurationPolicy.model_validate(document)


def candidate(**overrides) -> EpisodeCurationCandidate:
    payload = {
        "episode_id": "ep-1",
        "run_id": "run-1",
        "source": "dev_guild",
        "quality_score": 0.9,
        "score_version": SCORE_VERSION,
        "data_classes": (),
        "consent_recorded": False,
        "legal_signoff_confirmed": True,
        "redaction_passed": True,
    }
    payload.update(overrides)
    return EpisodeCurationCandidate.model_validate(payload)


def decision(**overrides) -> CurationDecision:
    payload = {
        "decision_id": "dec-1",
        "episode_id": "ep-1",
        "run_id": "run-1",
        "decision": "accept",
        "reviewer_id": "reviewer-1",
        "reason": "meets the bar",
        "score_version": SCORE_VERSION,
        "policy_version": POLICY_VERSION,
        "decided_at": AWARE,
    }
    payload.update(overrides)
    return CurationDecision.model_validate(payload)


def verdict(cand=None, decisions=(), policy=None, enabled=True):
    return evaluate_curation_eligibility(
        cand if cand is not None else candidate(),
        decisions,
        policy if policy is not None else load_curation_policy(),
        enabled=enabled,
    )


def test_feature_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("MIDPLANE_EPISODE_CURATION", raising=False)
    assert is_curation_enabled() is False
    monkeypatch.setenv("MIDPLANE_EPISODE_CURATION", "")
    assert is_curation_enabled() is False
    monkeypatch.setenv("MIDPLANE_EPISODE_CURATION", "off")
    assert is_curation_enabled() is False
    monkeypatch.setenv("MIDPLANE_EPISODE_CURATION", "false")
    assert is_curation_enabled() is False
    monkeypatch.setenv("MIDPLANE_EPISODE_CURATION", " TRUE ")
    assert is_curation_enabled() is True
    monkeypatch.setenv("MIDPLANE_EPISODE_CURATION", "1")
    assert is_curation_enabled() is True
    monkeypatch.setenv("MIDPLANE_EPISODE_CURATION", "yes")
    assert is_curation_enabled() is True
    monkeypatch.setenv("MIDPLANE_EPISODE_CURATION", "on")
    assert is_curation_enabled() is True


def test_checked_in_policy_loads_fail_closed_defaults():
    policy = load_curation_policy()
    assert policy.policy_version == "curation-policy-v0"
    assert policy.default_mode == "human_required"
    assert policy.require_legal_signoff is True
    assert policy.require_redaction_passed is True
    assert policy.fail_closed is True
    assert set(policy.always_require_human_data_classes) == {
        "face",
        "voice",
        "recording",
        "likeness",
    }
    assert set(policy.sources) == {"dev_guild", "app", "trading", "clearance"}
    for source in policy.sources.values():
        assert source.mode == "human_required"
        assert source.min_quality_score is None
        assert source.borderline_min_quality_score is None
        assert source.allowed_score_versions == ()
    loaded = yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8"))
    assert loaded["default_mode"] == "human_required"
    assert loaded["require_legal_signoff"] is True
    for source in loaded["sources"].values():
        assert source["min_quality_score"] is None


def test_spec_doc_exists_and_references_open_question_14():
    spec = SPEC_PATH.read_text(encoding="utf-8")
    assert SPEC_PATH.is_file()
    assert "Open Question #14" in spec
    assert "docs/architecture/mid-plane.md" in spec
    assert "human_required" in spec
    assert "quality_bar" in spec
    assert "hybrid" in spec
    assert "necessary but never sufficient" in spec
    assert "MIDPLANE_EPISODE_CURATION" in spec
    assert "Open decisions for William" in spec
    assert "pull request #31" in spec
    assert "pull request #37" in spec
    assert "pull request #20" in spec
    assert "pull request #32" in spec
    assert "CurationDecision" in spec


def test_flag_off_always_fail_closed(monkeypatch):
    monkeypatch.delenv("MIDPLANE_EPISODE_CURATION", raising=False)
    result = evaluate_curation_eligibility(
        candidate(),
        [decision()],
        load_curation_policy(),
    )
    assert result.eligible is False
    assert result.reasons == ("feature_flag_disabled",)
    forced_off = verdict(decisions=[decision()], enabled=False)
    assert forced_off.eligible is False
    assert "feature_flag_disabled" in forced_off.reasons


def test_human_required_accept_is_eligible_when_composing_gates_pass():
    result = verdict(decisions=[decision()])
    assert result.eligible is True
    assert result.effective_mode == "human_required"
    assert result.reasons == ()
    assert result.applied_decision_id == "dec-1"
    assert result.policy_version == POLICY_VERSION


@pytest.mark.parametrize(
    "kind, reason",
    [("reject", "human_rejected"), ("hold", "human_hold")],
)
def test_human_required_reject_and_hold_block(kind, reason):
    result = verdict(decisions=[decision(decision=kind, decision_id=f"dec-{kind}")])
    assert result.eligible is False
    assert reason in result.reasons


def test_human_required_missing_decision_fails_closed():
    result = verdict(decisions=())
    assert result.eligible is False
    assert "human_accept_missing" in result.reasons
    assert result.applied_decision_id is None


def test_stale_score_version_invalidates_prior_acceptance():
    stale = decision(score_version="stub-v0")
    result = verdict(decisions=[stale])
    assert result.eligible is False
    assert "human_accept_missing" in result.reasons
    assert result.applied_decision_id is None


def test_stale_policy_version_invalidates_prior_acceptance():
    stale = decision(policy_version="curation-policy-v-old")
    result = verdict(decisions=[stale])
    assert result.eligible is False
    assert "human_accept_missing" in result.reasons


def test_newer_hold_or_reject_revokes_accept():
    accepted = decision(decision_id="dec-accept", decided_at=AWARE)
    held = decision(
        decision_id="dec-hold",
        decision="hold",
        decided_at=AWARE + timedelta(minutes=1),
        reason="needs another look",
    )
    rejected = decision(
        decision_id="dec-reject",
        decision="reject",
        decided_at=AWARE + timedelta(minutes=2),
        reason="not for training",
    )
    held_result = verdict(decisions=[accepted, held])
    assert held_result.eligible is False
    assert "human_hold" in held_result.reasons
    assert held_result.applied_decision_id == "dec-hold"
    rejected_result = verdict(decisions=[accepted, held, rejected])
    assert rejected_result.eligible is False
    assert "human_rejected" in rejected_result.reasons
    assert rejected_result.applied_decision_id == "dec-reject"


def test_later_accept_after_hold_can_restore_eligibility():
    held = decision(decision_id="dec-hold", decision="hold", decided_at=AWARE)
    accepted = decision(
        decision_id="dec-accept-2",
        decided_at=AWARE + timedelta(minutes=5),
    )
    result = verdict(decisions=[held, accepted])
    assert result.eligible is True
    assert result.applied_decision_id == "dec-accept-2"


def test_quality_bar_and_hybrid_fail_closed_on_unconfirmed_thresholds():
    for mode in ("quality_bar", "hybrid"):
        document = policy_document(default_mode=mode)
        for source in document["sources"].values():
            source["mode"] = mode
        policy = CurationPolicy.model_validate(document)
        result = verdict(policy=policy)
        assert result.eligible is False
        assert "unconfirmed_quality_threshold" in result.reasons


def test_quality_bar_passes_on_explicit_fixture_threshold_for_non_sensitive():
    policy = confirmed_quality_policy(mode="quality_bar")
    result = verdict(policy=policy, decisions=())
    assert result.eligible is True
    assert result.effective_mode == "quality_bar"
    below = verdict(cand=candidate(quality_score=0.5), policy=policy)
    assert below.eligible is False
    assert "quality_below_threshold" in below.reasons


def test_hybrid_auto_eligible_above_high_threshold_and_reviews_borderline():
    policy = confirmed_quality_policy(mode="hybrid")
    high = verdict(cand=candidate(quality_score=0.85), policy=policy)
    assert high.eligible is True
    borderline = verdict(cand=candidate(quality_score=0.7), policy=policy)
    assert borderline.eligible is False
    assert "human_accept_missing" in borderline.reasons
    accepted_borderline = verdict(
        cand=candidate(quality_score=0.7),
        policy=policy,
        decisions=[decision()],
    )
    assert accepted_borderline.eligible is True
    low = verdict(cand=candidate(quality_score=0.4), policy=policy)
    assert low.eligible is False
    assert "quality_below_threshold" in low.reasons


def test_hybrid_high_risk_source_still_requires_human_accept():
    policy = confirmed_quality_policy(mode="hybrid")
    result = verdict(cand=candidate(source="trading", quality_score=0.99), policy=policy)
    assert result.eligible is False
    assert "human_accept_missing" in result.reasons
    accepted = verdict(
        cand=candidate(source="clearance", quality_score=0.99),
        policy=policy,
        decisions=[decision()],
    )
    assert accepted.eligible is True


@pytest.mark.parametrize("kind", ["reject", "hold"])
def test_explicit_human_reject_or_hold_blocks_quality_bar_and_hybrid(kind):
    for mode in ("quality_bar", "hybrid"):
        policy = confirmed_quality_policy(mode=mode)
        result = verdict(
            policy=policy,
            decisions=[decision(decision=kind, decision_id=f"dec-{kind}")],
        )
        assert result.eligible is False
        assert ("human_rejected" if kind == "reject" else "human_hold") in result.reasons


def test_quality_bar_fails_closed_when_score_or_version_unusable():
    policy = confirmed_quality_policy(mode="quality_bar")
    missing_score = verdict(cand=candidate(quality_score=None), policy=policy)
    assert missing_score.eligible is False
    assert "quality_score_missing" in missing_score.reasons
    wrong_version = verdict(cand=candidate(score_version="rubric-v1"), policy=policy)
    assert wrong_version.eligible is False
    assert "score_version_not_allowed" in wrong_version.reasons


@pytest.mark.parametrize("data_class", ["face", "voice", "recording", "likeness"])
def test_sensitive_classes_blocked_without_consent_or_human_accept(data_class):
    policy = confirmed_quality_policy(mode="quality_bar")
    no_consent = verdict(
        cand=candidate(data_classes=(data_class,), consent_recorded=False),
        policy=policy,
        decisions=[decision()],
    )
    assert no_consent.eligible is False
    assert "consent_not_recorded" in no_consent.reasons
    no_accept = verdict(
        cand=candidate(data_classes=(data_class,), consent_recorded=True),
        policy=policy,
        decisions=(),
    )
    assert no_accept.eligible is False
    assert "human_accept_missing" in no_accept.reasons
    both = verdict(
        cand=candidate(data_classes=(data_class,), consent_recorded=True),
        policy=policy,
        decisions=[decision()],
    )
    assert both.eligible is True


def test_missing_legal_signoff_or_redaction_always_fails_closed():
    accepted = [decision()]
    no_legal = verdict(cand=candidate(legal_signoff_confirmed=False), decisions=accepted)
    assert no_legal.eligible is False
    assert "legal_signoff_missing" in no_legal.reasons
    no_redaction = verdict(cand=candidate(redaction_passed=False), decisions=accepted)
    assert no_redaction.eligible is False
    assert "redaction_not_verified" in no_redaction.reasons
    defaults = EpisodeCurationCandidate(
        episode_id="ep-1",
        run_id="run-1",
        source="dev_guild",
        quality_score=0.9,
        score_version=SCORE_VERSION,
    )
    assert defaults.consent_recorded is False
    assert defaults.legal_signoff_confirmed is False
    assert defaults.redaction_passed is False
    default_result = verdict(cand=defaults, decisions=accepted)
    assert default_result.eligible is False
    assert "legal_signoff_missing" in default_result.reasons
    assert "redaction_not_verified" in default_result.reasons


def test_decision_schema_rejects_empty_reviewer_reason_and_naive_timestamp():
    with pytest.raises(ValidationError):
        decision(reviewer_id="")
    with pytest.raises(ValidationError):
        decision(reason="  ")
    with pytest.raises(ValidationError):
        decision(decided_at=datetime(2026, 12, 22, 12, 0))


def test_models_forbid_extra_fields_and_are_frozen():
    with pytest.raises(ValidationError):
        CurationDecision.model_validate({**decision().model_dump(), "extra": True})
    record = decision()
    with pytest.raises(ValidationError):
        record.reason = "changed"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        SourceCurationRule.model_validate({"mode": "human_required", "unknown": 1})


def test_policy_loader_rejects_weakened_fail_closed_flags(tmp_path):
    path = tmp_path / "bad.yaml"
    document = policy_document(require_legal_signoff=False)
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(CurationPolicyError):
        load_curation_policy(path)


def test_unknown_source_fails_closed():
    result = verdict(cand=candidate(source="unknown"), decisions=[decision()])
    assert result.eligible is False
    assert "unknown_source" in result.reasons


def test_curation_module_never_imports_export_or_trading():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    forbidden = {
        name
        for name in imported
        if name == "midplane.export"
        or name == "midplane.trading"
        or name.startswith("midplane.export.")
        or name.startswith("midplane.trading.")
    }
    assert forbidden == set()
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "import midplane.export" not in source
    assert "import midplane.trading" not in source
    assert "from midplane.export" not in source
    assert "from midplane.trading" not in source
    assert "from midplane import export" not in source
    assert "from midplane import trading" not in source
