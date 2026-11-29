"""CloudEvents for Neutral Ops / Rail. The emitter stays off until a URL is set.

Nothing in this module opens a socket unless ``post`` is called on the urllib
transport. Tests pass a fake transport and leave the URL empty.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Mapping, Protocol

from midplane.ids import new_ulid
from midplane.store import episode_timestamp

CONTRACT_VERSION = "0.1.0"
DATA_SCHEMA_URI = "https://schemas.midplane.local/ops-event/v0"
SOURCE = "midplane/gateway"
# Documented Rail ingest URL. Not used unless MIDPLANE_RAIL_EVENTS_URL is set.
DOCUMENTED_RAIL_EVENTS_URL = "https://rail-ops-hub.fly.dev/api/events/mid-plane"
SIGNATURE_SKEW_SECONDS = 300

EVENT_TYPES = (
    "midplane.health.changed",
    "midplane.readiness.changed",
    "midplane.run.started",
    "midplane.run.completed",
    "midplane.run.not_executed",
    "midplane.run.failed",
    "midplane.contract.drift_detected",
    "midplane.contract.drift_resolved",
    "midplane.approval.requested",
    "midplane.approval.decided",
)
SEVERITIES = ("info", "warn", "critical")


def rail_events_url(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    return source.get("MIDPLANE_RAIL_EVENTS_URL", "").strip()


def event_bytes(event: Mapping) -> bytes:
    return json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def rail_signature(secret: str, body: bytes, timestamp: int) -> str:
    """HMAC-SHA256 over ``<unix>.<raw body>``. The hex digest is ``v1``."""

    message = f"{int(timestamp)}.".encode() + body
    digest = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return f"t={int(timestamp)},v1={digest}"


def signature_timestamp_fresh(timestamp: int, now: int, skew_seconds: int = SIGNATURE_SKEW_SECONDS) -> bool:
    """Rail rejects signatures whose timestamp is more than five minutes off."""

    return abs(int(now) - int(timestamp)) <= skew_seconds


def rail_headers(secret: str, token: str, body: bytes, timestamp: int) -> dict[str, str]:
    return {
        "Content-Type": "application/cloudevents+json",
        "Authorization": f"Bearer {token}",
        "X-Rail-Signature": rail_signature(secret, body, timestamp),
    }


def cloud_event(
    *,
    type: str,
    severity: str,
    subject: str,
    data: Mapping,
    episode_id: str | None = None,
    trace_id: str | None = None,
    source: str = SOURCE,
    event_id: str | None = None,
    now: str | None = None,
) -> dict:
    if type not in EVENT_TYPES:
        raise ValueError(f"unknown ops event type: {type}")
    if severity not in SEVERITIES:
        raise ValueError(f"unknown severity: {severity}")
    event = {
        "specversion": "1.0",
        "id": event_id or new_ulid(),
        "type": type,
        "source": source,
        "time": now or episode_timestamp(),
        "severity": severity,
        "subject": subject,
        "data": dict(data),
        "dataschema": DATA_SCHEMA_URI,
        "contractversion": CONTRACT_VERSION,
    }
    if episode_id:
        event["episodeid"] = episode_id
    if trace_id:
        event["traceid"] = trace_id
    return event


class RailTransport(Protocol):
    def post(self, url: str, body: bytes, headers: Mapping[str, str]) -> int:
        """Return the HTTP status. 202 means Rail accepted the id."""


@dataclass
class UrllibRailTransport:
    """Real POST. Constructed only when a pump runs with a configured URL."""

    timeout: float = 10.0

    def post(self, url: str, body: bytes, headers: Mapping[str, str]) -> int:
        request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return int(response.status)
        except urllib.error.HTTPError as exc:
            return int(exc.code)


def credentials_from_env(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    source = os.environ if env is None else env
    return source.get("MIDPLANE_RAIL_TOKEN", ""), source.get("MIDPLANE_RAIL_SIGNING_SECRET", "")
