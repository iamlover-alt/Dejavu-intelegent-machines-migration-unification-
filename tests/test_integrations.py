from __future__ import annotations

import json

from midplane.graph import run_review
from midplane.integrations.approvals import ApprovalQueue
from midplane.integrations.clearance import (
    PROPOSED_STATES,
    ClearanceRun,
    ClearanceTransportUnavailable,
    ClearanceValidation,
    ConsentRecord,
    FakeClearanceAdapter,
    UnavailableClearanceTransport,
    classify_step,
    consent_mode_from_env,
    parse_clearance_run,
    perform_clearance,
    proposed_state_for_decision,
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
    assert result.episode.outputs["proposed_state"] == "completed"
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
        assert idle.output["approval_ids"] == []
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
    approval_id = opened.output["approval_ids"][0]
    again = ApprovalQueue(url, enabled=True)
    try:
        record = again.get(approval_id, "ios-dev")
    finally:
        again.close()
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
    assert classify_step("v0")["actions"] == ["deploy"]
    assert classify_step("bolt")["actions"] == ["deploy"]
    assert classify_step("replit")["actions"] == ["deploy"]
    assert classify_step("opus")["actions"] == ["post"]
    assert classify_step("gamma")["actions"] == ["publish"]
    assert classify_step("notion")["actions"] == []
    assert classify_step("notion", public_share=True)["actions"] == ["publish"]
    assert classify_step("perplexity")["actions"] == []
    spent = classify_step("perplexity", calls_vendor_api=True)
    assert spent["actions"] == ["spend"]
    assert classify_step("claude", uses_credits=True)["actions"] == ["spend"]
    assert classify_step("deepswap")["needs_consent"] is True
    assert classify_step("eleven")["needs_consent"] is True
    assert classify_step("did")["needs_consent"] is True
    assert classify_step("cleanup")["needs_consent"] is True
    assert classify_step("otter")["needs_consent"] is True
    assert classify_step("perplexity")["needs_consent"] is False
    explicit = classify_step("perplexity", action="post")
    assert explicit["actions"] == ["post"]
    assert explicit["reasons"] == ["step action"]


def test_consent_block_skips_and_warn_does_not(tmp_path):
    assert consent_mode_from_env({}) == "block"
    assert consent_mode_from_env({"CLEARANCE_CONSENT_MODE": "warn"}) == "warn"
    assert consent_mode_from_env({"CLEARANCE_CONSENT_MODE": "nope"}) == "block"
    assert proposed_state_for_decision("reject") == "skipped"
    assert "skipped" in PROPOSED_STATES
    assert len(PROPOSED_STATES) == 7
    url = f"sqlite:///{tmp_path / 'ops.sqlite'}"
    queue = ApprovalQueue(url, enabled=True)
    try:
        blocked = perform_clearance(
            {
                "brief": "Read this aloud",
                "agent_ids": ["otter", "claude"],
                "transport_executes": True,
                "consent_mode": "block",
            },
            run_id="run-consent-block",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=True,
            client_id="ios-dev",
        )
        warned = perform_clearance(
            {
                "brief": "Read this aloud",
                "agent_ids": ["otter"],
                "transport_executes": True,
                "consent_mode": "warn",
            },
            run_id="run-consent-warn",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=True,
            client_id="ios-dev",
        )
        digest = blocked.output["steps"][0]["handoff_digest"]
        allowed = perform_clearance(
            {
                "brief": "Read this aloud",
                "agent_ids": ["otter"],
                "transport_executes": True,
                "consent_mode": "block",
                "consents": [
                    ConsentRecord(
                        subject="the speaker",
                        scope="otter transcript of this brief",
                        recorded_by="owner-1",
                        recorded_at="2026-11-29T00:00:00.000000Z",
                        digest=digest,
                    )
                ],
            },
            run_id="run-consent-ok",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=True,
            client_id="ios-dev",
        )
    finally:
        queue.close()
    assert blocked.output["proposed_state"] == "skipped"
    assert [step["proposed_state"] for step in blocked.output["steps"]] == ["skipped", "skipped"]
    assert blocked.output["approval_ids"] == []
    assert warned.output["steps"][0]["proposed_state"] != "skipped"
    assert "warn" in warned.output["steps"][0]["consent_warning"]
    assert warned.output["proposed_state"] == "completed"
    assert allowed.output["proposed_state"] == "completed"
    assert allowed.output["steps"][0]["consent_warning"] is None
    assert allowed.output["consent_mode_default"] == "block"
    assert allowed.output["consent_decided_by"] == "William"
    assert allowed.output["consent_decided_on"] == "2026-11-28"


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
