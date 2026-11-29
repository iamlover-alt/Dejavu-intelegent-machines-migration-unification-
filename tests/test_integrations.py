from __future__ import annotations

import json

from midplane.graph import run_review
from midplane.integrations.approvals import ApprovalQueue
from midplane.integrations.clearance import (
    ClearanceRun,
    ClearanceTransportUnavailable,
    ClearanceValidation,
    FakeClearanceAdapter,
    UnavailableClearanceTransport,
    parse_clearance_run,
    perform_clearance,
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
    store = SqliteEpisodeStore(str(tmp_path / "episodes.sqlite"))
    try:
        blocked = perform_clearance(
            {"brief": "Ship it", "agent_ids": ["perplexity", "replit"], "client_id": "ios-dev"},
            run_id="run-blocked",
            adapter=FakeClearanceAdapter(),
            approvals=queue,
            approvals_enabled=False,
            client_id="ios-dev",
        )
        assert blocked.outcome == "error"
        assert "MIDPLANE_APPROVALS" in blocked.error
        opened = run_review(
            "",
            role="clearance",
            run_id="run-gated",
            store=store,
            provider=FakeModelProvider(),
            approvals=queue,
            approvals_enabled=True,
            task={
                "role": "clearance",
                "brief": "Ship it",
                "agent_ids": ["perplexity", "replit"],
                "client_id": "ios-dev",
                "instructions": "Ship it",
                "repo": "local",
                "diff": "",
            },
        )
    finally:
        store.close()
        queue.close()
        ops.close()
    assert opened.episode.outputs["proposed_state"] == "awaiting_approval"
    approval_id = opened.episode.outputs["approval_ids"][0]
    # Re-open to read. The queue was closed. Use a new handle on the same file.
    again = ApprovalQueue(url, enabled=True)
    try:
        record = again.get(approval_id, "ios-dev")
    finally:
        again.close()
    assert record["kind"] == "deploy"
    assert record["run_id"] == "run-gated"
    assert record["trace_id"]
    assert "fake handoff" not in json.dumps(opened.episode.trace)


def test_clearance_transport_is_unconfigured():
    try:
        UnavailableClearanceTransport().submit(ClearanceRun(brief="x", agent_ids=("perplexity",)))
    except ClearanceTransportUnavailable as exc:
        assert "TBD" in str(exc)
    else:
        raise AssertionError("transport ran")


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
