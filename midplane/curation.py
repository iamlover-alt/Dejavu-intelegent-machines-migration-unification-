"""Episode curation and human-acceptance policy v0.

The contract is docs/architecture/episode-curation-policy-v0.md.
MIDPLANE_EPISODE_CURATION defaults off. Evaluation is pure and fail-closed.
Curation eligibility is necessary but never sufficient: a pass here does not
authorize a training export. Qualified-lawyer sign-off, consent for faces,
voices, recordings, and likeness, and pre-export redaction still apply.
This module does not import the exporter or the trading control path.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Literal, Mapping, Sequence

import yaml
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

SCHEMA_VERSION = "curation-policy/v0"
POLICY_VERSION_DEFAULT = "curation-policy-v0"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
SOURCES = ("dev_guild", "app", "trading", "clearance")
SENSITIVE_DATA_CLASSES = ("face", "voice", "recording", "likeness")
HIGH_RISK_SOURCES = ("trading", "clearance")
CurationMode = Literal["human_required", "quality_bar", "hybrid"]
DecisionKind = Literal["accept", "reject", "hold"]
_DECISION_RANK = {"accept": 0, "hold": 1, "reject": 2}
_FROZEN = ConfigDict(extra="forbid", frozen=True)


class CurationPolicyError(ValueError):
    """The curation policy failed validation, or a policy file is unusable."""


class SourceCurationRule(BaseModel):
    model_config = _FROZEN

    mode: CurationMode
    min_quality_score: float | None = None
    borderline_min_quality_score: float | None = None
    allowed_score_versions: tuple[str, ...] = ()

    @field_validator("min_quality_score", "borderline_min_quality_score")
    @classmethod
    def _score_or_unconfirmed(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("quality threshold must be a number or null")
        score = float(value)
        if score < 0.0 or score > 1.0:
            raise ValueError("quality threshold must be in [0, 1] or null")
        return score

    @field_validator("allowed_score_versions")
    @classmethod
    def _versions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _unique_tokens(value, "allowed_score_versions", allow_empty=True)


class CurationPolicy(BaseModel):
    model_config = _FROZEN

    schema_version: str = SCHEMA_VERSION
    policy_version: str
    default_mode: CurationMode
    fail_closed: bool = True
    require_legal_signoff: bool = True
    require_redaction_passed: bool = True
    always_require_human_data_classes: tuple[str, ...] = SENSITIVE_DATA_CLASSES
    always_require_human_sources: tuple[str, ...] = HIGH_RISK_SOURCES
    allowed_score_versions: tuple[str, ...] = ()
    reviewer_allowlist: tuple[str, ...] = ()
    sources: dict[str, SourceCurationRule]

    @field_validator("schema_version")
    @classmethod
    def _schema(cls, value: str) -> str:
        if value != SCHEMA_VERSION:
            raise ValueError(f"schema_version must be {SCHEMA_VERSION}")
        return value

    @field_validator("policy_version")
    @classmethod
    def _policy_version(cls, value: str) -> str:
        return _nonempty(value, "policy_version")

    @field_validator("fail_closed", "require_legal_signoff", "require_redaction_passed")
    @classmethod
    def _must_stay_true(cls, value: bool, info) -> bool:
        if value is not True:
            raise ValueError(f"{info.field_name} must be true in v0")
        return True

    @field_validator("always_require_human_data_classes")
    @classmethod
    def _sensitive_classes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        classes = _unique_tokens(value, "always_require_human_data_classes")
        missing = [name for name in SENSITIVE_DATA_CLASSES if name not in classes]
        if missing:
            raise ValueError(
                "always_require_human_data_classes must include " + ", ".join(missing)
            )
        return classes

    @field_validator("always_require_human_sources")
    @classmethod
    def _high_risk_sources(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        sources = _unique_tokens(value, "always_require_human_sources")
        missing = [name for name in HIGH_RISK_SOURCES if name not in sources]
        if missing:
            raise ValueError("always_require_human_sources must include " + ", ".join(missing))
        return sources

    @field_validator("allowed_score_versions", "reviewer_allowlist")
    @classmethod
    def _optional_tokens(cls, value: tuple[str, ...], info) -> tuple[str, ...]:
        return _unique_tokens(value, info.field_name, allow_empty=True)

    @model_validator(mode="after")
    def _required_sources(self) -> CurationPolicy:
        missing = [name for name in SOURCES if name not in self.sources]
        if missing:
            raise ValueError("sources missing " + ", ".join(missing))
        extra = sorted(set(self.sources) - set(SOURCES))
        if extra:
            raise ValueError("unknown curation sources: " + ", ".join(extra))
        return self

    def rule_for(self, source: str) -> SourceCurationRule | None:
        return self.sources.get(source)

    def allowed_versions_for(self, rule: SourceCurationRule) -> tuple[str, ...]:
        if rule.allowed_score_versions:
            return rule.allowed_score_versions
        return self.allowed_score_versions


class CurationDecision(BaseModel):
    model_config = _FROZEN

    decision_id: str
    episode_id: str
    run_id: str
    decision: DecisionKind
    reviewer_id: str
    reason: str
    score_version: str
    policy_version: str
    decided_at: datetime

    @field_validator(
        "decision_id",
        "episode_id",
        "run_id",
        "reviewer_id",
        "reason",
        "score_version",
        "policy_version",
    )
    @classmethod
    def _required_text(cls, value: str, info) -> str:
        return _nonempty(value, info.field_name)

    @field_validator("decided_at")
    @classmethod
    def _aware_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise ValueError("decided_at must be timezone-aware")
        return value


class EpisodeCurationCandidate(BaseModel):
    model_config = _FROZEN

    episode_id: str
    run_id: str
    source: str
    quality_score: float | None = None
    score_version: str
    data_classes: tuple[str, ...] = ()
    consent_recorded: bool = False
    legal_signoff_confirmed: bool = False
    redaction_passed: bool = False

    @field_validator("episode_id", "run_id", "source", "score_version")
    @classmethod
    def _required_text(cls, value: str, info) -> str:
        return _nonempty(value, info.field_name)

    @field_validator("quality_score")
    @classmethod
    def _score(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("quality_score must be a number or null")
        score = float(value)
        if score < 0.0 or score > 1.0:
            raise ValueError("quality_score must be in [0, 1] or null")
        return score

    @field_validator("data_classes")
    @classmethod
    def _classes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _unique_tokens(value, "data_classes", allow_empty=True)


class CurationVerdict(BaseModel):
    model_config = _FROZEN

    eligible: bool
    effective_mode: CurationMode
    reasons: tuple[str, ...]
    applied_decision_id: str | None
    policy_version: str


def is_curation_enabled() -> bool:
    """True only for MIDPLANE_EPISODE_CURATION values 1, true, yes, or on.

    Comparison is case-insensitive after stripping. Missing and every other
    value leave the feature off.
    """

    raw = os.environ.get("MIDPLANE_EPISODE_CURATION", "")
    if raw is None:
        return False
    return str(raw).strip().lower() in _TRUTHY


def default_curation_policy_path() -> Path:
    return Path(__file__).resolve().parents[1] / "config" / "curation_policy.yaml"


def load_curation_policy(path: Path | None = None) -> CurationPolicy:
    """Load and validate the curation policy. Default path is config/curation_policy.yaml."""

    source = Path(path) if path is not None else default_curation_policy_path()
    if not source.is_file():
        raise CurationPolicyError(f"curation policy not found: {source}")
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise CurationPolicyError(f"curation policy not readable: {source}") from exc
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise CurationPolicyError(f"curation policy is not valid YAML: {source}") from exc
    if not isinstance(document, Mapping):
        raise CurationPolicyError("curation policy must be a mapping")
    try:
        return CurationPolicy.model_validate(document)
    except Exception as exc:
        raise CurationPolicyError(f"curation policy failed validation: {exc}") from exc


def evaluate_curation_eligibility(
    candidate: EpisodeCurationCandidate,
    decisions: Sequence[CurationDecision],
    policy: CurationPolicy,
    *,
    enabled: bool | None = None,
) -> CurationVerdict:
    """Return a fail-closed curation verdict. Pure: no I/O and no store mutation."""

    rule = policy.rule_for(candidate.source)
    effective_mode: CurationMode = rule.mode if rule is not None else policy.default_mode
    latest = _latest_valid_decision(candidate, decisions, policy)
    applied = latest.decision_id if latest is not None else None

    active = is_curation_enabled() if enabled is None else bool(enabled)
    if not active:
        return CurationVerdict(
            eligible=False,
            effective_mode=effective_mode,
            reasons=("feature_flag_disabled",),
            applied_decision_id=applied,
            policy_version=policy.policy_version,
        )

    reasons: list[str] = []
    if rule is None:
        reasons.append("unknown_source")
    if candidate.legal_signoff_confirmed is not True:
        reasons.append("legal_signoff_missing")
    if candidate.redaction_passed is not True:
        reasons.append("redaction_not_verified")

    sensitive = _sensitive_classes(candidate, policy)
    if sensitive and candidate.consent_recorded is not True:
        reasons.append("consent_not_recorded")

    human_required = (
        bool(sensitive)
        or effective_mode == "human_required"
        or (
            effective_mode == "hybrid"
            and candidate.source in policy.always_require_human_sources
        )
    )

    if latest is not None and latest.decision == "reject":
        reasons.append("human_rejected")
    elif latest is not None and latest.decision == "hold":
        reasons.append("human_hold")

    if human_required:
        if latest is None:
            reasons.append("human_accept_missing")
    elif effective_mode in {"quality_bar", "hybrid"} and rule is not None:
        reasons.extend(_quality_path_reasons(candidate, policy, rule, effective_mode, latest))

    unique = tuple(sorted(set(reasons)))
    return CurationVerdict(
        eligible=not unique,
        effective_mode=effective_mode,
        reasons=unique,
        applied_decision_id=applied,
        policy_version=policy.policy_version,
    )


def _quality_path_reasons(
    candidate: EpisodeCurationCandidate,
    policy: CurationPolicy,
    rule: SourceCurationRule,
    mode: CurationMode,
    latest: CurationDecision | None,
) -> list[str]:
    reasons: list[str] = []
    allowed = policy.allowed_versions_for(rule)
    if rule.min_quality_score is None:
        reasons.append("unconfirmed_quality_threshold")
    if mode == "hybrid" and rule.borderline_min_quality_score is None:
        reasons.append("unconfirmed_quality_threshold")
    if candidate.quality_score is None:
        reasons.append("quality_score_missing")
    if not allowed or candidate.score_version not in allowed:
        reasons.append("score_version_not_allowed")
    if reasons:
        return reasons

    score = candidate.quality_score
    assert score is not None
    high = rule.min_quality_score
    assert high is not None

    if mode == "quality_bar":
        if score < high:
            reasons.append("quality_below_threshold")
        return reasons

    borderline = rule.borderline_min_quality_score
    assert borderline is not None
    if score < borderline:
        reasons.append("quality_below_threshold")
        return reasons
    if score < high:
        if latest is None or latest.decision != "accept":
            if latest is None:
                reasons.append("human_accept_missing")
        return reasons
    return reasons


def _latest_valid_decision(
    candidate: EpisodeCurationCandidate,
    decisions: Sequence[CurationDecision],
    policy: CurationPolicy,
) -> CurationDecision | None:
    valid = [
        decision
        for decision in decisions
        if decision.episode_id == candidate.episode_id
        and decision.run_id == candidate.run_id
        and decision.score_version == candidate.score_version
        and decision.policy_version == policy.policy_version
    ]
    if not valid:
        return None
    valid.sort(
        key=lambda item: (
            item.decided_at,
            _DECISION_RANK[item.decision],
            item.decision_id,
        )
    )
    return valid[-1]


def _sensitive_classes(
    candidate: EpisodeCurationCandidate, policy: CurationPolicy
) -> tuple[str, ...]:
    required = set(policy.always_require_human_data_classes)
    return tuple(sorted(name for name in candidate.data_classes if name in required))


def _nonempty(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _unique_tokens(
    value: Sequence[str] | tuple[str, ...],
    label: str,
    *,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    if value is None:
        items: Sequence[str] = ()
    else:
        items = value
    seen: list[str] = []
    for item in items:
        token = _nonempty(item, label)
        if token in seen:
            raise ValueError(f"{label} has a duplicate {token}")
        seen.append(token)
    if not seen and not allow_empty:
        raise ValueError(f"{label} must be a non-empty list")
    return tuple(seen)
