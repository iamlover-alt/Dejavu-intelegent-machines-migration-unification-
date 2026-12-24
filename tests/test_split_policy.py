"""Train/eval split policy and frozen eval-manifest contract v0."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
import yaml

from midplane.export import is_eval
from midplane.split_policy import (
    FrozenEvalManifest,
    SplitPolicyError,
    assign_episode,
    build_frozen_eval_manifest,
    evaluate_split_policy,
    load_frozen_eval_manifest,
    load_split_policy,
    parse_split_policy,
    parse_utc_timestamp,
    partition_episodes,
    split_policy_enabled_from_env,
)
from midplane.store import Episode

ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "config" / "train_eval_split_policy.yaml"
SPEC_PATH = ROOT / "docs" / "architecture" / "train-eval-split-policy-v0.md"
MODULE_PATH = ROOT / "midplane" / "split_policy.py"
EXPORT_PATH = ROOT / "midplane" / "export.py"
SEED = "dejavu-midplane-v0"
CUTOFF = "2026-12-01T00:00:00Z"


def make_episode(
    run_id: str,
    *,
    source: str = "dev_guild",
    created_at: str = "2026-11-15T12:00:00.000000Z",
) -> Episode:
    return Episode(
        run_id=run_id,
        source=source,
        inputs={},
        plan={},
        tool_calls=[],
        model_choices=[],
        outputs={},
        cost={},
        latency_ms=1,
        outcome="success",
        quality_score=0.5,
        trace=[],
        created_at=created_at,
    )


def policy_document(**overrides) -> dict:
    document = {
        "policy_version": "train-eval-split-policy-v0",
        "enabled_by_default": False,
        "buckets": 10000,
        "sources": {
            "dev_guild": {
                "rule": "hash_run_id",
                "eval_fraction": 0.2,
                "seed": SEED,
            },
            "app": {
                "rule": "hash_run_id",
                "eval_fraction": 0.2,
                "seed": SEED,
            },
            "trading": {
                "rule": "time_cutoff",
                "eval_since_utc": None,
                "paper_only": True,
            },
        },
        "frozen_eval_manifest": {
            "enforce_pinning": True,
            "fail_on_leakage": True,
        },
    }
    document.update(overrides)
    return document


def test_feature_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("MIDPLANE_SPLIT_POLICY_ENABLED", raising=False)
    assert split_policy_enabled_from_env() is False
    assert split_policy_enabled_from_env({}) is False
    monkeypatch.setenv("MIDPLANE_SPLIT_POLICY_ENABLED", "0")
    assert split_policy_enabled_from_env() is False
    monkeypatch.setenv("MIDPLANE_SPLIT_POLICY_ENABLED", "false")
    assert split_policy_enabled_from_env() is False
    monkeypatch.setenv("MIDPLANE_SPLIT_POLICY_ENABLED", "1")
    assert split_policy_enabled_from_env() is True
    monkeypatch.setenv("MIDPLANE_SPLIT_POLICY_ENABLED", "true")
    assert split_policy_enabled_from_env() is True
    monkeypatch.setenv("MIDPLANE_SPLIT_POLICY_ENABLED", " YES ")
    assert split_policy_enabled_from_env() is True
    monkeypatch.setenv("MIDPLANE_SPLIT_POLICY_ENABLED", "on")
    assert split_policy_enabled_from_env() is True
    assert split_policy_enabled_from_env({"MIDPLANE_SPLIT_POLICY_ENABLED": "TRUE"}) is True


def test_checked_in_policy_loads_defaults():
    policy = load_split_policy()
    assert policy.policy_version == "train-eval-split-policy-v0"
    assert policy.enabled_by_default is False
    assert policy.buckets == 10000
    assert policy.enforce_pinning is True
    assert policy.fail_on_leakage is True
    assert set(policy.sources) == {"dev_guild", "trading", "app"}
    for source in ("dev_guild", "app"):
        rule = policy.sources[source]
        assert rule.rule == "hash_run_id"
        assert rule.eval_fraction == 0.2
        assert rule.seed == SEED
    trading = policy.sources["trading"]
    assert trading.rule == "time_cutoff"
    assert trading.eval_since_utc is None
    assert trading.paper_only is True
    loaded = yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8"))
    assert loaded["policy_version"] == "train-eval-split-policy-v0"
    assert loaded["enabled_by_default"] is False
    assert loaded["sources"]["trading"]["eval_since_utc"] is None
    assert loaded["sources"]["trading"]["paper_only"] is True


def test_spec_doc_exists_and_references_open_question_11():
    spec = SPEC_PATH.read_text(encoding="utf-8")
    assert SPEC_PATH.is_file()
    assert "Open Question #11" in spec
    assert "docs/architecture/mid-plane.md" in spec
    assert "hash_run_id" in spec
    assert "time_cutoff" in spec
    assert "frozen eval" in spec
    assert "MIDPLANE_SPLIT_POLICY_ENABLED" in spec
    assert "does **not** authorize or enable any training export" in spec
    assert "paper-only" in spec
    assert "SHA-256" in spec


def test_flag_off_is_disabled_noop(monkeypatch):
    monkeypatch.delenv("MIDPLANE_SPLIT_POLICY_ENABLED", raising=False)
    policy = load_split_policy()
    episodes = [make_episode("run-0001"), make_episode("run-0002", source="trading")]
    result = evaluate_split_policy(episodes, policy)
    assert result.enabled is False
    assert result.reason == "feature_flag_disabled"
    assert result.train_run_ids == ()
    assert result.eval_run_ids == ()
    assert result.decisions == ()
    decision = assign_episode(episodes[0], policy)
    assert decision.split == "disabled"
    assert decision.reason == "feature_flag_disabled"
    partitioned = partition_episodes(episodes, policy)
    assert partitioned.enabled is False
    assert partitioned.reason == "feature_flag_disabled"


def test_hash_run_id_matches_export_is_eval():
    policy = load_split_policy()
    for index in range(500):
        run_id = f"run-{index:04d}"
        expected = is_eval(run_id, eval_fraction=0.2, seed=SEED)
        decision = assign_episode(make_episode(run_id), policy, enabled=True)
        assert decision.reason == "hash_run_id"
        assert (decision.split == "eval") is expected
        app_decision = assign_episode(
            make_episode(run_id, source="app"),
            policy,
            enabled=True,
        )
        assert (app_decision.split == "eval") is expected


def test_trading_time_cutoff_fails_closed_without_cutoff():
    policy = load_split_policy()
    episode = make_episode("trade-1", source="trading", created_at="2026-12-02T00:00:00Z")
    with pytest.raises(SplitPolicyError, match="eval_since_utc is unset"):
        assign_episode(episode, policy, enabled=True)
    with pytest.raises(SplitPolicyError, match="eval_since_utc is unset"):
        partition_episodes([episode], policy, enabled=True)


def test_trading_time_cutoff_fails_closed_on_bad_created_at():
    policy = load_split_policy()
    overrides = {"trading": CUTOFF}
    missing = make_episode("trade-missing", source="trading", created_at="")
    naive = make_episode("trade-naive", source="trading", created_at="2026-12-02T00:00:00")
    malformed = make_episode("trade-bad", source="trading", created_at="not-a-timestamp")
    offset = make_episode("trade-offset", source="trading", created_at="2026-12-02T00:00:00+01:00")
    for episode in (missing, naive, malformed, offset):
        with pytest.raises(SplitPolicyError, match="created_at is missing or unparseable"):
            assign_episode(
                episode,
                policy,
                time_cutoff_overrides=overrides,
                enabled=True,
            )


def test_trading_time_cutoff_splits_chronologically():
    policy = load_split_policy()
    episodes = [
        make_episode("trade-before", source="trading", created_at="2026-11-30T23:59:59Z"),
        make_episode("trade-on", source="trading", created_at="2026-12-01T00:00:00Z"),
        make_episode("trade-after", source="trading", created_at="2026-12-01T00:00:00.000001Z"),
    ]
    result = partition_episodes(
        episodes,
        policy,
        time_cutoff_overrides={"trading": CUTOFF},
        enabled=True,
    )
    assert result.train_run_ids == ("trade-before",)
    assert result.eval_run_ids == ("trade-after", "trade-on")
    by_id = {item.run_id: item for item in result.decisions}
    assert by_id["trade-before"].split == "train"
    assert by_id["trade-on"].reason == "time_cutoff"
    assert by_id["trade-after"].split == "eval"


def test_parse_utc_timestamp_accepts_z_and_offset_and_rejects_naive():
    zulu = parse_utc_timestamp("2026-12-01T00:00:00Z")
    offset = parse_utc_timestamp("2026-12-01T00:00:00+00:00")
    fractional = parse_utc_timestamp("2026-12-01T00:00:00.123456Z")
    assert zulu == offset
    assert fractional.microsecond == 123456
    with pytest.raises(SplitPolicyError):
        parse_utc_timestamp("2026-12-01T00:00:00")
    with pytest.raises(SplitPolicyError):
        parse_utc_timestamp("2026-12-01T00:00:00+01:00")
    with pytest.raises(SplitPolicyError):
        parse_utc_timestamp("2026-12-01")


def test_frozen_eval_manifest_pins_against_hash_and_time():
    policy = load_split_policy()
    hash_train_id = next(
        f"run-{index:04d}"
        for index in range(200)
        if not is_eval(f"run-{index:04d}", eval_fraction=0.2, seed=SEED)
    )
    pinned_hash = assign_episode(
        make_episode(hash_train_id),
        policy,
        frozen_eval_ids={hash_train_id},
        enabled=True,
    )
    assert pinned_hash.split == "eval"
    assert pinned_hash.reason == "frozen_eval_manifest"

    early = make_episode("trade-early", source="trading", created_at="2026-11-01T00:00:00Z")
    pinned_time = assign_episode(
        early,
        policy,
        frozen_eval_ids={"trade-early"},
        time_cutoff_overrides={"trading": CUTOFF},
        enabled=True,
    )
    assert pinned_time.split == "eval"
    assert pinned_time.reason == "frozen_eval_manifest"

    result = partition_episodes(
        [make_episode(hash_train_id), early],
        policy,
        frozen_eval_ids={hash_train_id, "trade-early"},
        time_cutoff_overrides={"trading": CUTOFF},
        enabled=True,
    )
    assert hash_train_id in result.eval_run_ids
    assert "trade-early" in result.eval_run_ids
    assert result.train_run_ids == ()
    assert set(result.pinned_eval_run_ids) == {hash_train_id, "trade-early"}


def test_build_frozen_eval_manifest_is_monotonic():
    first = build_frozen_eval_manifest(
        ["run-b", "run-a"],
        policy_version="train-eval-split-policy-v0",
    )
    assert first.run_ids == ("run-a", "run-b")
    second = build_frozen_eval_manifest(
        ["run-c"],
        policy_version="train-eval-split-policy-v0",
        existing=first,
    )
    assert second.run_ids == ("run-a", "run-b", "run-c")
    assert set(first.run_ids).issubset(second.run_ids)
    rebuilt = build_frozen_eval_manifest(
        ["run-a"],
        policy_version="train-eval-split-policy-v0",
        existing=second,
    )
    assert rebuilt.run_ids == second.run_ids
    with pytest.raises(SplitPolicyError, match="policy_version mismatch"):
        build_frozen_eval_manifest(
            ["run-d"],
            policy_version="other-version",
            existing=second,
        )


def test_load_frozen_eval_manifest_round_trip(tmp_path):
    manifest = build_frozen_eval_manifest(
        ["run-2", "run-1"],
        policy_version="train-eval-split-policy-v0",
    )
    path = tmp_path / "eval_manifest.json"
    path.write_text(
        json.dumps(
            {
                "policy_version": manifest.policy_version,
                "run_ids": list(manifest.run_ids),
                "sha256": manifest.sha256,
            }
        ),
        encoding="utf-8",
    )
    loaded = load_frozen_eval_manifest(path)
    assert loaded == manifest
    assert isinstance(loaded, FrozenEvalManifest)


def test_unknown_source_and_rule_fail_closed():
    policy = load_split_policy()
    with pytest.raises(SplitPolicyError, match="unknown source"):
        assign_episode(make_episode("run-x", source="clearance"), policy, enabled=True)
    document = policy_document()
    document["sources"]["dev_guild"]["rule"] = "random"
    with pytest.raises(SplitPolicyError, match="unknown rule"):
        parse_split_policy(document)
    document = policy_document()
    document["sources"]["mystery"] = {
        "rule": "hash_run_id",
        "eval_fraction": 0.2,
        "seed": SEED,
    }
    with pytest.raises(SplitPolicyError, match="unknown source"):
        parse_split_policy(document)


def test_out_of_range_eval_fraction_fails_closed():
    document = policy_document()
    document["sources"]["dev_guild"]["eval_fraction"] = 1.5
    with pytest.raises(SplitPolicyError, match="eval_fraction"):
        parse_split_policy(document)
    document["sources"]["dev_guild"]["eval_fraction"] = -0.1
    with pytest.raises(SplitPolicyError, match="eval_fraction"):
        parse_split_policy(document)


def test_duplicate_run_ids_fail_closed():
    policy = load_split_policy()
    episodes = [make_episode("run-dup"), make_episode("run-dup")]
    with pytest.raises(SplitPolicyError, match="duplicate run_id"):
        partition_episodes(episodes, policy, enabled=True)


def test_invalid_manifest_json_fails_closed(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(SplitPolicyError, match="not valid JSON"):
        load_frozen_eval_manifest(path)
    path.write_text(json.dumps(["run-1"]), encoding="utf-8")
    with pytest.raises(SplitPolicyError, match="must be a mapping"):
        load_frozen_eval_manifest(path)
    manifest = build_frozen_eval_manifest(
        ["run-1"],
        policy_version="train-eval-split-policy-v0",
    )
    path.write_text(
        json.dumps(
            {
                "policy_version": manifest.policy_version,
                "run_ids": list(manifest.run_ids),
                "sha256": "0" * 64,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(SplitPolicyError, match="sha256"):
        load_frozen_eval_manifest(path)


def test_invalid_policy_timestamps_fail_closed():
    document = policy_document()
    document["sources"]["trading"]["eval_since_utc"] = "2026-12-01T00:00:00"
    with pytest.raises(SplitPolicyError):
        parse_split_policy(document)
    document["sources"]["trading"]["eval_since_utc"] = ""
    with pytest.raises(SplitPolicyError):
        parse_split_policy(document)


def test_split_policy_module_never_imports_export_or_trading():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    forbidden = {
        name
        for name in imported
        if name == "midplane.export"
        or name == "midplane.trading"
        or name.startswith("midplane.export.")
        or name.startswith("midplane.trading.")
    }
    assert forbidden == set()
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "from midplane.export" not in source
    assert "from midplane.trading" not in source
    export_text = EXPORT_PATH.read_text(encoding="utf-8")
    assert "split_policy" not in export_text
    assert "MIDPLANE_SPLIT_POLICY_ENABLED" not in export_text
