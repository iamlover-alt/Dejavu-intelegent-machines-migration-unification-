"""Durable ops outbox. Delivery runs only when a Rail URL is configured."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from midplane.integrations.rail import (
    UrllibRailTransport,
    credentials_from_env,
    event_bytes,
    rail_headers,
)
from midplane.store import episode_timestamp

logger = logging.getLogger(__name__)

DEADLINE_SECONDS = 24 * 60 * 60
MAX_BACKOFF_SECONDS = 6 * 60 * 60

SQLITE_DDL = """
create table if not exists ops_events (
  id text primary key,
  type text not null,
  source text not null,
  time text not null,
  severity text not null,
  subject text not null,
  body_json text not null,
  status text not null check (status in ('pending', 'delivered', 'dead')),
  attempts integer not null,
  next_attempt_at text not null,
  last_error text,
  created_at text not null
);
"""

POSTGRES_DDL = """
create table if not exists ops_events (
  id text primary key,
  type text not null,
  source text not null,
  time text not null,
  severity text not null,
  subject text not null,
  body_json text not null,
  status text not null check (status in ('pending', 'delivered', 'dead')),
  attempts integer not null,
  next_attempt_at text not null,
  last_error text,
  created_at text not null
);
"""


def backoff_seconds(attempts: int) -> int:
    """Exponential delay after a failed attempt. ``attempts`` starts at 1."""

    power = max(attempts, 1) - 1
    return min(2**power, MAX_BACKOFF_SECONDS)


def _parse_time(value: str) -> datetime:
    text = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class OpsOutbox:
    def __init__(self, url: str, events_url: str = "") -> None:
        self.url = url
        self.events_url = events_url.strip()
        self._lock = threading.RLock()
        self._conn, self.dialect = _connect(url)
        if self.dialect == "sqlite":
            self._conn.executescript(SQLITE_DDL)
        else:
            for statement in POSTGRES_DDL.split(";"):
                sql = statement.strip()
                if sql:
                    self._conn.execute(sql)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def _execute(self, sql: str, params: tuple = ()) -> Any:
        statement = sql if self.dialect == "sqlite" else sql.replace("?", "%s")
        return self._conn.execute(statement, params)

    def append(self, event: Mapping) -> dict:
        body = dict(event)
        raw = event_bytes(body).decode()
        created = str(body.get("time") or episode_timestamp())
        with self._lock:
            self._execute(
                """
                insert into ops_events (
                  id, type, source, time, severity, subject, body_json,
                  status, attempts, next_attempt_at, last_error, created_at
                ) values (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, null, ?)
                """,
                (
                    body["id"],
                    body["type"],
                    body["source"],
                    body["time"],
                    body["severity"],
                    body["subject"],
                    raw,
                    created,
                    created,
                ),
            )
            self._conn.commit()
        return body

    def get(self, event_id: str) -> dict | None:
        with self._lock:
            row = self._execute("select * from ops_events where id = ?", (event_id,)).fetchone()
        if row is None:
            return None
        return _row_dict(row)

    def list_after(self, after: str | None, limit: int) -> tuple[list[dict], str | None]:
        params: list = []
        sql = "select body_json, id from ops_events"
        if after:
            sql += " where id > ?"
            params.append(after)
        sql += " order by id asc limit ?"
        params.append(limit + 1)
        with self._lock:
            rows = self._execute(sql, tuple(params)).fetchall()
        page = rows[:limit]
        events = [json.loads(row["body_json"]) for row in page]
        next_cursor = page[-1]["id"] if len(rows) > limit and page else None
        return events, next_cursor

    def pending_count(self) -> int:
        with self._lock:
            row = self._execute("select count(*) as n from ops_events where status = 'pending'").fetchone()
        return int(row["n"])

    def pump(self, *, transport=None, now: datetime | None = None, env: Mapping[str, str] | None = None) -> dict:
        """Deliver pending rows. An empty URL returns without calling transport."""

        if not self.events_url:
            return {"disabled": True, "delivered": 0, "failed": 0, "dead": 0}
        token, secret = credentials_from_env(env)
        if not token or not secret:
            logger.info("ops pump skipped: rail credentials are not configured")
            return {"disabled": True, "delivered": 0, "failed": 0, "dead": 0, "reason": "credentials"}
        clock = now or datetime.now(timezone.utc)
        sender = transport if transport is not None else UrllibRailTransport()
        delivered = failed = dead = 0
        with self._lock:
            rows = self._execute(
                "select * from ops_events where status = 'pending' order by id asc"
            ).fetchall()
            for row in rows:
                created = _parse_time(str(row["created_at"]))
                age = (clock - created).total_seconds()
                if age >= DEADLINE_SECONDS:
                    self._mark(str(row["id"]), status="dead", attempts=int(row["attempts"]), error="retry window elapsed")
                    dead += 1
                    continue
                due = _parse_time(str(row["next_attempt_at"]))
                if due > clock:
                    continue
                body = str(row["body_json"]).encode()
                timestamp = int(clock.timestamp())
                headers = rail_headers(secret, token, body, timestamp)
                try:
                    status = int(sender.post(self.events_url, body, headers))
                except Exception:
                    logger.info("ops event %s transport failed", row["id"])
                    self._schedule_retry(row, clock, "transport failed")
                    failed += 1
                    continue
                if status == 202:
                    self._mark(str(row["id"]), status="delivered", attempts=int(row["attempts"]) + 1, error=None)
                    delivered += 1
                    logger.info("ops event %s accepted", row["id"])
                else:
                    logger.info("ops event %s status %s", row["id"], status)
                    self._schedule_retry(row, clock, f"HTTP {status}")
                    failed += 1
            self._conn.commit()
        return {"disabled": False, "delivered": delivered, "failed": failed, "dead": dead}

    def _schedule_retry(self, row, clock: datetime, error: str) -> None:
        attempts = int(row["attempts"]) + 1
        delay = backoff_seconds(attempts)
        nxt = _format_time(clock + timedelta(seconds=delay))
        self._mark(str(row["id"]), status="pending", attempts=attempts, error=error, next_attempt=nxt)

    def _mark(self, event_id: str, *, status: str, attempts: int, error: str | None, next_attempt: str | None = None) -> None:
        if next_attempt is None:
            self._execute(
                "update ops_events set status = ?, attempts = ?, last_error = ? where id = ?",
                (status, attempts, error, event_id),
            )
        else:
            self._execute(
                """
                update ops_events
                set status = ?, attempts = ?, last_error = ?, next_attempt_at = ?
                where id = ?
                """,
                (status, attempts, error, next_attempt, event_id),
            )


def _connect(url: str):
    if url.startswith("sqlite:///"):
        path = url[len("sqlite:///") :]
        conn = sqlite3.connect(":memory:" if path == ":memory:" else path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn, "sqlite"
    if url.startswith("postgres://") or url.startswith("postgresql://"):
        try:
            import psycopg
        except ImportError as exc:
            raise RuntimeError("Postgres requires the postgres extra: pip install 'midplane[postgres]'") from exc
        conn = psycopg.connect(url)
        conn.row_factory = psycopg.rows.dict_row
        return conn, "postgres"
    raise ValueError("database URL must be sqlite:///... or a postgres URL")


def _row_dict(row) -> dict:
    if isinstance(row, sqlite3.Row):
        return {key: row[key] for key in row.keys()}
    return dict(row)
