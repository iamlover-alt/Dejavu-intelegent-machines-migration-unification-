"""Train/eval split policy and frozen eval-manifest contract v0.

The contract is docs/architecture/train-eval-split-policy-v0.md.
MIDPLANE_SPLIT_POLICY_ENABLED defaults off. Assignment is pure and fail-closed.
This module governs split determinism and leakage prevention only. It does not
authorize a training export. Qualified-lawyer sign-off, consent for faces,
voices, recordings, and likeness, pre-export redaction, and curation /
human-acceptance gates still apply. Trading stays paper-only.
This module does not import the exporter or the trading control path.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

POLICY_VERSION_DEFAULT = "train-eval-split-policy-v0"
FEATURE_FLAG = "MIDPLANE_SPLIT_POLICY_ENABLED"
BUCKETS = 10_000
SOURCES = ("dev_guild", "trading", "app")
RULES = ("hash_run_id", "time_cutoff")
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_UTC = timezone.utc
_UTC_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$"
)
_POLICY_KEYS = frozenset(
    {"policy_version", "enabled_by_default", "buckets", "sources", "frozen_eval_manifest"}
)
_HASH_RULE_KEYS = frozenset({"rule", "eval_fraction", "seed"})
_TIME_RULE_KEYS = frozenset({"rule", "eval_since_utc", "paper_only"})
_MANIFEST_POLICY_KEYS = frozenset({"enforce_pinning", "fail_on_leakage"})
_MANIFEST_KEYS = frozenset({"policy_version", "run_ids", "sha256"})


class SplitPolicyError(ValueError):
    """The split policy failed validation, or an assignment cannot be made."""


@dataclass(frozen=True)
class SourceSplitRule:
    source: str
    rule: str
    eval_fraction: float | None = None
    seed: str | None = None
    eval_since_utc: str | None = None
    paper_only: bool = False


@dataclass(frozen=True)
class TrainEvalSplitPolicy:
    policy_version: str
    enabled_by_default: bool
    buckets: int
    sources: dict[str, SourceSplitRule]
    enforce_pinning: bool
    fail_on_leakage: bool

    def rule_for(self, source: str) -> SourceSplitRule:
        rule = self.sources.get(source)
        if rule is None:
            raise SplitPolicyError(f"unknown source: {source}")
        return rule

    def source_rule_summary(self) -> tuple[tuple[str, str], ...]:
        return tuple((source, self.sources[source].rule) for source in SOURCES)


@dataclass(frozen=True)
class FrozenEvalManifest:
    policy_version: str
    run_ids: tuple[str, ...]
    sha256: str

    def as_frozenset(self) -> frozenset[str]:
        return frozenset(self.run_ids)


@dataclass(frozen=True)
class SplitDecision:
    run_id: str
    source: str
    split: str
    reason: str
    rule: str
    policy_version: str


@dataclass(frozen=True)
class SplitResult:
    enabled: bool
    policy_version: str
    source_rule_summary: tuple[tuple[str, str], ...]
    train_run_ids: tuple[str, ...]
    eval_run_ids: tuple[str, ...]
    pinned_eval_run_ids: tuple[str, ...]
    manifest_sha256: str
    decisions: tuple[SplitDecision, ...]
    reason: str | None = None


def split_policy_enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    """True only for MIDPLANE_SPLIT_POLICY_ENABLED values 1, true, yes, or on.

    Comparison is case-insensitive after stripping. Missing and every other
    value, including 0 and false, leave the feature off.
    """

    source = os.environ if env is None else env
    raw = source.get(FEATURE_FLAG, "")
    if raw is None:
        return False
    return str(raw).strip().lower() in _TRUTHY


def default_split_policy_path() -> Path:
    return Path(__file__).resolve().parents[1] / "config" / "train_eval_split_policy.yaml"


def parse_utc_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 UTC timestamp. Naive, non-UTC, and malformed values fail."""

    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise SplitPolicyError("timestamp must be a non-empty UTC string")
    if _UTC_TIMESTAMP.fullmatch(value) is None:
        raise SplitPolicyError(f"timestamp is not a UTC ISO-8601 value: {value}")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise SplitPolicyError(f"timestamp is not parseable: {value}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise SplitPolicyError(f"timestamp must be UTC: {value}")
    return parsed.astimezone(_UTC)


def load_split_policy(path: str | Path | None = None) -> TrainEvalSplitPolicy:
    """Load and strictly validate config/train_eval_split_policy.yaml."""

    source = Path(path) if path is not None else default_split_policy_path()
    if not source.is_file():
        raise SplitPolicyError(f"split policy not found: {source}")
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise SplitPolicyError(f"split policy not readable: {source}") from exc
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SplitPolicyError(f"split policy is not valid YAML: {source}") from exc
    return parse_split_policy(document)


def parse_split_policy(document: object) -> TrainEvalSplitPolicy:
    if not isinstance(document, Mapping):
        raise SplitPolicyError("split policy must be a mapping")
    _reject_unknown_keys(document, _POLICY_KEYS, "split policy")
    policy_version = _nonempty_str(document.get("policy_version"), "policy_version")
    enabled_by_default = _require_false(document.get("enabled_by_default"), "enabled_by_default")
    buckets = document.get("buckets")
    if buckets != BUCKETS:
        raise SplitPolicyError(f"buckets must be {BUCKETS}")
    sources_doc = document.get("sources")
    if not isinstance(sources_doc, Mapping):
        raise SplitPolicyError("sources must be a mapping")
    extra = sorted(set(sources_doc) - set(SOURCES))
    if extra:
        raise SplitPolicyError("unknown source: " + ", ".join(extra))
    missing = [name for name in SOURCES if name not in sources_doc]
    if missing:
        raise SplitPolicyError("sources missing " + ", ".join(missing))
    sources = {
        name: _parse_source_rule(name, sources_doc[name])
        for name in SOURCES
    }
    manifest_doc = document.get("frozen_eval_manifest")
    if not isinstance(manifest_doc, Mapping):
        raise SplitPolicyError("frozen_eval_manifest must be a mapping")
    _reject_unknown_keys(manifest_doc, _MANIFEST_POLICY_KEYS, "frozen_eval_manifest")
    enforce_pinning = _require_true(manifest_doc.get("enforce_pinning"), "enforce_pinning")
    fail_on_leakage = _require_true(manifest_doc.get("fail_on_leakage"), "fail_on_leakage")
    return TrainEvalSplitPolicy(
        policy_version=policy_version,
        enabled_by_default=enabled_by_default,
        buckets=buckets,
        sources=sources,
        enforce_pinning=enforce_pinning,
        fail_on_leakage=fail_on_leakage,
    )


def hash_run_id_bucket(run_id: str, *, seed: str, buckets: int = BUCKETS) -> int:
    digest = hashlib.sha256(f"{seed}:{run_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % buckets


def is_hash_eval(run_id: str, *, eval_fraction: float, seed: str, buckets: int = BUCKETS) -> bool:
    _check_eval_fraction(eval_fraction)
    bucket = hash_run_id_bucket(run_id, seed=seed, buckets=buckets)
    return bucket < round(eval_fraction * buckets)


def assign_episode(
    episode: object,
    policy: TrainEvalSplitPolicy,
    *,
    frozen_eval_ids: Iterable[str] = frozenset(),
    time_cutoff_overrides: Mapping[str, str] | None = None,
    enabled: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> SplitDecision:
    """Assign one episode to train or eval. Disabled flag returns a no-op decision."""

    active = _flag_active(enabled, env)
    run_id, source, created_at = _episode_fields(episode, require_identity=active)
    if not active:
        return SplitDecision(
            run_id=run_id,
            source=source,
            split="disabled",
            reason="feature_flag_disabled",
            rule="",
            policy_version=policy.policy_version,
        )
    frozen = _frozen_ids(frozen_eval_ids)
    return _assign_enabled(
        run_id=run_id,
        source=source,
        created_at=created_at,
        policy=policy,
        frozen_eval_ids=frozen,
        time_cutoff_overrides=time_cutoff_overrides,
    )


def partition_episodes(
    episodes: Sequence[object],
    policy: TrainEvalSplitPolicy,
    *,
    frozen_eval_ids: Iterable[str] = frozenset(),
    time_cutoff_overrides: Mapping[str, str] | None = None,
    enabled: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> SplitResult:
    """Partition episodes into disjoint train and eval sets. Fail-closed."""

    active = _flag_active(enabled, env)
    frozen = _frozen_ids(frozen_eval_ids)
    digest = frozen_ids_digest(frozen)
    summary = policy.source_rule_summary()
    if not active:
        return SplitResult(
            enabled=False,
            policy_version=policy.policy_version,
            source_rule_summary=summary,
            train_run_ids=(),
            eval_run_ids=(),
            pinned_eval_run_ids=(),
            manifest_sha256=digest,
            decisions=(),
            reason="feature_flag_disabled",
        )

    seen: set[str] = set()
    decisions: list[SplitDecision] = []
    train_ids: list[str] = []
    eval_ids: list[str] = []
    pinned_ids: list[str] = []
    for episode in episodes:
        decision = assign_episode(
            episode,
            policy,
            frozen_eval_ids=frozen,
            time_cutoff_overrides=time_cutoff_overrides,
            enabled=True,
        )
        if decision.run_id in seen:
            raise SplitPolicyError(f"duplicate run_id: {decision.run_id}")
        seen.add(decision.run_id)
        decisions.append(decision)
        if decision.split == "eval":
            eval_ids.append(decision.run_id)
        elif decision.split == "train":
            train_ids.append(decision.run_id)
        else:
            raise SplitPolicyError(f"invalid split {decision.split} for {decision.run_id}")
        if decision.reason == "frozen_eval_manifest":
            pinned_ids.append(decision.run_id)

    train_set = set(train_ids)
    eval_set = set(eval_ids)
    if train_set & eval_set:
        raise SplitPolicyError("train and eval run_id sets overlap")
    if train_set | eval_set != seen:
        raise SplitPolicyError("split is not a partition of the input run_ids")
    leaked = sorted(frozen & train_set)
    if leaked and policy.fail_on_leakage:
        raise SplitPolicyError("frozen eval run_id leaked into train: " + ", ".join(leaked))
    missing_pins = sorted((frozen & seen) - eval_set)
    if missing_pins and policy.enforce_pinning:
        raise SplitPolicyError(
            "frozen eval run_id was not pinned to eval: " + ", ".join(missing_pins)
        )
    return SplitResult(
        enabled=True,
        policy_version=policy.policy_version,
        source_rule_summary=summary,
        train_run_ids=tuple(sorted(train_ids)),
        eval_run_ids=tuple(sorted(eval_ids)),
        pinned_eval_run_ids=tuple(sorted(pinned_ids)),
        manifest_sha256=digest,
        decisions=tuple(decisions),
        reason=None,
    )


def evaluate_split_policy(
    episodes: Sequence[object],
    policy: TrainEvalSplitPolicy | None = None,
    *,
    frozen_eval_ids: Iterable[str] = frozenset(),
    time_cutoff_overrides: Mapping[str, str] | None = None,
    enabled: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> SplitResult:
    """Flagged entrypoint. Off by default: disabled / no-op, no assignment."""

    loaded = policy if policy is not None else load_split_policy()
    return partition_episodes(
        episodes,
        loaded,
        frozen_eval_ids=frozen_eval_ids,
        time_cutoff_overrides=time_cutoff_overrides,
        enabled=enabled,
        env=env,
    )


def load_frozen_eval_manifest(path: str | Path) -> FrozenEvalManifest:
    source = Path(path)
    if not source.is_file():
        raise SplitPolicyError(f"frozen eval manifest not found: {source}")
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise SplitPolicyError(f"frozen eval manifest not readable: {source}") from exc
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SplitPolicyError(f"frozen eval manifest is not valid JSON: {source}") from exc
    return parse_frozen_eval_manifest(document)


def parse_frozen_eval_manifest(document: object) -> FrozenEvalManifest:
    if not isinstance(document, Mapping):
        raise SplitPolicyError("frozen eval manifest must be a mapping")
    _reject_unknown_keys(document, _MANIFEST_KEYS, "frozen eval manifest")
    policy_version = _nonempty_str(document.get("policy_version"), "policy_version")
    raw_ids = document.get("run_ids")
    if not isinstance(raw_ids, list):
        raise SplitPolicyError("frozen eval manifest run_ids must be a list")
    run_ids = _normalized_run_ids(raw_ids, "frozen eval manifest")
    digest = _nonempty_str(document.get("sha256"), "sha256")
    expected = manifest_digest(policy_version, run_ids)
    if digest != expected:
        raise SplitPolicyError("frozen eval manifest sha256 does not match run_ids")
    if tuple(raw_ids) != run_ids:
        raise SplitPolicyError("frozen eval manifest run_ids must be unique and sorted")
    return FrozenEvalManifest(policy_version=policy_version, run_ids=run_ids, sha256=digest)


def build_frozen_eval_manifest(
    run_ids: Iterable[str],
    *,
    policy_version: str,
    existing: FrozenEvalManifest | None = None,
) -> FrozenEvalManifest:
    """Union new eval ids with any existing frozen ids. Append-only and sorted."""

    version = _nonempty_str(policy_version, "policy_version")
    incoming = _normalized_run_ids(list(run_ids), "frozen eval manifest")
    if existing is not None:
        if existing.policy_version != version:
            raise SplitPolicyError("frozen eval manifest policy_version mismatch")
        combined = set(existing.run_ids) | set(incoming)
        if not set(existing.run_ids).issubset(combined):
            raise SplitPolicyError("frozen eval manifest is not monotonic")
    else:
        combined = set(incoming)
    ordered = tuple(sorted(combined))
    return FrozenEvalManifest(
        policy_version=version,
        run_ids=ordered,
        sha256=manifest_digest(version, ordered),
    )


def manifest_digest(policy_version: str, run_ids: Sequence[str]) -> str:
    payload = {"policy_version": policy_version, "run_ids": list(run_ids)}
    return hashlib.sha256(_canonical_json(payload).encode()).hexdigest()


def frozen_ids_digest(run_ids: Iterable[str]) -> str:
    ordered = tuple(sorted(_frozen_ids(run_ids)))
    return hashlib.sha256(_canonical_json(list(ordered)).encode()).hexdigest()


def _assign_enabled(
    *,
    run_id: str,
    source: str,
    created_at: object,
    policy: TrainEvalSplitPolicy,
    frozen_eval_ids: frozenset[str],
    time_cutoff_overrides: Mapping[str, str] | None,
) -> SplitDecision:
    rule = policy.rule_for(source)
    if policy.enforce_pinning and run_id in frozen_eval_ids:
        return SplitDecision(
            run_id=run_id,
            source=source,
            split="eval",
            reason="frozen_eval_manifest",
            rule=rule.rule,
            policy_version=policy.policy_version,
        )
    if rule.rule == "hash_run_id":
        fraction = rule.eval_fraction
        seed = rule.seed
        if fraction is None or seed is None:
            raise SplitPolicyError(f"{source} hash_run_id rule is incomplete")
        split = "eval" if is_hash_eval(
            run_id,
            eval_fraction=fraction,
            seed=seed,
            buckets=policy.buckets,
        ) else "train"
        return SplitDecision(
            run_id=run_id,
            source=source,
            split=split,
            reason="hash_run_id",
            rule=rule.rule,
            policy_version=policy.policy_version,
        )
    if rule.rule == "time_cutoff":
        cutoff = _effective_cutoff(source, rule, time_cutoff_overrides)
        created = _episode_created_at(created_at)
        split = "eval" if created >= cutoff else "train"
        return SplitDecision(
            run_id=run_id,
            source=source,
            split=split,
            reason="time_cutoff",
            rule=rule.rule,
            policy_version=policy.policy_version,
        )
    raise SplitPolicyError(f"unknown rule: {rule.rule}")


def _effective_cutoff(
    source: str,
    rule: SourceSplitRule,
    overrides: Mapping[str, str] | None,
) -> datetime:
    raw: object
    if overrides is not None and source in overrides:
        raw = overrides[source]
    else:
        raw = rule.eval_since_utc
    if raw is None or raw == "":
        raise SplitPolicyError(f"{source} eval_since_utc is unset")
    if not isinstance(raw, str):
        raise SplitPolicyError(f"{source} eval_since_utc must be a UTC timestamp")
    try:
        return parse_utc_timestamp(raw)
    except SplitPolicyError as exc:
        raise SplitPolicyError(f"{source} eval_since_utc is invalid: {raw}") from exc


def _episode_created_at(value: object) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise SplitPolicyError("created_at is missing or unparseable")
    try:
        return parse_utc_timestamp(value)
    except SplitPolicyError as exc:
        raise SplitPolicyError("created_at is missing or unparseable") from exc


def _parse_source_rule(source: str, document: object) -> SourceSplitRule:
    if not isinstance(document, Mapping):
        raise SplitPolicyError(f"{source} rule must be a mapping")
    rule = document.get("rule")
    if rule not in RULES:
        raise SplitPolicyError(f"unknown rule: {rule}")
    if rule == "hash_run_id":
        _reject_unknown_keys(document, _HASH_RULE_KEYS, f"{source} rule")
        fraction = document.get("eval_fraction")
        _check_eval_fraction(fraction)
        seed = _nonempty_str(document.get("seed"), f"{source} seed")
        return SourceSplitRule(
            source=source,
            rule=rule,
            eval_fraction=float(fraction),
            seed=seed,
        )
    _reject_unknown_keys(document, _TIME_RULE_KEYS, f"{source} rule")
    cutoff = document.get("eval_since_utc")
    if cutoff is not None:
        if not isinstance(cutoff, str):
            raise SplitPolicyError(f"{source} eval_since_utc must be a UTC timestamp or null")
        parse_utc_timestamp(cutoff)
    paper_only = document.get("paper_only", source == "trading")
    if source == "trading":
        paper_only = _require_true(paper_only, "trading paper_only")
    elif not isinstance(paper_only, bool):
        raise SplitPolicyError(f"{source} paper_only must be a bool")
    return SourceSplitRule(
        source=source,
        rule=rule,
        eval_since_utc=cutoff,
        paper_only=bool(paper_only),
    )


def _episode_fields(episode: object, *, require_identity: bool) -> tuple[str, str, object]:
    if isinstance(episode, Mapping):
        run_id = episode.get("run_id")
        source = episode.get("source")
        created_at = episode.get("created_at", "")
    else:
        run_id = getattr(episode, "run_id", None)
        source = getattr(episode, "source", None)
        created_at = getattr(episode, "created_at", "")
    if not require_identity:
        return (
            run_id if isinstance(run_id, str) else "",
            source if isinstance(source, str) else "",
            created_at,
        )
    return (
        _nonempty_str(run_id, "run_id"),
        _nonempty_str(source, "source"),
        created_at,
    )


def _flag_active(enabled: bool | None, env: Mapping[str, str] | None) -> bool:
    if enabled is None:
        return split_policy_enabled_from_env(env)
    return bool(enabled)


def _frozen_ids(values: Iterable[str]) -> frozenset[str]:
    ids: set[str] = set()
    for value in values:
        ids.add(_nonempty_str(value, "frozen eval run_id"))
    return frozenset(ids)


def _normalized_run_ids(values: Sequence[object], label: str) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        run_id = _nonempty_str(value, f"{label} run_id")
        if run_id in seen:
            raise SplitPolicyError(f"duplicate run_id: {run_id}")
        seen.add(run_id)
        ordered.append(run_id)
    return tuple(sorted(ordered))


def _check_eval_fraction(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SplitPolicyError("eval_fraction must be a number between 0 and 1")
    fraction = float(value)
    if fraction < 0.0 or fraction > 1.0:
        raise SplitPolicyError("eval_fraction must be between 0 and 1")


def _reject_unknown_keys(document: Mapping[Any, Any], allowed: frozenset[str], label: str) -> None:
    extra = sorted(str(key) for key in document if key not in allowed)
    if extra:
        raise SplitPolicyError(f"{label} has unknown keys: " + ", ".join(extra))


def _nonempty_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise SplitPolicyError(f"{label} must be a non-empty string")
    return value


def _require_true(value: object, label: str) -> bool:
    if value is not True:
        raise SplitPolicyError(f"{label} must be true in v0")
    return True


def _require_false(value: object, label: str) -> bool:
    if value is not False:
        raise SplitPolicyError(f"{label} must be false in v0")
    return False


def _canonical_json(payload: object) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
