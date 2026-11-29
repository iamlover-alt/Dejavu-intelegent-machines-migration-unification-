"""Clearance handoff. Clearance keeps the workflow, the catalog, and the presets.

The ids below are a snapshot of catalog/agents.json at commit 2275b53 so the
mid-plane can reject unknown desks. They are not the workflow templates.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from midplane.ids import new_ulid, sha256_text
from midplane.integrations.approvals import ApprovalDisabled, ApprovalQueue
from midplane.store import episode_timestamp

# Proposed gate. Clearance does not return an effect. These desks are gated
# because catalog/agents.json at 2275b53 describes a deploy, a public post,
# a published deck, or a paid external call. Clearance should confirm the set.
GATED_DESKS = {
    "replit": "deploy",
    "bolt": "deploy",
    "opus": "post",
    "gamma": "publish",
    "eleven": "spend",
    "runway": "spend",
    "suno": "spend",
    "magnific": "spend",
    "removebg": "spend",
    "did": "spend",
    "kling": "spend",
    "sadtalker": "spend",
}

# Proposed Clearance-owned states. Not built in that repo. Documented only.
PROPOSED_STATES = (
    "queued",
    "running",
    "step_completed",
    "awaiting_approval",
    "completed",
    "failed",
)


class ClearanceValidation(ValueError):
    """The mid-plane refused a ClearanceRun before calling an adapter."""


class ClearanceTransportUnavailable(RuntimeError):
    """Clearance does not yet expose an HTTP or CLI entrypoint."""


@dataclass(frozen=True)
class ClearanceRun:
    """Mirrors integration/schema.json. ``agent_ids`` is their ``agentIds``."""

    brief: str
    agent_ids: tuple[str, ...]
    commit: str | None = None

    def to_dict(self) -> dict:
        payload = {"brief": self.brief, "agent_ids": list(self.agent_ids)}
        if self.commit:
            payload["commit"] = self.commit
        return payload


@dataclass(frozen=True)
class ClearanceStep:
    agent_id: str
    title: str
    summary: str
    handoff: str
    sections: tuple[str, ...]


@dataclass(frozen=True)
class ClearanceFile:
    path: str
    content: str


@dataclass(frozen=True)
class ClearanceResult:
    steps: tuple[ClearanceStep, ...]
    files: tuple[ClearanceFile, ...]


@dataclass(frozen=True)
class ClearanceExecution:
    output: dict
    step_events: tuple[dict, ...]
    error: str | None
    outcome: str


class ClearanceAdapter(Protocol):
    def run(self, request: ClearanceRun) -> ClearanceResult:
        """Return the step array and the in-memory file list. Do not write."""


class ClearanceTransport(Protocol):
    def submit(self, request: ClearanceRun) -> str:
        """Future Clearance-owned entrypoint. TBD. Returns their run id."""


class UnavailableClearanceTransport:
    """Slot for a Clearance HTTP or CLI entrypoint. It does not shell out."""

    def submit(self, request: ClearanceRun) -> str:
        raise ClearanceTransportUnavailable(
            "Clearance has no HTTP or CLI entrypoint. The transport is TBD and owned by Clearance."
        )


class FakeClearanceAdapter:
    """Deterministic stand-in. It does not import the Clearance ESM module."""

    def run(self, request: ClearanceRun) -> ClearanceResult:
        steps = tuple(
            ClearanceStep(
                agent_id=agent_id,
                title=f"{agent_id} step {index}",
                summary=f"fake summary {index}",
                handoff=f"fake handoff {agent_id} {index}",
                sections=("Brief", "Do", "Pass forward"),
            )
            for index, agent_id in enumerate(request.agent_ids, start=1)
        )
        files = [
            ClearanceFile(path="README.md", content=f"fake readme {request.brief}"),
            ClearanceFile(path="workflow.json", content="{}"),
        ]
        files.extend(
            ClearanceFile(path=f"steps/{agent_id}.md", content=f"fake step {agent_id}")
            for agent_id in request.agent_ids
        )
        return ClearanceResult(steps=steps, files=tuple(files))


def known_agent_ids() -> frozenset[str]:
    payload = json.loads(Path(__file__).with_name("clearance_ids.json").read_text(encoding="utf-8"))
    return frozenset(str(item) for item in payload["ids"])


def parse_clearance_run(brief: str | None, agent_ids: list[str] | tuple[str, ...] | None, commit: str | None = None) -> ClearanceRun:
    text = (brief or "").strip()
    if not text:
        raise ClearanceValidation("brief is required")
    ids = [str(item).strip() for item in (agent_ids or [])]
    if not 1 <= len(ids) <= 8:
        raise ClearanceValidation("agent_ids must contain 1 to 8 ids")
    unknown = [item for item in ids if item not in known_agent_ids()]
    if unknown:
        raise ClearanceValidation("unknown clearance agent ids: " + ", ".join(unknown))
    commit_text = (commit or "").strip()
    return ClearanceRun(brief=text, agent_ids=tuple(ids), commit=commit_text or None)


def perform_clearance(
    task: dict,
    *,
    run_id: str,
    adapter: ClearanceAdapter,
    approvals: ApprovalQueue | None,
    approvals_enabled: bool,
    client_id: str,
) -> ClearanceExecution:
    """Call the adapter and record steps. Workflow logic stays in Clearance."""

    try:
        request = parse_clearance_run(task.get("brief") or task.get("instructions"), task.get("agent_ids"), task.get("commit"))
    except ClearanceValidation as exc:
        return ClearanceExecution(output={"proposed_state": "failed", "states_built": False}, step_events=(), error=str(exc), outcome="error")
    try:
        result = adapter.run(request)
    except Exception as exc:
        return ClearanceExecution(
            output={"proposed_state": "failed", "states_built": False},
            step_events=(),
            error=str(exc),
            outcome="error",
        )
    events: list[dict] = []
    recorded: list[dict] = []
    approval_ids: list[str] = []
    gated = False
    for step in result.steps:
        step_id = new_ulid()
        digest = sha256_text(step.handoff)
        kind = GATED_DESKS.get(step.agent_id)
        approval_id = None
        if kind:
            gated = True
            payload = {"agent_id": step.agent_id, "step_id": step_id, "handoff_digest": digest, "kind": kind}
            try:
                if approvals is None or not approvals_enabled:
                    raise ApprovalDisabled(
                        "MIDPLANE_APPROVALS is off. The step was not approved and was not executed."
                    )
                created = approvals.create(
                    kind=kind,
                    requester=step.agent_id,
                    summary=step.title,
                    payload=payload,
                    client_id=client_id,
                    run_id=run_id,
                    episode_id=run_id,
                    trace_id=step_id,
                )
            except ApprovalDisabled as exc:
                return _failed(events, recorded, str(exc))
            approval_id = created["id"]
            approval_ids.append(approval_id)
        events.append(
            {
                "node": "clearance",
                "event": "step",
                "agent_id": step.agent_id,
                "title": step.title,
                "handoff_digest": digest,
                "step_id": step_id,
                "trace_id": step_id,
                "outcome": "recorded",
                "at": episode_timestamp(),
            }
        )
        recorded.append(
            {
                "agent_id": step.agent_id,
                "title": step.title,
                "handoff_digest": digest,
                "step_id": step_id,
                "gated_kind": kind,
                "approval_id": approval_id,
            }
        )
    proposed = "awaiting_approval" if gated else "completed"
    output = {
        "proposed_state": proposed,
        "state_owner": "clearance",
        "states_built": False,
        "steps": recorded,
        "files": [{"path": item.path, "content_digest": sha256_text(item.content)} for item in result.files],
        "transport": "tbd",
        "approval_ids": approval_ids,
    }
    return ClearanceExecution(output=output, step_events=tuple(events), error=None, outcome="success")


def _failed(events: list[dict], recorded: list[dict], message: str) -> ClearanceExecution:
    return ClearanceExecution(
        output={
            "proposed_state": "failed",
            "state_owner": "clearance",
            "states_built": False,
            "steps": recorded,
            "files": [],
            "transport": "tbd",
        },
        step_events=tuple(events),
        error=message,
        outcome="error",
    )
