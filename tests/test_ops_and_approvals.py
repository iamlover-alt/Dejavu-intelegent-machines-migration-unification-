from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from midplane.gateway.app import create_app
from midplane.gateway.keys import mint_key
from midplane.ids import payload_digest
from midplane.integrations.approvals import ApprovalForbidden, ApprovalQueue, FakeOwnerVerifier
from midplane.integrations.rail import cloud_event, rail_signature, signature_timestamp_fresh
from midplane.ops.outbox import OpsOutbox, backoff_seconds

PEPPER = "test-pepper"
SECRET = "test-rail-secret"
BODY = b'{"id":"01ARZ3NDEKTSV4RRFFQ69G5FAV","specversion":"1.0"}'
KNOWN_SIGNATURE = "t=1700000000,v1=29c29c6941ea8262cd895117a1de27cf02de87c773c9d3cf2fc72eb565c16afb"


def test_signature_matches_the_known_vector():
    assert rail_signature(SECRET, BODY, 1700000000) == KNOWN_SIGNATURE
    assert signature_timestamp_fresh(1_700_000_000, 1_700_000_200)
    assert not signature_timestamp_fresh(1_700_000_000, 1_700_000_301)


def test_backoff_grows_and_stops_near_one_day():
    assert backoff_seconds(1) == 1
    assert backoff_seconds(2) == 2
    assert backoff_seconds(3) == 4
    assert backoff_seconds(30) == 6 * 60 * 60


def test_pump_stays_offline_until_a_url_is_set(tmp_path):
    outbox = OpsOutbox(f"sqlite:///{tmp_path / 'ops.sqlite'}")
    calls = []

    class Transport:
        def post(self, url, body, headers):
            calls.append(url)
            return 202

    outbox.append(cloud_event(type="midplane.health.changed", severity="info", subject="gateway", data={"status": "ok"}))
    result = outbox.pump(transport=Transport())
    assert result["disabled"] is True
    assert calls == []
    outbox.close()


def test_pump_accepts_202_and_retries_then_expires(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("MIDPLANE_RAIL_TOKEN", "rail-token")
    monkeypatch.setenv("MIDPLANE_RAIL_SIGNING_SECRET", SECRET)
    outbox = OpsOutbox(
        f"sqlite:///{tmp_path / 'ops.sqlite'}",
        events_url="https://rail.example/api/events/mid-plane",
    )
    event = cloud_event(type="midplane.run.failed", severity="warn", subject="run-1", data={"run_id": "run-1"})
    outbox.append(event)
    seen = []

    class Transport:
        def post(self, url, body, headers):
            seen.append(headers["X-Rail-Signature"])
            assert headers["Authorization"] == "Bearer rail-token"
            assert SECRET not in headers["Authorization"]
            return 500

    start = datetime.now(timezone.utc) + timedelta(seconds=1)
    with caplog.at_level(logging.INFO):
        failed = outbox.pump(transport=Transport(), now=start)
    assert failed["failed"] == 1
    assert seen
    assert SECRET not in caplog.text
    assert "rail-token" not in caplog.text
    row = outbox.get(event["id"])
    assert row["status"] == "pending"
    assert row["last_error"] == "HTTP 500"
    later = start + timedelta(seconds=24 * 60 * 60 + 5)
    dead = outbox.pump(transport=Transport(), now=later)
    assert dead["dead"] == 1
    assert outbox.get(event["id"])["status"] == "dead"
    outbox.close()


def test_events_endpoint_reads_the_outbox(tmp_path):
    database = f"sqlite:///{tmp_path / 'gateway.sqlite'}"
    app = create_app(database_url=database, pepper=PEPPER)
    client = TestClient(app)
    token, _record = mint_key(app.state.gateway, "ios-dev", PEPPER)
    app.state.ops.append(
        cloud_event(type="midplane.contract.drift_detected", severity="warn", subject="openapi", data={"path": "/v1/events"})
    )
    try:
        denied = client.get("/v1/events")
        assert denied.status_code == 401
        response = client.get("/v1/events", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        assert response.json()["data"][0]["type"] == "midplane.contract.drift_detected"
        assert response.json()["data"][0]["dataschema"].endswith("/ops-event/v0")
    finally:
        app.state.gateway.close()
        app.state.episodes.close()
        app.state.retrieval.close()
        app.state.ops.close()
        app.state.approvals.close()


def _queue(tmp_path, enabled=True):
    url = f"sqlite:///{tmp_path / 'approvals.sqlite'}"
    ops = OpsOutbox(url)
    queue = ApprovalQueue(url, enabled=enabled, ops=ops)
    return queue, ops


def test_trading_kinds_are_rejected_at_creation(tmp_path):
    queue, ops = _queue(tmp_path)
    try:
        for kind, payload in (
            ("trading", {"symbol": "AAPL"}),
            ("brokerage", {"mode": "live"}),
            ("spend", {"broker": "alpaca", "real_money": True}),
        ):
            try:
                queue.create(
                    kind=kind,
                    requester="money-desk",
                    summary="place an order",
                    payload=payload,
                    client_id="ios-dev",
                )
            except ApprovalForbidden as exc:
                assert "hard external controls" in str(exc)
            else:
                raise AssertionError(kind)
    finally:
        queue.close()
        ops.close()


def test_fake_owner_verifier_refuses_outside_test(monkeypatch):
    monkeypatch.delenv("MIDPLANE_ENV", raising=False)
    try:
        FakeOwnerVerifier()
    except RuntimeError as exc:
        assert "MIDPLANE_ENV" in str(exc)
    else:
        raise AssertionError("the test verifier constructed without MIDPLANE_ENV=test")


def test_list_approve_reject_expiry_digest_and_audit(tmp_path, monkeypatch):
    monkeypatch.setenv("MIDPLANE_ENV", "test")
    database = f"sqlite:///{tmp_path / 'gateway.sqlite'}"
    verifier = FakeOwnerVerifier()
    app = create_app(
        database_url=database,
        pepper=PEPPER,
        approval_verifier=verifier,
        approvals_enabled=True,
    )
    client = TestClient(app)
    token, _record = mint_key(app.state.gateway, "ios-dev", PEPPER)
    headers = {"Authorization": f"Bearer {token}"}
    owner = {**headers, "X-Owner-Credential": verifier.token}
    queue = app.state.approvals
    try:
        closed = create_app(database_url=f"sqlite:///{tmp_path / 'closed.sqlite'}", pepper=PEPPER, approvals_enabled=True)
        closed_client = TestClient(closed)
        closed_token, _record = mint_key(closed.state.gateway, "ios-dev", PEPPER)
        missing = closed_client.post(
            "/v1/approvals/missing/decision",
            headers={"Authorization": "Bearer " + closed_token, "X-Owner-Credential": "nope"},
            json={"decision": "approve"},
        )
        assert missing.status_code == 401
        assert missing.json()["error"]["code"] == "owner_auth_required"
        closed.state.gateway.close()
        closed.state.episodes.close()
        closed.state.retrieval.close()
        closed.state.ops.close()
        closed.state.approvals.close()

        pending = queue.create(
            kind="publish",
            requester="gamma",
            summary="Publish the deck",
            payload={"step_id": "step-1"},
            client_id="ios-dev",
            run_id="run-1",
            episode_id="run-1",
            trace_id="step-1",
        )
        other = queue.create(
            kind="post",
            requester="opus",
            summary="Post the clip",
            payload={"step_id": "step-2"},
            client_id="ios-dev",
        )
        listed = client.get("/v1/approvals", headers=headers, params={"status": "pending"})
        assert listed.status_code == 200
        assert {item["id"] for item in listed.json()["data"]} == {pending["id"], other["id"]}
        one = client.get(f"/v1/approvals/{pending['id']}", headers=headers)
        assert one.status_code == 200
        assert one.json()["payload_digest"] == payload_digest({"step_id": "step-1"})
        assert "payload_json" not in one.json()

        approved = client.post(
            f"/v1/approvals/{pending['id']}/decision",
            headers=owner,
            json={"decision": "approve", "reason": "looks right", "digest": pending["payload_digest"]},
        )
        assert approved.status_code == 200
        assert approved.json()["status"] == "approved"
        rejected = client.post(
            f"/v1/approvals/{other['id']}/decision",
            headers=owner,
            json={"decision": "reject", "reason": "not now"},
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "rejected"
        audit = queue.audit(pending["id"])
        assert audit[0]["actor"] == "owner-1"
        assert audit[0]["device_id"] == "device-1"
        assert audit[0]["decision"] == "approve"
        assert audit[0]["digest"] == pending["payload_digest"]

        expired = queue.create(
            kind="deploy",
            requester="replit",
            summary="Deploy the site",
            payload={"step_id": "step-3"},
            client_id="ios-dev",
            expires_at="2020-01-01T00:00:00.000000Z",
        )
        expiry = client.post(
            f"/v1/approvals/{expired['id']}/decision",
            headers=owner,
            json={"decision": "approve"},
        )
        assert expiry.status_code == 409
        assert expiry.json()["error"]["code"] == "approval_expired"
        assert queue.get(expired["id"], "ios-dev")["status"] == "expired"
        assert queue.audit(expired["id"])

        mismatch = queue.create(
            kind="spend",
            requester="eleven",
            summary="A paid read, not a trade",
            payload={"step_id": "step-4", "mode": "paper"},
            client_id="ios-dev",
        )
        queue._execute(
            "update approvals set payload_json = ? where id = ?",
            (json.dumps({"step_id": "changed"}), mismatch["id"]),
        )
        queue._conn.commit()
        bad = client.post(
            f"/v1/approvals/{mismatch['id']}/decision",
            headers=owner,
            json={"decision": "approve", "digest": mismatch["payload_digest"]},
        )
        assert bad.status_code == 409
        assert bad.json()["error"]["code"] == "digest_mismatch"
        assert queue.get(mismatch["id"], "ios-dev")["status"] == "pending"
        assert any(item["reason"] == "digest mismatch" for item in queue.audit(mismatch["id"]))

        events = client.get("/v1/events", headers=headers).json()["data"]
        types = {item["type"] for item in events}
        assert "midplane.approval.requested" in types
        assert "midplane.approval.decided" in types
    finally:
        app.state.gateway.close()
        app.state.episodes.close()
        app.state.retrieval.close()
        app.state.ops.close()
        app.state.approvals.close()
