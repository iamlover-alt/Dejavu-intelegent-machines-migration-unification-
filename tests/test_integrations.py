from __future__ import annotations

import json
import logging
from pathlib import Path

from midplane.gateway.app import create_app
from midplane.graph import run_review
from midplane.integrations.approvals import ApprovalQueue
from midplane.ids import sha256_text
from midplane.integrations.clearance import (
    PROPOSED_STATES,
    ClearanceRun,
    ClearanceTransportUnavailable,
    ClearanceValidation,
    ConsentModeRefused,
    ConsentRecord,
    FakeClearanceAdapter,
    FakeConsentRecorder,
    SPEND_EXEMPT,
    UnavailableClearanceTransport,
    classify_step,
    consent_mode_from_env,
    parse_clearance_run,
    perform_clearance,
    proposed_state_for_decision,
    refuse_consent_warn_outside_test,
)
from midplane.integrations.nodeos import FakeNodeOSField
from midplane.models import FakeModelProvider
from midplane.ops.outbox import OpsOutbox
from midplane.routing import DEFAULT_BUDGET, DEFAULT_ROUTE_TABLE, choose_model
from midplane.store import SqliteEpisodeStore

DIFF = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@\n+return 1\n"


def test_clearance_validation_rejects_unknown_ids_loudly():
    parsed = parse_clearance_run("A short brief", ["perplexity", "claude"], None)
    assert parsed.agent_ids == ("perplexity", "claude")
    try:
        parse_clearance_run("A short brief", ["perplexity", "not-a-desk"], None)
    except ClearanceValidation as exc:
        assert "not-a-desk" in str(exc)
    else:
        raise AssertionError("unknown id was accepted")
    try:
        parse_clearance_run("  ", ["perplexity"], None)
    except ClearanceValidation as exc:
        assert "brief" in str(exc)
    else:
        raise AssertionError("blank brief was accepted")


def test_clearance_records_digests_and_not_handoff_text(tmp_path):
    store = SqliteEpisodeStore(str(tmp_path / "episodes.sqlite"))
    try:
        result = run_review(
            "",
            role="clearance",
            run_id="clearance-1",
            store=store,
            provider=FakeModelProvider(),
            approvals_enabled=False,
            task={
                "role": "clearance",
                "brief": "A one-page note.",
                "agent_ids": ["perplexity", "napkin"],
                "instructions": "A one-page note.",
                "repo": "local",
                "diff": "",
            },
        )
    finally:
        store.close()
    dumped = json.dumps(result.episode.outputs) + json.dumps(result.episode.trace)
    assert "fake handoff" not in dumped
    assert "fake readme" not in dumped
    assert "fake summary" not in dumped
    steps = result.episode.outputs["steps"]
    assert [item["agent_id"] for item in steps] == ["perplexity", "napkin"]
    assert steps[0]["title"] == "perplexity step 1"
    assert len(steps[0]["handoff_digest"]) == 64
    assert result.episode.outputs["proposed_state"] == "not_executed"
    assert result.episode.outputs["gate_status"] == "not_enforced"
    assert result.episode.outcome == "not_executed"
    clearance_end = next(event for event in result.episode.trace if event.get("node") == "clearance" and event.get("event") == "end")
    assert clearance_end["outcome"] == "not_executed"
    assert result.episode.outcome != "success"
    assert [event["node"] for event in result.episode.trace if event.get("event") == "end"] == [
        "supervisor",
        "router",
        "clearance",
        "episode_writer",
    ]


def test_gated_clearance_step_opens_an_approval_and_stays_off_without_the_flag(tmp_path):
    url = f"sqlite:///{tmp_path / 'ops.sqlite'}"
    ops = OpsOutbox(url)
    queue = ApprovalQueue(url, enabled=True, ops=ops)
    try:
        idle = perform_clearance(
            {"brief": "Ship it", "agent_ids": ["perplexity", "replit"]},
            run_id="run-idle",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=True,
            client_id="ios-dev",
        )
        assert idle.output["gates_applied"] is False
        assert idle.output["proposed_state"] == "not_executed"
        assert idle.output["gate_status"] == "not_enforced"
        assert idle.outcome == "not_executed"
        assert idle.output["approval_ids"] == []
        assert idle.output["states"] == list(PROPOSED_STATES)
        assert [step["proposed_state"] for step in idle.output["steps"]] == ["not_executed", "not_executed"]
        blocked = perform_clearance(
            {"brief": "Ship it", "agent_ids": ["perplexity", "replit"], "transport_executes": True},
            run_id="run-blocked",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=False,
            client_id="ios-dev",
        )
        assert blocked.outcome == "error"
        assert "MIDPLANE_APPROVALS" in blocked.error
        opened = perform_clearance(
            {"brief": "Ship it", "agent_ids": ["perplexity", "replit"], "transport_executes": True},
            run_id="run-gated",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=True,
            client_id="ios-dev",
        )
    finally:
        queue.close()
        ops.close()
    assert opened.output["proposed_state"] == "awaiting_approval"
    again = ApprovalQueue(url, enabled=True)
    try:
        kinds = [again.get(item, "ios-dev")["kind"] for item in opened.output["approval_ids"]]
        record = again.get(opened.output["approval_ids"][1], "ios-dev")
    finally:
        again.close()
    assert kinds == ["spend", "deploy", "spend"]
    assert record["kind"] == "deploy"
    assert record["run_id"] == "run-gated"
    assert record["trace_id"]
    assert "fake handoff" not in json.dumps(opened.output)


def test_clearance_transport_is_unconfigured():
    try:
        UnavailableClearanceTransport().submit(ClearanceRun(brief="x", agent_ids=("perplexity",)))
    except ClearanceTransportUnavailable as exc:
        assert "TBD" in str(exc)
        assert "stdout" in str(exc)
    else:
        raise AssertionError("transport ran")


def test_step_classification_follows_the_action():
    assert classify_step("v0")["actions"] == ["deploy", "spend"]
    assert classify_step("bolt")["actions"] == ["deploy", "spend"]
    assert classify_step("opus")["actions"] == ["post", "spend"]
    assert classify_step("gamma")["actions"] == ["publish", "spend"]
    assert SPEND_EXEMPT == frozenset()
    assert classify_step("notion")["actions"] == ["spend"]
    assert classify_step("notion", public_share=True)["actions"] == ["publish", "spend"]
    assert classify_step("perplexity")["actions"] == ["spend"]
    assert classify_step("replit")["actions"] == ["deploy", "spend"]
    assert classify_step("claude", uses_credits=True)["actions"] == ["spend"]
    for desk in ("deepswap", "eleven", "did", "cleanup", "otter", "sadtalker", "kling", "runway"):
        assert classify_step(desk)["needs_consent"] is True
    assert classify_step("perplexity")["needs_consent"] is False
    explicit = classify_step("perplexity", action="post")
    assert explicit["actions"] == ["post", "spend"]
    assert explicit["reasons"][0] == "step action"
    assert classify_step("replit", action="post")["actions"] == ["deploy", "post", "spend"]
    assert classify_step("bolt", action="spend")["actions"] == ["deploy", "spend"]
    declared = classify_step("sadtalker", action="publish")
    assert declared["needs_consent"] is True
    assert declared["actions"] == ["publish", "spend"]
    assert classify_step("kling", action="spend")["needs_consent"] is True
    assert "spend" in classify_step("runway", action="post")["actions"]


def test_consent_comes_from_the_recorder_and_a_request_cannot_weaken_block(tmp_path, monkeypatch):
    assert consent_mode_from_env({}) == "block"
    assert consent_mode_from_env({"CLEARANCE_CONSENT_MODE": "warn"}) == "block"
    assert consent_mode_from_env({"CLEARANCE_CONSENT_MODE": "warn", "MIDPLANE_ENV": "test"}) == "warn"
    assert consent_mode_from_env({"CLEARANCE_CONSENT_MODE": "nope"}) == "block"
    assert proposed_state_for_decision("reject") == "skipped"
    assert "skipped" in PROPOSED_STATES
    assert "not_executed" in PROPOSED_STATES
    assert len(PROPOSED_STATES) == 8
    snapshot = json.loads(Path("contracts/snapshots/clearance-states-v0.json").read_text(encoding="utf-8"))
    assert snapshot == list(PROPOSED_STATES)
    url = f"sqlite:///{tmp_path / 'ops.sqlite'}"
    queue = ApprovalQueue(url, enabled=True)
    monkeypatch.delenv("CLEARANCE_CONSENT_MODE", raising=False)
    try:
        missing = perform_clearance(
            {
                "brief": "Read this aloud",
                "agent_ids": ["otter"],
                "transport_executes": True,
                "consent_mode": "warn",
                "consents": [
                    {
                        "subject": "forged",
                        "scope": "all",
                        "recorded_by": "request",
                        "recorded_at": "2026-11-29T00:00:00.000000Z",
                        "digest": "not-checked",
                    }
                ],
            },
            run_id="run-missing",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=True,
            client_id="ios-dev",
        )
        digest = sha256_text("fake handoff otter 1")
        binding = {"subject": "the speaker", "scope": "transcription"}
        recorder = FakeConsentRecorder(
            (
                ConsentRecord(
                    agent_id="otter",
                    subject="the speaker",
                    scope="transcription",
                    recorded_by="owner-1",
                    recorded_at="2026-11-29T00:00:00.000000Z",
                    digest=digest,
                ),
            )
        )
        allowed = perform_clearance(
            {
                "brief": "Read this aloud",
                "agent_ids": ["otter"],
                "transport_executes": True,
                "step_actions": {"otter": binding},
            },
            run_id="run-consent-ok",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=True,
            client_id="ios-dev",
            recorder=recorder,
        )
        monkeypatch.setenv("MIDPLANE_ENV", "test")
        monkeypatch.setenv("CLEARANCE_CONSENT_MODE", "warn")
        warned = perform_clearance(
            {
                "brief": "Read this aloud",
                "agent_ids": ["otter"],
                "transport_executes": True,
                "consent_mode": "block",
                "step_actions": {"otter": binding},
            },
            run_id="run-consent-warn",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=True,
            client_id="ios-dev",
            recorder=FakeConsentRecorder(),
        )
    finally:
        queue.close()
    assert missing.outcome == "error"
    assert "subject" in missing.error
    assert "scope" in missing.error
    assert missing.output.get("approval_ids", []) == []
    assert allowed.output["steps"][0]["proposed_state"] == "awaiting_approval"
    assert allowed.output["steps"][0]["consent_warning"] is None
    assert [item["kind"] for item in _kinds(url, allowed.output["approval_ids"])] == ["spend"]
    assert warned.output["consent_mode"] == "warn"
    assert warned.output["steps"][0]["needs_consent"] is True
    assert warned.output["steps"][0]["proposed_state"] != "skipped"
    assert "warn" in warned.output["steps"][0]["consent_warning"]


def test_fake_consent_recorder_matches_agent_subject_and_scope():
    digest = "a" * 64
    speaker = ConsentRecord(
        agent_id="otter",
        subject="the speaker",
        scope="otter transcript of this brief",
        recorded_by="owner-1",
        recorded_at="2026-11-29T00:00:00.000000Z",
        digest=digest,
    )
    other_agent = ConsentRecord(
        agent_id="eleven",
        subject="the speaker",
        scope="otter transcript of this brief",
        recorded_by="owner-1",
        recorded_at="2026-11-29T00:00:00.000000Z",
        digest=digest,
    )
    other_subject = ConsentRecord(
        agent_id="otter",
        subject="someone else",
        scope="otter transcript of this brief",
        recorded_by="owner-1",
        recorded_at="2026-11-29T00:00:00.000000Z",
        digest=digest,
    )
    other_scope = ConsentRecord(
        agent_id="otter",
        subject="the speaker",
        scope="a different recording",
        recorded_by="owner-1",
        recorded_at="2026-11-29T00:00:00.000000Z",
        digest=digest,
    )
    recorder = FakeConsentRecorder((speaker, other_agent, other_subject, other_scope))
    assert recorder.lookup(
        agent_id="otter",
        subject="the speaker",
        scope="otter transcript of this brief",
        digest=digest,
    ) == speaker
    assert recorder.lookup(
        agent_id="eleven",
        subject="the speaker",
        scope="otter transcript of this brief",
        digest=digest,
    ) == other_agent
    assert recorder.lookup(
        agent_id="otter",
        subject="someone else",
        scope="otter transcript of this brief",
        digest=digest,
    ) == other_subject
    assert recorder.lookup(agent_id="otter", subject="the speaker", scope="nope", digest=digest) is None
    assert recorder.lookup(agent_id="otter", subject="", scope="otter transcript of this brief", digest=digest) is None
    wildcard = ConsentRecord(
        agent_id="otter",
        subject="Anyone",
        scope="anything",
        recorded_by="owner-1",
        recorded_at="2026-11-29T00:00:00.000000Z",
        digest=digest,
    )
    assert FakeConsentRecorder((wildcard,)).lookup(
        agent_id="otter", subject="Anyone", scope="anything", digest=digest
    ) is None
    assert FakeConsentRecorder((wildcard,)).lookup(
        agent_id="otter", subject="the speaker", scope="transcription", digest=digest
    ) is None


def test_warn_consent_mode_is_refused_outside_test(tmp_path, monkeypatch, caplog):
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
    try:
        create_app(database_url=f"sqlite:///{tmp_path / 'refused.sqlite'}")
    except ConsentModeRefused:
        pass
    else:
        raise AssertionError("the app started with warn outside test")
    monkeypatch.setenv("MIDPLANE_ENV", "test")
    assert consent_mode_from_env() == "warn"
    refuse_consent_warn_outside_test()


def test_wildcard_consent_does_not_open_the_gate(tmp_path):
    url = f"sqlite:///{tmp_path / 'ops.sqlite'}"
    queue = ApprovalQueue(url, enabled=True)
    digest = sha256_text("fake handoff otter 1")
    wildcard = FakeConsentRecorder(
        (
            ConsentRecord(
                agent_id="otter",
                subject="Anyone",
                scope="anything",
                recorded_by="owner-1",
                recorded_at="2026-11-29T00:00:00.000000Z",
                digest=digest,
            ),
        )
    )
    try:
        refused = perform_clearance(
            {
                "brief": "Read this aloud",
                "agent_ids": ["otter"],
                "transport_executes": True,
                "step_actions": {"otter": {"subject": "Anyone", "scope": "anything"}},
            },
            run_id="run-wild",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=True,
            client_id="ios-dev",
            recorder=wildcard,
        )
        held = perform_clearance(
            {
                "brief": "Read this aloud",
                "agent_ids": ["otter"],
                "transport_executes": True,
                "step_actions": {"otter": {"subjects": ["the speaker"], "scope": "transcription"}},
            },
            run_id="run-held",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=True,
            client_id="ios-dev",
            recorder=wildcard,
        )
    finally:
        queue.close()
    assert refused.outcome == "error"
    assert "wildcard" in refused.error
    assert held.output["proposed_state"] == "skipped"
    assert held.output["approval_ids"] == []
    assert held.outcome == "success"


def test_each_gated_action_gets_its_own_approval(tmp_path):
    url = f"sqlite:///{tmp_path / 'ops.sqlite'}"
    queue = ApprovalQueue(url, enabled=True)
    try:
        opened = perform_clearance(
            {
                "brief": "Share the page",
                "agent_ids": ["notion"],
                "transport_executes": True,
                "step_actions": {"notion": {"public_share": True}},
            },
            run_id="run-many",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=True,
            client_id="ios-dev",
        )
    finally:
        queue.close()
    assert opened.output["steps"][0]["actions"] == ["publish", "spend"]
    assert len(opened.output["approval_ids"]) == 2
    assert _kinds(url, opened.output["approval_ids"]) == [
        {"kind": "publish"},
        {"kind": "spend"},
    ]


def _kinds(url: str, approval_ids: list[str]) -> list[dict]:
    queue = ApprovalQueue(url, enabled=True)
    try:
        return [{"kind": queue.get(item, "ios-dev")["kind"]} for item in approval_ids]
    finally:
        queue.close()


def test_nodeos_prior_is_off_by_default_and_advisory_only(tmp_path):
    store = SqliteEpisodeStore(str(tmp_path / "episodes.sqlite"))
    field = FakeNodeOSField(
        {
            "fake-large": {"expected_free_energy": 0.01, "uncertainty": 0.01, "precision": 3.0, "action": "trade", "belief": [1, 2, 3]},
            "fake-small": {"expected_free_energy": 2.0, "uncertainty": 0.9, "precision": 0.1},
        }
    )
    try:
        off = run_review(DIFF, store=store, provider=FakeModelProvider(), run_id="nodeos-off", nodeos=field, nodeos_enabled=False)
        on = run_review(DIFF, store=store, provider=FakeModelProvider(), run_id="nodeos-on", nodeos=field, nodeos_enabled=True)
    finally:
        store.close()
    assert field.calls == 1
    assert off.state["route"]["primary"] == "fake-small"
    assert on.state["route"]["primary"] == "fake-large"
    router = next(event for event in on.episode.trace if event.get("node") == "router" and event.get("event") == "end")
    dumped = json.dumps(router)
    assert "belief" not in dumped
    assert "trade" not in dumped
    assert router["nodeos_decision_id"]
    assert {item["route"] for item in router["nodeos_signals"]} == {"fake-small", "fake-large"}
    default = choose_model("code_review", DEFAULT_BUDGET, DEFAULT_ROUTE_TABLE)
    assert default["primary"] == "fake-small"


def test_nodeos_cohorts_are_not_retained():
    field = FakeNodeOSField()
    first = field.advise(["code_review", "schema_agent"], budget=1, ttl_seconds=30)
    second = field.advise(["code_review"], budget=4, ttl_seconds=30)
    assert first.cohort_id != second.cohort_id
    assert first.messages == 1
    assert first.deferred == 1
    assert not hasattr(field, "cohorts")
    assert first.ttl_seconds == 30
