"""Gated-step approval queue. It records decisions and does not execute them.

Real-money trading and brokerage actions are rejected at creation. The HTTP
decision route fails closed unless an owner verifier is configured.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Mapping, Protocol

from midplane.ids import canonical_json, new_ulid, payload_digest
from midplane.integrations.rail import cloud_event
from midplane.store import episode_timestamp

ALLOWED_KINDS = ("publish", "deploy", "post", "spend", "other")
STATUSES = ("pending", "approved", "rejected", "expired", "executed")
_TRADING_MESSAGE = (
    "Real-money trading and brokerage actions cannot be approved through this queue. "
    "They require separate hard external controls."
)
_TRADING_KINDS = {
    "trading",
    "trade",
    "broker",
    "brokerage",
    "live_money",
    "real_money",
    "money_movement",
}
_PAYLOAD_MARKERS = (
    "real_money",
    "broker",
    "brokerage",
    "alpaca",
    "binance",
    "ccxt",
    "oanda",
    "live order",
    "live_order",
)

SQLITE_DDL = """
create table if not exists approvals (
  id text primary key,
  kind text not null,
  requester text not null,
  run_id text,
  episode_id text,
  trace_id text,
  summary text not null,
  payload_json text not null,
  payload_digest text not null,
  status text not null check (status in ('pending', 'approved', 'rejected', 'expired', 'executed')),
  created_at text not null,
  expires_at text not null,
  decided_at text,
  client_id text not null
);

create table if not exists approval_audit (
  id text primary key,
  approval_id text not null,
  actor text not null,
  client_id text not null,
  device_id text,
  at text not null,
  decision text not null,
  reason text,
  digest text not null
);
"""

POSTGRES_DDL = SQLITE_DDL


def approvals_enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get("MIDPLANE_APPROVALS", "").strip().lower() in {"1", "true", "yes", "on"}


class ApprovalDisabled(RuntimeError):
    """The queue is off. The step was not approved and was not executed."""


class ApprovalForbidden(PermissionError):
    """Creation refused. Trading and brokerage never enter the queue."""


class ApprovalConflict(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class OwnerPrincipal:
    owner_id: str
    device_id: str
    client_id: str
    role: str = "owner"


class ApprovalVerifier(Protocol):
    def verify(self, credential: str, *, client_id: str) -> OwnerPrincipal | None:
        """Return an owner principal, or None.

        TODO: replace the test double with device-bound auth (a device key or
        Sign in with Apple). An agent relaying someone else's approval must
        not verify as role=owner.
        """


class FakeOwnerVerifier:
    """Test double. Refuses to construct unless MIDPLANE_ENV=test."""

    def __init__(
        self,
        token: str = "owner-token",
        *,
        owner_id: str = "owner-1",
        device_id: str = "device-1",
        client_id: str = "ios-dev",
        role: str = "owner",
    ) -> None:
        if os.environ.get("MIDPLANE_ENV", "").strip().lower() != "test":
            raise RuntimeError("FakeOwnerVerifier is for tests only. Set MIDPLANE_ENV=test.")
        self.token = token
        self.owner_id = owner_id
        self.device_id = device_id
        self.client_id = client_id
        self.role = role

    def verify(self, credential: str, *, client_id: str) -> OwnerPrincipal | None:
        if credential != self.token or client_id != self.client_id:
            return None
        return OwnerPrincipal(
            owner_id=self.owner_id,
            device_id=self.device_id,
            client_id=client_id,
            role=self.role,
        )


def trading_action(kind: str, payload: Mapping) -> bool:
    lowered = kind.strip().lower().replace("-", "_")
    if lowered in _TRADING_KINDS or "broker" in lowered or lowered.startswith("trad"):
        return True
    if payload.get("real_money") is True:
        return True
    if str(payload.get("mode", "")).strip().lower() in {"live", "real"}:
        return True
    blob = canonical_json(dict(payload)).lower()
    return any(marker in blob for marker in _PAYLOAD_MARKERS)


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class ApprovalQueue:
    def __init__(self, url: str, *, enabled: bool = False, ops=None) -> None:
        self.url = url
        self.enabled = enabled
        self.ops = ops
        self._lock = threading.RLock()
        self._conn, self.dialect = _connect(url)
        ddl = SQLITE_DDL if self.dialect == "sqlite" else POSTGRES_DDL
        if self.dialect == "sqlite":
            self._conn.executescript(ddl)
        else:
            for statement in ddl.split(";"):
                sql = statement.strip()
                if sql:
                    self._conn.execute(sql)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def _execute(self, sql: str, params: tuple = ()):
        statement = sql if self.dialect == "sqlite" else sql.replace("?", "%s")
        return self._conn.execute(statement, params)

    def create(
        self,
        *,
        kind: str,
        requester: str,
        summary: str,
        payload: Mapping,
        client_id: str,
        run_id: str | None = None,
        episode_id: str | None = None,
        trace_id: str | None = None,
        expires_at: str | None = None,
        ttl_seconds: int = 86400,
    ) -> dict:
        if trading_action(kind, payload):
            raise ApprovalForbidden(_TRADING_MESSAGE)
        if kind not in ALLOWED_KINDS:
            raise ApprovalForbidden(f"kind must be one of: {', '.join(ALLOWED_KINDS)}")
        if not self.enabled:
            raise ApprovalDisabled(
                "MIDPLANE_APPROVALS is off. The step was not approved and was not executed."
            )
        created = episode_timestamp()
        expiry = expires_at or _format_time(_parse_time(created) + timedelta(seconds=ttl_seconds))
        body = dict(payload)
        digest = payload_digest(body)
        approval_id = new_ulid()
        with self._lock:
            self._execute(
                """
                insert into approvals (
                  id, kind, requester, run_id, episode_id, trace_id, summary,
                  payload_json, payload_digest, status, created_at, expires_at,
                  decided_at, client_id
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, null, ?)
                """,
                (
                    approval_id,
                    kind,
                    requester,
                    run_id,
                    episode_id,
                    trace_id,
                    summary,
                    canonical_json(body),
                    digest,
                    created,
                    expiry,
                    client_id,
                ),
            )
            self._conn.commit()
        record = self.get(approval_id, client_id)
        assert record is not None
        self._emit(
            "midplane.approval.requested",
            "info",
            approval_id,
            {"approval_id": approval_id, "kind": kind, "status": "pending", "summary": summary},
            episode_id=episode_id,
            trace_id=trace_id,
        )
        return record

    def get(self, approval_id: str, client_id: str) -> dict | None:
        with self._lock:
            self._expire_locked(approval_id, client_id)
            row = self._execute(
                "select * from approvals where id = ? and client_id = ?",
                (approval_id, client_id),
            ).fetchone()
        if row is None:
            return None
        return _approval_dict(row)

    def list_approvals(
        self,
        *,
        client_id: str,
        status: str = "pending",
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[dict], str | None]:
        if status not in STATUSES:
            raise ValueError("status must be pending, approved, rejected, expired, or executed")
        with self._lock:
            self._expire_pending_locked(client_id)
            params: list = [client_id, status]
            sql = "select * from approvals where client_id = ? and status = ?"
            if cursor:
                sql += " and id < ?"
                params.append(cursor)
            sql += " order by id desc limit ?"
            params.append(limit + 1)
            rows = self._execute(sql, tuple(params)).fetchall()
        page = rows[:limit]
        records = [_approval_dict(row) for row in page]
        next_cursor = records[-1]["id"] if len(rows) > limit and records else None
        return records, next_cursor

    def decide(
        self,
        approval_id: str,
        *,
        decision: str,
        principal: OwnerPrincipal,
        reason: str | None = None,
        digest: str | None = None,
    ) -> dict:
        if decision not in {"approve", "reject"}:
            raise ApprovalConflict("validation_error", "decision must be approve or reject")
        if principal.role != "owner":
            raise ApprovalForbidden("An agent cannot approve a gated step. Approval relayed by an agent never counts.")
        with self._lock:
            self._expire_locked(approval_id, principal.client_id)
            row = self._execute(
                "select * from approvals where id = ? and client_id = ?",
                (approval_id, principal.client_id),
            ).fetchone()
            if row is None:
                raise ApprovalConflict("not_found", "Approval not found.")
            record = _approval_dict(row)
            if record["status"] == "expired":
                self._audit_locked(record, principal, "reject", reason or "step expired")
                self._conn.commit()
                raise ApprovalConflict("approval_expired", "The gated step has expired.")
            if record["status"] != "pending":
                raise ApprovalConflict("approval_closed", f"The step is already {record['status']}.")
            recomputed = payload_digest(json.loads(record["payload_json"]))
            if recomputed != record["payload_digest"] or (digest is not None and digest != record["payload_digest"]):
                self._audit_locked(record, principal, "reject", reason or "digest mismatch")
                self._conn.commit()
                raise ApprovalConflict(
                    "digest_mismatch",
                    "The payload digest does not match the step that was requested.",
                )
            status = "approved" if decision == "approve" else "rejected"
            decided_at = episode_timestamp()
            self._execute(
                "update approvals set status = ?, decided_at = ? where id = ?",
                (status, decided_at, approval_id),
            )
            self._audit_locked(record, principal, decision, reason)
            self._conn.commit()
        updated = self.get(approval_id, principal.client_id)
        assert updated is not None
        severity = "info" if decision == "approve" else "warn"
        self._emit(
            "midplane.approval.decided",
            severity,
            approval_id,
            {
                "approval_id": approval_id,
                "kind": updated["kind"],
                "status": status,
                "decision": decision,
            },
            episode_id=updated.get("episode_id"),
            trace_id=updated.get("trace_id"),
        )
        return updated

    def mark_executed(self, approval_id: str, *, client_id: str, digest: str) -> dict:
        """Record that the owner executed the approved payload. This does not run it."""

        with self._lock:
            row = self._execute(
                "select * from approvals where id = ? and client_id = ?",
                (approval_id, client_id),
            ).fetchone()
            if row is None:
                raise ApprovalConflict("not_found", "Approval not found.")
            record = _approval_dict(row)
            if record["status"] != "approved":
                raise ApprovalConflict("approval_closed", "Only an approved step can be marked executed.")
            if digest != record["payload_digest"]:
                raise ApprovalConflict("digest_mismatch", "The owner digest does not match the approved payload.")
            self._execute("update approvals set status = 'executed' where id = ?", (approval_id,))
            self._conn.commit()
        updated = self.get(approval_id, client_id)
        assert updated is not None
        return updated

    def audit(self, approval_id: str) -> list[dict]:
        with self._lock:
            rows = self._execute(
                "select * from approval_audit where approval_id = ? order by at asc, id asc",
                (approval_id,),
            ).fetchall()
        return [_audit_dict(row) for row in rows]

    def _expire_pending_locked(self, client_id: str) -> None:
        rows = self._execute(
            "select id from approvals where client_id = ? and status = 'pending'",
            (client_id,),
        ).fetchall()
        for row in rows:
            self._expire_locked(str(row["id"]), client_id)

    def _expire_locked(self, approval_id: str, client_id: str) -> None:
        row = self._execute(
            "select status, expires_at from approvals where id = ? and client_id = ?",
            (approval_id, client_id),
        ).fetchone()
        if row is None or row["status"] != "pending":
            return
        if _parse_time(str(row["expires_at"])) <= datetime.now(timezone.utc):
            self._execute("update approvals set status = 'expired' where id = ?", (approval_id,))
            self._conn.commit()

    def _audit_locked(self, record: dict, principal: OwnerPrincipal, decision: str, reason: str | None) -> None:
        self._execute(
            """
            insert into approval_audit (
              id, approval_id, actor, client_id, device_id, at, decision, reason, digest
            ) values (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_ulid(),
                record["id"],
                principal.owner_id,
                principal.client_id,
                principal.device_id,
                episode_timestamp(),
                decision,
                reason,
                record["payload_digest"],
            ),
        )

    def _emit(self, event_type: str, severity: str, subject: str, data: dict, *, episode_id, trace_id) -> None:
        if self.ops is None:
            return
        self.ops.append(
            cloud_event(
                type=event_type,
                severity=severity,
                subject=subject,
                data=data,
                episode_id=episode_id,
                trace_id=trace_id,
            )
        )


def _connect(url: str):
    from midplane.ops.outbox import _connect as connect

    return connect(url)


def _approval_dict(row) -> dict:
    data = dict(row) if not isinstance(row, sqlite3.Row) else {key: row[key] for key in row.keys()}
    return {
        "id": data["id"],
        "kind": data["kind"],
        "requester": data["requester"],
        "run_id": data["run_id"],
        "episode_id": data["episode_id"],
        "trace_id": data["trace_id"],
        "summary": data["summary"],
        "payload_json": data["payload_json"],
        "payload_digest": data["payload_digest"],
        "status": data["status"],
        "created_at": data["created_at"],
        "expires_at": data["expires_at"],
        "decided_at": data["decided_at"],
        "client_id": data["client_id"],
    }


def _audit_dict(row) -> dict:
    data = dict(row) if not isinstance(row, sqlite3.Row) else {key: row[key] for key in row.keys()}
    return {
        "id": data["id"],
        "approval_id": data["approval_id"],
        "actor": data["actor"],
        "client_id": data["client_id"],
        "device_id": data["device_id"],
        "at": data["at"],
        "decision": data["decision"],
        "reason": data["reason"],
        "digest": data["digest"],
    }
