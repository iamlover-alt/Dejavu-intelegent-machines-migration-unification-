"""Clearance handoff. Clearance keeps the workflow, the catalog, and the presets.

The ids below are a snapshot of catalog/agents.json at commit 2275b53 so the
mid-plane can reject unknown desks. They are not the workflow templates.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Protocol

from midplane.ids import new_ulid, sha256_text
from midplane.integrations.approvals import ApprovalDisabled, ApprovalQueue
from midplane.store import episode_timestamp

logger = logging.getLogger(__name__)

# Desk defaults for what a step does. A declared action is added to the default.
# It does not replace the default, and it does not remove consent or spend.
DESK_ACTION_DEFAULTS = {
    "replit": "deploy",
    "bolt": "deploy",
    "v0": "deploy",
    "opus": "post",
    "gamma": "publish",
}
# Faces, voices, recordings, and desks that can generate or alter people.
# kling, runway, and sadtalker stay here until that list is reviewed.
CONSENT_DESK_ORDER = (
    "deepswap",
    "eleven",
    "did",
    "cleanup",
    "otter",
    "sadtalker",
    "kling",
    "runway",
)
CONSENT_DESKS = frozenset(CONSENT_DESK_ORDER)
CONSENT_MODALITIES = ("face", "voice", "recording", "likeness")
CONSENT_METHODS = ("esign", "client_attestation")
# A stored consent record never sets these. The clearance output hard-codes false.
CONSENT_AUTHORIZES_TRAINING = False
CONSENT_AUTHORIZES_EXPORT = False
# A subject or scope with one of these values does not identify a person or a use.
_CONSENT_WILDCARDS = frozenset({"anyone", "anybody", "everyone", "everybody", "anything", "any", "all", "*", "whatever"})
# Reviewed desks that do not count as spend. Empty until a review adds one.
SPEND_EXEMPT: frozenset[str] = frozenset()
_ACTIONS = ("deploy", "post", "publish", "spend")

# Proposed Clearance-owned states. Not built in that repo. Documented only.
# skipped is a held or rejected step. not_executed means the transport never ran.
PROPOSED_STATES = (
    "queued",
    "running",
    "step_completed",
    "awaiting_approval",
    "completed",
    "failed",
    "skipped",
    "not_executed",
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
    """Slot for a Clearance entrypoint. It does not shell out.

    Clearance's intended order is a CLI that reads ClearanceRun JSON and writes
    events to stdout, then HTTP. Both are TBD. Gates do not fire until a
    transport actually executes steps.
    """

    def submit(self, request: ClearanceRun) -> str:
        raise ClearanceTransportUnavailable(
            "Clearance transport is TBD and owned by Clearance. "
            "Intended order: a CLI that reads ClearanceRun JSON and writes events to stdout, then HTTP. "
            "Gates do not fire until that transport executes steps."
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


@dataclass(frozen=True)
class ConsentRecord:
    """Recorded consent for one desk, subject, and scope. The digest binds it to one step."""

    agent_id: str
    subject: str
    scope: str
    recorded_by: str
    recorded_at: str
    digest: str

    def complete(self) -> bool:
        return all(
            str(getattr(self, name) or "").strip()
            for name in ("agent_id", "subject", "scope", "recorded_by", "recorded_at", "digest")
        )


class ConsentModeRefused(RuntimeError):
    """``CLEARANCE_CONSENT_MODE=warn`` is only allowed when ``MIDPLANE_ENV=test``."""


def _env_source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _warn_allowed(source: Mapping[str, str]) -> bool:
    return source.get("MIDPLANE_ENV", "").strip().lower() == "test"


def consent_mode_from_env(env: Mapping[str, str] | None = None) -> str:
    """Block until consent is recorded.

    Only ``CLEARANCE_CONSENT_MODE`` controls this. A request cannot set it.
    ``warn`` is allowed only when ``MIDPLANE_ENV=test``. Outside test it is
    treated as ``block`` and an error is logged.
    """

    source = _env_source(env)
    raw = source.get("CLEARANCE_CONSENT_MODE", "block").strip().lower()
    if raw != "warn":
        return "block"
    if _warn_allowed(source):
        return "warn"
    logger.error(
        "CLEARANCE_CONSENT_MODE=warn is refused outside MIDPLANE_ENV=test; treating it as block"
    )
    return "block"


def refuse_consent_warn_outside_test(env: Mapping[str, str] | None = None) -> None:
    """Startup check. ``warn`` must not boot outside the test environment."""

    source = _env_source(env)
    raw = source.get("CLEARANCE_CONSENT_MODE", "block").strip().lower()
    if raw == "warn" and not _warn_allowed(source):
        raise ConsentModeRefused(
            "CLEARANCE_CONSENT_MODE=warn is refused outside MIDPLANE_ENV=test."
        )


def classify_step(
    agent_id: str,
    *,
    action: str | None = None,
    public_share: bool = False,
    calls_vendor_api: bool = False,
    uses_credits: bool = False,
) -> dict:
    """Classify what this step does. A declared action is added to the desk default."""

    actions: list[str] = []
    reasons: list[str] = []
    if agent_id == "notion" and public_share:
        actions.append("publish")
        reasons.append("notion page is shared publicly")
    else:
        default = DESK_ACTION_DEFAULTS.get(agent_id)
        if default:
            actions.append(default)
            reasons.append(f"desk default for {agent_id}")
    declared = (action or "").strip().lower()
    if declared in _ACTIONS and declared not in actions:
        actions.append(declared)
        reasons.append("step action")
    vendor = agent_id in known_agent_ids() or calls_vendor_api or uses_credits
    if vendor and agent_id not in SPEND_EXEMPT and "spend" not in actions:
        actions.append("spend")
        reasons.append("vendor call counts as spend until a reviewed allowlist exempts it")
    needs_consent = agent_id in CONSENT_DESKS
    if needs_consent:
        reasons.append("touches a face, voice, or recording")
    return {
        "agent_id": agent_id,
        "actions": actions,
        "needs_consent": needs_consent,
        "reasons": reasons,
    }


def proposed_state_for_decision(decision: str) -> str:
    """A rejected step is skipped. Clearance still owns the state machine."""

    if decision == "reject":
        return "skipped"
    if decision == "approve":
        return "step_completed"
    raise ValueError("decision must be approve or reject")


class ConsentRecorder(Protocol):
    def lookup(self, *, agent_id: str, digest: str, subject: str, scope: str) -> ConsentRecord | None:
        """Return a verified consent record for this agent, digest, subject, and scope."""


def consent_wildcard(value: str) -> bool:
    return value.strip().lower() in _CONSENT_WILDCARDS


def _declared_modalities(flags: Mapping) -> tuple[str, ...]:
    """Modalities named on the step. ``modality`` and ``modalities`` are one set."""

    items: list[object] = []
    raw_many = flags.get("modalities")
    raw_one = flags.get("modality")
    if isinstance(raw_many, str):
        items.append(raw_many)
    elif isinstance(raw_many, (list, tuple)):
        items.extend(raw_many)
    if isinstance(raw_one, (list, tuple)):
        items.extend(raw_one)
    elif raw_one is not None:
        items.append(raw_one)
    found: list[str] = []
    for item in items:
        text = str(item or "").strip().lower()
        if text and text not in found:
            found.append(text)
    return tuple(found)


def consent_declaration(
    flags: Mapping,
) -> tuple[tuple[str, ...], str, tuple[str, ...], str | None, str | None]:
    """Subjects, one scope, the modality set, and the consent-text version.

    The set is ``face``, ``voice``, ``recording``, and ``likeness`` as separate
    types. A step may require more than one. A store-backed recorder requires
    a row for every named type and the named text version. The test double
    does not. A wildcard is refused here, before any recorder is asked.
    """

    raw = flags.get("subjects", flags.get("subject"))
    if isinstance(raw, str):
        subjects = (raw.strip(),) if raw.strip() else ()
    elif isinstance(raw, (list, tuple)):
        subjects = tuple(str(item).strip() for item in raw if str(item).strip())
    else:
        subjects = ()
    scope = str(flags.get("scope") or "").strip()
    modalities = _declared_modalities(flags)
    raw_version = flags.get("consent_text_version")
    if raw_version is None or not str(raw_version).strip():
        text_version = None
    else:
        text_version = str(raw_version).strip()
    if not subjects or not scope:
        return subjects, scope, modalities, text_version, "a consent-gated step must declare its subject and scope"
    wildcard = any(consent_wildcard(item) for item in subjects) or consent_wildcard(scope)
    if any(consent_wildcard(item) for item in modalities):
        wildcard = True
    if text_version is not None and consent_wildcard(text_version):
        wildcard = True
    if wildcard:
        return subjects, scope, modalities, text_version, "consent subject and scope cannot be a wildcard"
    return subjects, scope, modalities, text_version, None


class FakeConsentRecorder:
    """Test double. A missing recorder fails closed; this one is passed in by tests.

    A record matches only when agent, digest, subject, and scope are all equal.
    A blank or wildcard subject or scope never matches.
    """

    def __init__(self, records: tuple[ConsentRecord, ...] = ()) -> None:
        self._records = tuple(records)

    def lookup(self, *, agent_id: str, digest: str, subject: str, scope: str) -> ConsentRecord | None:
        if not str(subject or "").strip() or not str(scope or "").strip():
            return None
        if consent_wildcard(subject) or consent_wildcard(scope):
            return None
        for record in self._records:
            if not record.complete():
                continue
            if consent_wildcard(record.subject) or consent_wildcard(record.scope):
                continue
            if (
                record.agent_id == agent_id
                and record.digest == digest
                and record.subject == subject
                and record.scope == scope
            ):
                return record
        return None


def _recorded_consent(
    recorder: ConsentRecorder | None,
    *,
    agent_id: str,
    digest: str,
    subject: str,
    scope: str,
) -> ConsentRecord | None:
    if recorder is None:
        return None
    record = recorder.lookup(agent_id=agent_id, digest=digest, subject=subject, scope=scope)
    if record is None:
        return None
    if record.agent_id != agent_id or record.subject != subject or record.scope != scope or record.digest != digest:
        return None
    if consent_wildcard(record.subject) or consent_wildcard(record.scope):
        return None
    return record


def _no_training_authorization() -> dict:
    """Literals. A request cannot set these, and a consent row cannot either."""

    if CONSENT_AUTHORIZES_TRAINING is not False or CONSENT_AUTHORIZES_EXPORT is not False:
        raise RuntimeError("consent cannot authorize training or export")
    return {
        "consent_authorizes_training": False,
        "consent_authorizes_export": False,
    }


def _one_subject_matches(
    recorder: ConsentRecorder,
    *,
    agent_id: str,
    digest: str,
    subject: str,
    scope: str,
    modality: str | None,
    consent_text_version: str | None,
) -> bool:
    """Store recorders answer ``verify_for_step``. The test double stays digest-bound.

    A store error, a wildcard, a missing text version, or a modality outside
    the four names does not let the step through.
    """

    verify = getattr(recorder, "verify_for_step", None)
    if callable(verify):
        try:
            return (
                verify(
                    agent_id=agent_id,
                    subject=subject,
                    scope=scope,
                    modality=modality,
                    consent_text_version=consent_text_version,
                )
                is not None
            )
        except Exception:
            logger.exception("consent verify failed closed for %s", agent_id)
            return False
    if modality is not None and modality not in CONSENT_MODALITIES:
        return False
    return _recorded_consent(recorder, agent_id=agent_id, digest=digest, subject=subject, scope=scope) is not None


def _all_subjects_match(
    recorder: ConsentRecorder | None,
    *,
    agent_id: str,
    digest: str,
    subjects: tuple[str, ...],
    scope: str,
    modalities: tuple[str, ...],
    consent_text_version: str | None,
) -> bool:
    """Every subject needs an active row for every required modality."""

    if recorder is None or not subjects:
        return False
    required: tuple[str | None, ...] = modalities if modalities else (None,)
    matched = True
    for subject in subjects:
        for modality in required:
            if not _one_subject_matches(
                recorder,
                agent_id=agent_id,
                digest=digest,
                subject=subject,
                scope=scope,
                modality=modality,
                consent_text_version=consent_text_version,
            ):
                matched = False
    return matched


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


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
    recorder: ConsentRecorder | None = None,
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
    # Gates enforce only when the transport sets transport_executes. A request
    # cannot set the consent mode or supply consent records.
    executes = _as_bool(task.get("transport_executes"))
    mode = consent_mode_from_env()
    events: list[dict] = []
    recorded: list[dict] = []
    approval_ids: list[str] = []
    awaiting = False
    held = False
    for step in result.steps:
        step_id = new_ulid()
        digest = sha256_text(step.handoff)
        flags = dict((task.get("step_actions") or {}).get(step.agent_id) or {})
        classification = classify_step(
            step.agent_id,
            action=flags.get("action"),
            public_share=_as_bool(flags.get("public_share")),
            calls_vendor_api=_as_bool(flags.get("calls_vendor_api")),
            uses_credits=_as_bool(flags.get("uses_credits")),
        )
        step_state = "not_executed"
        step_approval_ids: list[str] = []
        warning = None
        if not executes:
            step_state = "not_executed"
        elif held:
            step_state = "skipped"
        else:
            step_state = "step_completed"
            if classification["needs_consent"]:
                subjects, scope, modalities, text_version, binding_error = consent_declaration(flags)
                if binding_error:
                    return _failed(events, recorded, f"{step.agent_id}: {binding_error}")
                matched = _all_subjects_match(
                    recorder,
                    agent_id=step.agent_id,
                    digest=digest,
                    subjects=subjects,
                    scope=scope,
                    modalities=modalities,
                    consent_text_version=text_version,
                )
                if not matched:
                    if recorder is None or mode == "block":
                        step_state = "skipped"
                        held = True
                    else:
                        warning = "consent was not recorded; CLEARANCE_CONSENT_MODE=warn does not hold the step"
            if step_state != "skipped" and classification["actions"]:
                if approvals is None or not approvals_enabled:
                    return _failed(
                        events,
                        recorded,
                        "MIDPLANE_APPROVALS is off. The step was not approved and was not executed.",
                    )
                try:
                    for kind in classification["actions"]:
                        created = approvals.create(
                            kind=kind,
                            requester=step.agent_id,
                            summary=step.title,
                            payload={
                                "agent_id": step.agent_id,
                                "step_id": step_id,
                                "handoff_digest": digest,
                                "kind": kind,
                            },
                            client_id=client_id,
                            run_id=run_id,
                            episode_id=run_id,
                            trace_id=step_id,
                        )
                        step_approval_ids.append(created["id"])
                except ApprovalDisabled as exc:
                    return _failed(events, recorded, str(exc))
                approval_ids.extend(step_approval_ids)
                awaiting = True
                step_state = "awaiting_approval"
        events.append(
            {
                "node": "clearance",
                "event": "step",
                "agent_id": step.agent_id,
                "title": step.title,
                "handoff_digest": digest,
                "step_id": step_id,
                "trace_id": step_id,
                "outcome": step_state,
                "proposed_state": step_state,
                "at": episode_timestamp(),
            }
        )
        recorded.append(
            {
                "agent_id": step.agent_id,
                "title": step.title,
                "handoff_digest": digest,
                "step_id": step_id,
                "actions": list(classification["actions"]),
                "needs_consent": classification["needs_consent"],
                "classification_reasons": list(classification["reasons"]),
                "proposed_state": step_state,
                "approval_ids": step_approval_ids,
                "consent_warning": warning,
            }
        )
    if not executes:
        proposed = "not_executed"
        gate_status = "not_enforced"
    elif held:
        proposed = "skipped"
        gate_status = "enforced"
    elif awaiting:
        proposed = "awaiting_approval"
        gate_status = "enforced"
    else:
        proposed = "completed"
        gate_status = "enforced"
    output = {
        "proposed_state": proposed,
        "gate_status": gate_status,
        "state_owner": "clearance",
        "states_built": False,
        "states": list(PROPOSED_STATES),
        "gates_applied": executes,
        "consent_mode": mode,
        "consent_mode_default": "block",
        "steps": recorded,
        "files": [{"path": item.path, "content_digest": sha256_text(item.content)} for item in result.files],
        "transport": "tbd",
        "transport_order": ["cli-stdout", "http"],
        "approval_ids": approval_ids,
    }
    output.update(_no_training_authorization())
    run_outcome = "not_executed" if not executes else "success"
    return ClearanceExecution(output=output, step_events=tuple(events), error=None, outcome=run_outcome)


def _failed(events: list[dict], recorded: list[dict], message: str) -> ClearanceExecution:
    return ClearanceExecution(
        output={
            "proposed_state": "failed",
            "state_owner": "clearance",
            "states_built": False,
            "steps": recorded,
            "files": [],
            "transport": "tbd",
            "consent_authorizes_training": False,
            "consent_authorizes_export": False,
        },
        step_events=tuple(events),
        error=message,
        outcome="error",
    )
