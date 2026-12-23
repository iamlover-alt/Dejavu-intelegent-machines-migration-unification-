"""Retention dry-run planning and pre-export redaction v0."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from midplane.retention_redaction import (
    CLEARANCE_ALLOWLIST,
    PLACEHOLDER,
    EpisodeRedactor,
    RetentionPolicyError,
    load_retention_policy,
    parse_retention_policy,
    plan_retention,
    retention_redaction_enabled_from_env,
    sha256_canonical,
    strip_episode_for_export,
)
from midplane.store import Episode

POLICY_PATH = Path(__file__).resolve().parents[1] / "config" / "retention_policy.yaml"
SPEC_PATH = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "architecture"
    / "episode-retention-redaction-v0.md"
)

SECRET_EMAIL = "owner@example.com"
SECRET_PHONE = "415-555-0100"
SECRET_SSN = "123-45-6789"
SECRET_API_KEY = "sk-live-abcdefghijklmnopqrstuvwxyz"
SECRET_BEARER = "Bearer tok_live_secret_value_123"
SECRET_COOKIE = "Cookie: session=abc123secret"
SECRET_PRIVATE_KEY = (
    "-----BEGIN PRIVATE KEY-----\nMIIBVgIBADANBgkqhkiG9w0BAQEFAASCATAwgg\n-----END PRIVATE KEY-----"
)
SECRET_SESSION = "session_token=sess_live_abcdef"


def _windows(*, keep=PLACEHOLDER, archive=PLACEHOLDER, purge=PLACEHOLDER) -> dict:
    return {
        "keep_days": keep,
        "archive_after_days": archive,
        "purge_after_days": purge,
    }


def _source_block(**overrides) -> dict:
    block = {"checkpoint": _windows(), "episode": _windows()}
    block.update(overrides)
    return block


def policy_document(**overrides) -> dict:
    document = {
        "schema_version": "retention-policy/v0",
        "policy_version": "retention-redaction-v0",
        "dry_run": True,
        "fail_closed": True,
        "sources": {
            "dev_guild": _source_block(),
            "trading": _source_block(),
            "app": _source_block(),
            "clearance": _source_block(),
        },
        "redaction": {
            "fail_closed": True,
            "clearance_allowlist": list(CLEARANCE_ALLOWLIST),
            "consent_desks": [
                "cleanup",
                "deepswap",
                "did",
                "eleven",
                "kling",
                "otter",
                "runway",
                "sadtalker",
            ],
            "biometric_terms": [
                "biometric",
                "face",
                "faces",
                "likeness",
                "recording",
                "recordings",
                "voice",
                "voices",
            ],
        },
    }
    document.update(overrides)
    return document


def confirmed_policy() -> object:
    document = policy_document()
    for source in document["sources"].values():
        source["checkpoint"] = _windows(keep=7, archive=14, purge=30)
        source["episode"] = _windows(keep=90, archive=180, purge=365)
    return parse_retention_policy(document)


def guild_episode(**overrides) -> dict:
    episode = {
        "run_id": "run-guild-1",
        "source": "dev_guild",
        "inputs": {"role": "code_review", "instructions": "Review the change."},
        "plan": {"steps": ["code_review"]},
        "tool_calls": [],
        "model_choices": [],
        "outputs": {"summary": "Looks fine."},
        "cost": {"total_usd": 0.0},
        "latency_ms": 12,
        "outcome": "success",
        "quality_score": 0.5,
        "score_version": "stub-v0",
        "trace": [],
        "created_at": "2026-01-01T00:00:00.000000Z",
    }
    episode.update(overrides)
    return episode


def clearance_episode(**overrides) -> dict:
    digest = "a" * 64
    episode = {
        "run_id": "run-clearance-1",
        "source": "dev_guild",
        "inputs": {
            "role": "clearance",
            "brief": "Write a one-page note for the owner.",
            "agent_ids": ["perplexity", "napkin"],
            "instructions": "Write a one-page note for the owner.",
        },
        "plan": {"steps": ["clearance"], "agent": "clearance", "prompt_ref": "clearance"},
        "tool_calls": [],
        "model_choices": [],
        "outputs": {
            "state_owner": "clearance",
            "proposed_state": "not_executed",
            "gate_status": "not_enforced",
            "consent_mode": "block",
            "steps": [
                {
                    "agent_id": "perplexity",
                    "title": "research",
                    "handoff_digest": digest,
                    "proposed_state": "not_executed",
                    "needs_consent": False,
                    "handoff": "raw handoff text must not leave",
                }
            ],
            "files": [{"path": "note.md", "content_digest": "b" * 64}],
            "approval_outcomes": [
                {
                    "kind": "publish",
                    "status": "approved",
                    "decision": "approve",
                    "approver": {
                        "role": "owner",
                        "name": "Pat Owner",
                        "email": "pat.owner@example.com",
                        "id": "user-123",
                    },
                }
            ],
        },
        "cost": {"total_usd": 0.0},
        "latency_ms": 20,
        "outcome": "not_executed",
        "quality_score": 0.0,
        "score_version": "stub-v0",
        "trace": [{"node": "clearance", "agent_id": "perplexity", "handoff_digest": digest}],
        "created_at": "2026-01-01T00:00:00.000000Z",
        "approval_outcomes": [
            {
                "kind": "publish",
                "status": "approved",
                "decision": "approve",
                "approver": {
                    "role": "owner",
                    "name": "Pat Owner",
                    "email": "pat.owner@example.com",
                    "id": "user-123",
                },
            }
        ],
    }
    episode.update(overrides)
    return episode


def test_feature_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("MIDPLANE_RETENTION_REDACTION", raising=False)
    assert retention_redaction_enabled_from_env() is False
    assert retention_redaction_enabled_from_env({}) is False
    assert retention_redaction_enabled_from_env({"MIDPLANE_RETENTION_REDACTION": ""}) is False
    assert retention_redaction_enabled_from_env({"MIDPLANE_RETENTION_REDACTION": "off"}) is False
    assert retention_redaction_enabled_from_env({"MIDPLANE_RETENTION_REDACTION": "false"}) is False
    assert retention_redaction_enabled_from_env({"MIDPLANE_RETENTION_REDACTION": " TRUE "}) is True
    assert retention_redaction_enabled_from_env({"MIDPLANE_RETENTION_REDACTION": "1"}) is True
    assert retention_redaction_enabled_from_env({"MIDPLANE_RETENTION_REDACTION": "yes"}) is True
    assert retention_redaction_enabled_from_env({"MIDPLANE_RETENTION_REDACTION": "on"}) is True


def test_checked_in_policy_loads_and_keeps_placeholder_windows():
    policy = load_retention_policy()
    assert policy.schema_version == "retention-policy/v0"
    assert policy.policy_version == "retention-redaction-v0"
    assert policy.dry_run is True
    assert policy.fail_closed is True
    assert set(policy.sources) == {"dev_guild", "trading", "app", "clearance"}
    for source in policy.sources.values():
        assert source.checkpoint.keep_days == PLACEHOLDER
        assert source.episode.purge_after_days == PLACEHOLDER
        assert source.checkpoint.confirmed is False
        assert source.episode.confirmed is False
    assert policy.redaction.fail_closed is True
    assert policy.redaction.clearance_allowlist == CLEARANCE_ALLOWLIST
    assert {"sadtalker", "kling", "runway"} <= policy.redaction.consent_desks


def test_policy_file_and_spec_use_placeholder_and_default_off_flag():
    text = POLICY_PATH.read_text(encoding="utf-8")
    spec = SPEC_PATH.read_text(encoding="utf-8")
    loaded = yaml.safe_load(text)
    assert loaded["dry_run"] is True
    assert "PLACEHOLDER" in text
    assert "MIDPLANE_RETENTION_REDACTION" in spec
    assert "defaults off" in spec
    assert "Open questions for William" in spec
    assert spec.count("\n1. ") >= 1
    assert "does not enable training exports" in spec
    assert "legal sign-off gate" in spec


@pytest.mark.parametrize(
    "mutator, match",
    [
        (lambda doc: doc.update({"extra": True}), "unknown retention policy fields"),
        (lambda doc: doc.update({"schema_version": "retention-policy/v1"}), "schema_version"),
        (lambda doc: doc.update({"dry_run": False}), "dry_run must be true"),
        (lambda doc: doc.update({"fail_closed": False}), "fail_closed must be true"),
        (lambda doc: doc["sources"].pop("clearance"), "sources missing"),
        (lambda doc: doc["sources"].update({"other": _source_block()}), "unknown retention sources"),
        (
            lambda doc: doc["sources"]["app"]["episode"].update({"keep_days": 1.5}),
            "keep_days",
        ),
        (
            lambda doc: doc["sources"]["app"]["episode"].update({"keep_days": True}),
            "keep_days",
        ),
        (
            lambda doc: doc["sources"]["trading"]["checkpoint"].update({"purge_after_days": "30"}),
            "purge_after_days",
        ),
        (
            lambda doc: doc["redaction"].update({"fail_closed": False}),
            "redaction fail_closed",
        ),
        (
            lambda doc: doc["redaction"].update({"clearance_allowlist": ["run_id"]}),
            "clearance_allowlist",
        ),
        (
            lambda doc: doc["redaction"].update({"consent_desks": ["sadtalker"]}),
            "consent_desks",
        ),
    ],
)
def test_policy_schema_validation_rejects_invalid_documents(mutator, match):
    document = policy_document()
    mutator(document)
    with pytest.raises(RetentionPolicyError, match=match):
        parse_retention_policy(document)


def test_placeholder_windows_keep_every_non_held_record():
    policy = load_retention_policy()
    records = [
        {
            "kind": "checkpoint",
            "thread_id": "thread-1",
            "source": "dev_guild",
            "created_at": "2020-01-01T00:00:00.000000Z",
        },
        {
            "kind": "episode",
            "run_id": "run-1",
            "source": "trading",
            "created_at": "2020-01-01T00:00:00.000000Z",
        },
        {
            "kind": "episode",
            "run_id": "run-2",
            "source": "app",
            "created_at": "2020-01-01T00:00:00.000000Z",
            "legal_hold": True,
        },
        {
            "kind": "episode",
            "run_id": "run-3",
            "source": "dev_guild",
            "role": "clearance",
            "created_at": "2020-01-01T00:00:00.000000Z",
        },
    ]
    plan = plan_retention(records, policy=policy, now="2026-12-21T00:00:00.000000Z")
    assert plan.dry_run is True
    assert [item["thread_id"] for item in plan.keep if item["kind"] == "checkpoint"] == ["thread-1"]
    assert {item["run_id"] for item in plan.keep if item.get("run_id")} == {"run-1", "run-3"}
    assert plan.archive_eligible == ()
    assert plan.purge_eligible == ()
    assert [item["run_id"] for item in plan.legal_hold] == ["run-2"]
    assert all(item["reason"] == "window_unconfirmed" for item in plan.keep)
    assert plan.legal_hold[0]["reason"] == "legal_hold"


def test_confirmed_windows_classify_checkpoint_and_episode_separately():
    policy = confirmed_policy()
    now = "2026-12-21T00:00:00.000000Z"
    records = [
        {
            "kind": "checkpoint",
            "thread_id": "thread-keep",
            "source": "dev_guild",
            "created_at": "2026-12-20T00:00:00.000000Z",
        },
        {
            "kind": "checkpoint",
            "thread_id": "thread-archive",
            "source": "dev_guild",
            "created_at": "2026-12-01T00:00:00.000000Z",
        },
        {
            "kind": "checkpoint",
            "thread_id": "thread-purge",
            "source": "dev_guild",
            "created_at": "2026-10-01T00:00:00.000000Z",
        },
        {
            "kind": "episode",
            "run_id": "run-keep",
            "source": "dev_guild",
            "created_at": "2026-12-01T00:00:00.000000Z",
        },
        {
            "kind": "episode",
            "run_id": "run-archive",
            "source": "app",
            "created_at": "2026-06-01T00:00:00.000000Z",
        },
        {
            "kind": "episode",
            "run_id": "run-purge",
            "source": "trading",
            "created_at": "2025-01-01T00:00:00.000000Z",
        },
        {
            "kind": "episode",
            "run_id": "run-hold",
            "source": "clearance",
            "created_at": "2020-01-01T00:00:00.000000Z",
            "legal_hold": True,
        },
    ]
    plan = plan_retention(records, policy=policy, now=now)
    assert [item["thread_id"] for item in plan.keep if item["kind"] == "checkpoint"] == ["thread-keep"]
    assert [item["run_id"] for item in plan.keep if item["kind"] == "episode"] == ["run-keep"]
    assert [item["thread_id"] for item in plan.archive_eligible if item["kind"] == "checkpoint"] == [
        "thread-archive"
    ]
    assert [item["run_id"] for item in plan.archive_eligible if item["kind"] == "episode"] == [
        "run-archive"
    ]
    assert [item["thread_id"] for item in plan.purge_eligible if item["kind"] == "checkpoint"] == [
        "thread-purge"
    ]
    assert [item["run_id"] for item in plan.purge_eligible if item["kind"] == "episode"] == ["run-purge"]
    assert [item["run_id"] for item in plan.legal_hold] == ["run-hold"]
    dumped = json.dumps(plan.to_dict())
    assert "DELETE" not in dumped
    assert "DROP" not in dumped


def test_retention_fail_closed_on_missing_fields():
    policy = confirmed_policy()
    plan = plan_retention(
        [
            {"kind": "episode", "source": "dev_guild", "created_at": "2020-01-01T00:00:00Z"},
            {"kind": "episode", "run_id": "run-x", "source": "unknown", "created_at": "2020-01-01T00:00:00Z"},
            {"kind": "other", "run_id": "run-y", "source": "app", "created_at": "2020-01-01T00:00:00Z"},
            "not-a-record",
        ],
        policy=policy,
        now="2026-12-21T00:00:00Z",
    )
    assert len(plan.keep) == 4
    assert plan.purge_eligible == ()
    assert all(item["reason"] == "fail_closed" for item in plan.keep)


def test_secret_and_pii_redaction_on_guild_episode():
    episode = guild_episode(
        inputs={
            "role": "code_review",
            "instructions": f"Contact {SECRET_EMAIL} or {SECRET_PHONE}. SSN {SECRET_SSN}.",
            "api_key": SECRET_API_KEY,
        },
        outputs={
            "summary": f"{SECRET_BEARER} {SECRET_COOKIE} {SECRET_SESSION}",
            "notes": SECRET_PRIVATE_KEY,
        },
        tool_calls=[{"name": "http", "authorization": SECRET_BEARER}],
    )
    result = strip_episode_for_export(episode)
    assert result.sanitized is not None
    dumped = json.dumps(result.sanitized)
    for secret in (
        SECRET_EMAIL,
        SECRET_PHONE,
        SECRET_SSN,
        SECRET_API_KEY,
        "tok_live_secret_value_123",
        "abc123secret",
        "sess_live_abcdef",
        "MIIBVgIBADANBgkqhkiG9w0BAQEFAASCATAwgg",
    ):
        assert secret not in dumped
    assert "[REDACTED:email]" in dumped
    assert "[REDACTED:phone]" in dumped
    assert "[REDACTED:ssn]" in dumped
    assert result.sanitized["inputs"]["api_key"] == "[REDACTED:secret_key]"
    assert result.sanitized["tool_calls"][0]["authorization"] == "[REDACTED:secret_key]"
    report = result.report.to_dict()
    report_dump = json.dumps(report)
    for secret in (SECRET_EMAIL, SECRET_API_KEY, SECRET_SSN, SECRET_PHONE):
        assert secret not in report_dump
    assert report["patterns_redacted"]["email"] >= 1
    assert report["patterns_redacted"]["secret_key"] >= 1
    assert report["blocked_reasons"] == []
    assert report["input_sha256"] == sha256_canonical(episode)
    assert report["output_sha256"] == sha256_canonical(result.sanitized)


def test_clearance_allowlist_strips_brief_handoff_and_approver_identity():
    episode = clearance_episode()
    result = EpisodeRedactor().strip(episode)
    assert result.sanitized is not None
    sanitized = result.sanitized
    assert set(sanitized) == set(CLEARANCE_ALLOWLIST)
    assert sanitized["run_id"] == "run-clearance-1"
    assert sanitized["desk_ids"] == ["napkin", "perplexity"]
    assert "a" * 64 in sanitized["step_digests"]
    assert sanitized["gate_states"]["gate_status"] == "not_enforced"
    assert sanitized["approval_outcomes"][0]["approver"] == {"role": "owner"}
    dumped = json.dumps(sanitized)
    assert "Write a one-page note" not in dumped
    assert "raw handoff text must not leave" not in dumped
    assert "Pat Owner" not in dumped
    assert "pat.owner@example.com" not in dumped
    assert "user-123" not in dumped
    assert "brief" not in sanitized
    assert "inputs" not in sanitized
    assert "outputs" not in sanitized
    assert "inputs" in result.report.fields_stripped
    assert "outputs" in result.report.fields_stripped


def test_clearance_source_field_also_triggers_allowlist():
    episode = guild_episode(source="clearance", inputs={"brief": "secret brief text"})
    result = strip_episode_for_export(episode)
    assert result.sanitized is not None
    assert set(result.sanitized) == set(CLEARANCE_ALLOWLIST)
    assert "secret brief text" not in json.dumps(result.sanitized)


@pytest.mark.parametrize(
    "episode",
    [
        guild_episode(inputs={"role": "code_review", "instructions": "Swap this face onto the clip."}),
        guild_episode(outputs={"summary": "Store the voice recording."}),
        guild_episode(inputs={"notes": "Need likeness consent."}),
        clearance_episode(
            inputs={"role": "clearance", "brief": "plain", "agent_ids": ["sadtalker"]},
            outputs={
                "state_owner": "clearance",
                "steps": [{"agent_id": "sadtalker", "handoff_digest": "c" * 64}],
            },
        ),
        clearance_episode(
            inputs={"role": "clearance", "brief": "plain", "agent_ids": ["kling", "runway"]},
        ),
    ],
)
def test_biometric_and_consent_desks_are_fail_closed(episode):
    result = strip_episode_for_export(episode)
    assert result.sanitized is None
    assert "consent_required" in result.report.blocked_reasons
    assert result.report.output_sha256 == sha256_canonical(None)
    dumped = json.dumps(result.report.to_dict())
    assert "Swap this face" not in dumped
    assert "voice recording" not in dumped


def test_invalid_episode_is_fail_closed():
    result = strip_episode_for_export({"source": "dev_guild"})
    assert result.sanitized is None
    assert result.report.blocked_reasons == ("invalid_episode",)


def test_redaction_is_deterministic():
    episode = guild_episode(
        inputs={"role": "code_review", "instructions": f"Email {SECRET_EMAIL}"},
        outputs={"summary": SECRET_API_KEY},
    )
    first = strip_episode_for_export(episode)
    second = strip_episode_for_export(deepcopy(episode))
    assert first.sanitized == second.sanitized
    assert first.report.to_dict() == second.report.to_dict()
    shuffled = {
        "outputs": episode["outputs"],
        "inputs": episode["inputs"],
        "run_id": episode["run_id"],
        "source": episode["source"],
        "created_at": episode["created_at"],
        "outcome": episode["outcome"],
        "quality_score": episode["quality_score"],
        "score_version": episode["score_version"],
        "latency_ms": episode["latency_ms"],
        "cost": episode["cost"],
        "plan": episode["plan"],
        "tool_calls": episode["tool_calls"],
        "model_choices": episode["model_choices"],
        "trace": episode["trace"],
    }
    third = strip_episode_for_export(shuffled)
    assert third.sanitized == first.sanitized
    assert third.report.input_sha256 == first.report.input_sha256


def test_episode_dataclass_is_accepted():
    episode = Episode(
        run_id="run-dc",
        source="app",
        inputs={"note": f"mail {SECRET_EMAIL}"},
        plan={},
        tool_calls=[],
        model_choices=[],
        outputs={},
        cost={},
        latency_ms=1,
        outcome="success",
        quality_score=0.5,
        trace=[],
        created_at="2026-01-01T00:00:00.000000Z",
    )
    result = strip_episode_for_export(episode)
    assert result.sanitized is not None
    assert SECRET_EMAIL not in json.dumps(result.sanitized)
    assert result.sanitized["run_id"] == "run-dc"


def test_redaction_report_never_contains_raw_secrets():
    episode = guild_episode(
        inputs={"password": "hunter2-not-a-real-password", "email": SECRET_EMAIL},
        outputs={"token": SECRET_BEARER},
    )
    report = strip_episode_for_export(episode).report.to_dict()
    blob = json.dumps(report)
    assert "hunter2-not-a-real-password" not in blob
    assert SECRET_EMAIL not in blob
    assert "tok_live_secret_value_123" not in blob
    assert set(report) == {
        "policy_version",
        "fields_stripped",
        "patterns_redacted",
        "blocked_reasons",
        "input_sha256",
        "output_sha256",
    }
    assert all(isinstance(count, int) for count in report["patterns_redacted"].values())
