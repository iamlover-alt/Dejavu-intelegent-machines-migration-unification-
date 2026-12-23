"""rubric-v1 criteria, env selection, and the unchanged heuristic default."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

import midplane.export as export
from midplane.graph import run_review
from midplane.scoring import (
    HeuristicQualityScorer,
    RubricQualityScorer,
    StubQualityScorer,
    outputs_with_score_breakdown,
    scorer_from_env,
)
from tests.conftest import SAMPLE_DIFF


def _trace(*nodes: str) -> list[dict]:
    return [{"node": node, "event": "end"} for node in nodes]


def _code_review_state() -> dict:
    return {
        "run_id": "run",
        "source": "dev_guild",
        "task": {"role": "code_review", "diff": '+    return "hello"\n'},
        "plan": {"steps": ["code_review"]},
        "model_choices": [
            {"kind": "route", "primary": "fake-small"},
            {"kind": "attempt", "role": "primary", "status": "success", "error": None},
        ],
        "tool_calls": [],
        "output": {
            "summary": "Reviewed.",
            "findings": [{"severity": "info", "detail": "No blocking issues.", "ref": "diff"}],
        },
        "cost": {"total_usd": 0.01},
        "latency_ms": 12,
        "outcome": "success",
        "trace": _trace("supervisor", "router", "code_review", "episode_writer"),
        "error": None,
    }


def _schema_state() -> dict:
    state = _code_review_state()
    state["task"] = {"role": "schema_agent", "goal": "find episodes"}
    state["plan"] = {"steps": ["schema_agent"]}
    state["trace"] = _trace("supervisor", "router", "schema_agent", "episode_writer")
    state["output"] = {
        "summary": "Schema agent planned strategies.",
        "strategies": [
            {
                "id": "read-episode-flywheel",
                "steps": [{"action": "read", "connector": "episodes"}],
            }
        ],
    }
    return state


def _criterion(state: dict, name: str) -> dict:
    return RubricQualityScorer().breakdown(state)["criteria"][name]


def test_perfect_code_review_scores_the_v1_maximum_and_leaves_the_judge_empty():
    scorer = RubricQualityScorer()
    state = _code_review_state()
    breakdown = scorer.breakdown(state)
    assert scorer.version == "rubric-v1"
    assert scorer.score(state) == 0.95
    assert breakdown["score"] == 0.95
    assert breakdown["max_score"] == 0.95
    assert breakdown["reserved_weight"] == 0.05
    assert breakdown["score_version"] == "rubric-v1"
    assert breakdown["score"] < 1.0
    assert list(breakdown["criteria"]) == [
        "completion_trace",
        "output_substance",
        "latency_budget",
        "cost_budget",
        "error_retry_hygiene",
        "llm_judge",
    ]
    judge = breakdown["criteria"]["llm_judge"]
    assert judge["status"] == "absent"
    assert judge["present"] is False
    assert judge["ratio"] is None
    assert judge["points"] == 0.0
    assert judge["weight"] == 0.05
    assert round(sum(item["points"] for item in breakdown["criteria"].values()), 2) == breakdown["score"]
    for name, weight in {
        "completion_trace": 0.30,
        "output_substance": 0.30,
        "latency_budget": 0.15,
        "cost_budget": 0.10,
        "error_retry_hygiene": 0.10,
    }.items():
        assert breakdown["criteria"][name]["weight"] == weight
        assert breakdown["criteria"][name]["status"] == "pass"
        assert breakdown["criteria"][name]["points"] == weight


def test_perfect_schema_agent_scores_the_same_maximum():
    scorer = RubricQualityScorer()
    state = _schema_state()
    assert scorer.score(state) == 0.95
    substance = scorer.breakdown(state)["criteria"]["output_substance"]
    assert substance["task_type"] == "schema_agent"
    assert substance["status"] == "pass"
    assert substance["points"] == 0.30


def test_same_state_is_0_99_on_the_heuristic_and_0_95_on_the_rubric():
    state = _code_review_state()
    assert HeuristicQualityScorer().score(state) == 0.99
    assert RubricQualityScorer().score(state) == 0.95
    assert HeuristicQualityScorer().version == "heuristic-v0"


def test_rubric_is_deterministic_and_does_not_mutate_state():
    scorer = RubricQualityScorer()
    state = _code_review_state()
    before = copy.deepcopy(state)
    first = scorer.breakdown(state)
    assert [scorer.score(state) for _ in range(20)] == [0.95] * 20
    assert scorer.breakdown(state) == first
    assert state == before


def test_completion_is_partial_when_the_trace_is_intact_and_the_run_failed():
    state = _code_review_state()
    state["outcome"] = "error"
    state["error"] = "code_review failed on the routed models"
    criterion = _criterion(state, "completion_trace")
    assert criterion["status"] == "partial"
    assert criterion["ratio"] == 0.5
    assert criterion["points"] == 0.15


def test_completion_fails_when_the_worker_or_the_tail_is_missing():
    missing_worker = _code_review_state()
    missing_worker["trace"] = _trace("supervisor", "router", "episode_writer")
    assert _criterion(missing_worker, "completion_trace")["points"] == 0.0

    not_last = _code_review_state()
    not_last["trace"] = _trace("supervisor", "router", "episode_writer", "code_review")
    assert _criterion(not_last, "completion_trace")["status"] == "fail"

    malformed = _code_review_state()
    malformed["trace"] = [{"node": "supervisor"}, "nope", {"node": "episode_writer"}]
    assert _criterion(malformed, "completion_trace")["points"] == 0.0

    missing_field = _code_review_state()
    missing_field["plan"] = None
    assert _criterion(missing_field, "completion_trace")["status"] == "fail"


def test_unknown_task_can_complete_without_a_worker_node():
    state = _code_review_state()
    state["task"] = {"role": "clearance"}
    state["trace"] = _trace("supervisor", "router", "clearance", "episode_writer")
    assert _criterion(state, "completion_trace")["status"] == "pass"
    substance = _criterion(state, "output_substance")
    assert substance["task_type"] == "unknown"
    assert substance["points"] == 0.0
    assert RubricQualityScorer().score(state) == 0.65


def test_code_review_substance_needs_a_citation_and_a_summary():
    cited = _code_review_state()
    cited["task"] = {"role": "review", "diff": "alpha\nbeta\n"}
    cited["output"] = {
        "summary": "Reviewed.",
        "findings": [{"severity": "warn", "detail": "Check beta.", "ref": "L2"}],
    }
    assert _criterion(cited, "output_substance")["status"] == "pass"

    substring = _code_review_state()
    substring["output"] = {
        "summary": "Reviewed.",
        "findings": [{"severity": "info", "detail": "hello is new", "ref": "hello"}],
    }
    assert _criterion(substring, "output_substance")["points"] == 0.30

    short_ref = _code_review_state()
    short_ref["output"] = {
        "summary": "Reviewed.",
        "findings": [{"severity": "info", "detail": "hello is new", "ref": "hel"}],
    }
    assert _criterion(short_ref, "output_substance")["status"] == "partial"
    assert _criterion(short_ref, "output_substance")["points"] == 0.15

    uncited = _code_review_state()
    uncited["output"] = {
        "summary": "Reviewed.",
        "findings": [{"severity": "block", "detail": "Secret.", "ref": ""}],
    }
    assert _criterion(uncited, "output_substance")["status"] == "partial"

    blank_summary = _code_review_state()
    blank_summary["output"] = {
        "summary": " ",
        "findings": [{"severity": "info", "detail": "Noted.", "ref": "diff"}],
    }
    assert _criterion(blank_summary, "output_substance")["points"] == 0.15

    empty = _code_review_state()
    empty["output"] = {"summary": "Reviewed.", "findings": []}
    assert _criterion(empty, "output_substance")["status"] == "fail"
    assert _criterion(empty, "output_substance")["points"] == 0.0

    out_of_range = _code_review_state()
    out_of_range["task"] = {"role": "code_review", "diff": "one\n"}
    out_of_range["output"] = {
        "summary": "Reviewed.",
        "findings": [{"severity": "info", "detail": "Noted.", "ref": "L4"}],
    }
    assert _criterion(out_of_range, "output_substance")["status"] == "partial"


def test_schema_substance_needs_a_step_with_action_and_connector():
    partial = _schema_state()
    partial["output"] = {
        "summary": "planned",
        "strategies": [{"id": "read-episode-flywheel", "steps": [{"order": 1}]}],
    }
    assert _criterion(partial, "output_substance")["status"] == "partial"
    assert _criterion(partial, "output_substance")["points"] == 0.15

    blank_summary = _schema_state()
    blank_summary["output"]["summary"] = ""
    assert _criterion(blank_summary, "output_substance")["status"] == "partial"

    empty = _schema_state()
    empty["output"] = {"summary": "planned", "strategies": []}
    assert _criterion(empty, "output_substance")["points"] == 0.0

    by_plan = _schema_state()
    by_plan["task"] = {"role": "auto", "goal": "find episodes"}
    by_plan["plan"] = {"steps": ["schema_agent"]}
    assert _criterion(by_plan, "output_substance")["task_type"] == "schema_agent"
    assert _criterion(by_plan, "output_substance")["status"] == "pass"

    explicit_unknown = _code_review_state()
    explicit_unknown["task"] = {"role": "ship_it", "diff": "+x\n"}
    explicit_unknown["plan"] = {"steps": ["code_review"]}
    assert _criterion(explicit_unknown, "output_substance")["task_type"] == "unknown"


def test_latency_budget_is_inclusive_and_rejects_non_numbers():
    inside = _code_review_state()
    inside["latency_ms"] = 30_000
    assert _criterion(inside, "latency_budget")["status"] == "pass"

    over = _code_review_state()
    over["latency_ms"] = 30_001
    criterion = _criterion(over, "latency_budget")
    assert criterion["status"] == "fail"
    assert criterion["points"] == 0.0
    assert criterion["max_latency_ms"] == 30_000
    assert RubricQualityScorer().score(over) == 0.80

    negative = _code_review_state()
    negative["latency_ms"] = -1
    assert _criterion(negative, "latency_budget")["status"] == "fail"

    flagged = _code_review_state()
    flagged["latency_ms"] = True
    assert _criterion(flagged, "latency_budget")["latency_ms"] is None
    assert _criterion(flagged, "latency_budget")["points"] == 0.0

    tight = RubricQualityScorer(max_latency_ms=10)
    assert tight.breakdown(_code_review_state())["criteria"]["latency_budget"]["status"] == "fail"


def test_cost_budget_is_inclusive_and_does_not_treat_a_missing_total_as_zero():
    ceiling = _code_review_state()
    ceiling["cost"] = {"total_usd": 1.0}
    assert _criterion(ceiling, "cost_budget")["status"] == "pass"

    zero = _code_review_state()
    zero["cost"] = {"total_usd": 0}
    assert _criterion(zero, "cost_budget")["points"] == 0.10

    over = _code_review_state()
    over["cost"] = {"total_usd": 1.01}
    assert _criterion(over, "cost_budget")["status"] == "fail"
    assert _criterion(over, "cost_budget")["points"] == 0.0

    missing = _code_review_state()
    missing["cost"] = {}
    assert _criterion(missing, "cost_budget")["total_usd"] is None
    assert _criterion(missing, "cost_budget")["status"] == "fail"

    flagged = _code_review_state()
    flagged["cost"] = {"total_usd": True}
    assert _criterion(flagged, "cost_budget")["points"] == 0.0

    tight = RubricQualityScorer(max_cost_usd=0.001)
    assert tight.breakdown(_code_review_state())["criteria"]["cost_budget"]["status"] == "fail"


def test_retry_hygiene_scores_a_clean_run_a_single_fallback_and_a_recorded_failure():
    recovered = _code_review_state()
    recovered["model_choices"] = [
        {"kind": "route", "primary": "fake-small"},
        {"kind": "attempt", "status": "error", "error": "unparseable"},
        {"kind": "attempt", "status": "success", "error": None},
    ]
    hygiene = _criterion(recovered, "error_retry_hygiene")
    assert hygiene["status"] == "partial"
    assert hygiene["points"] == 0.05
    assert RubricQualityScorer().score(recovered) == 0.90

    too_many = _code_review_state()
    too_many["model_choices"] = [
        {"kind": "attempt", "status": "error", "error": "one"},
        {"kind": "attempt", "status": "error", "error": "two"},
        {"kind": "attempt", "status": "success", "error": None},
    ]
    assert _criterion(too_many, "error_retry_hygiene")["points"] == 0.0

    recorded = _code_review_state()
    recorded["outcome"] = "error"
    recorded["error"] = "code_review failed on the routed models"
    recorded["model_choices"] = [
        {"kind": "attempt", "status": "error", "error": "primary down"},
        {"kind": "attempt", "status": "error", "error": "fallback down"},
    ]
    assert _criterion(recorded, "error_retry_hygiene")["status"] == "pass"
    assert _criterion(recorded, "error_retry_hygiene")["points"] == 0.10
    assert _criterion(recorded, "completion_trace")["status"] == "partial"

    blank = _code_review_state()
    blank["outcome"] = "error"
    blank["error"] = " "
    blank["model_choices"] = [{"kind": "attempt", "status": "error", "error": "primary down"}]
    assert _criterion(blank, "error_retry_hygiene")["status"] == "fail"

    swallowed = _code_review_state()
    swallowed["tool_calls"] = [{"tool": "lookup", "error": "timed out"}]
    assert _criterion(swallowed, "error_retry_hygiene")["points"] == 0.0

    quiet = _code_review_state()
    quiet["outcome"] = "not_executed"
    quiet["model_choices"] = [{"kind": "route", "primary": None}]
    assert _criterion(quiet, "error_retry_hygiene")["status"] == "pass"
    assert _criterion(quiet, "completion_trace")["status"] == "partial"


def test_a_judge_payload_on_the_state_does_not_add_points():
    scorer = RubricQualityScorer()
    judged = _code_review_state()
    judged["llm_judge"] = 1
    judged["output"] = dict(judged["output"], llm_judge={"score": 1, "reason": "excellent"})
    assert scorer.score(judged) == scorer.score(_code_review_state()) == 0.95
    assert scorer.breakdown(judged)["criteria"]["llm_judge"]["present"] is False


def test_env_selects_rubric_v1_and_leaves_every_other_value_alone():
    assert isinstance(scorer_from_env({}), HeuristicQualityScorer)
    assert scorer_from_env({}).version == "heuristic-v0"
    assert isinstance(scorer_from_env({"MIDPLANE_SCORER": ""}), HeuristicQualityScorer)
    assert isinstance(scorer_from_env({"MIDPLANE_SCORER": "heuristic-v0"}), HeuristicQualityScorer)
    selected = scorer_from_env({"MIDPLANE_SCORER": " Rubric-V1 "})
    assert isinstance(selected, RubricQualityScorer)
    assert selected.version == "rubric-v1"
    with pytest.raises(ValueError, match="MIDPLANE_SCORER"):
        scorer_from_env({"MIDPLANE_SCORER": "stub-v0"})
    with pytest.raises(ValueError):
        scorer_from_env({"MIDPLANE_SCORER": "rubric-v2"})


def test_scorer_from_env_reads_the_process_environment(monkeypatch):
    monkeypatch.delenv("MIDPLANE_SCORER", raising=False)
    assert scorer_from_env().version == "heuristic-v0"
    monkeypatch.setenv("MIDPLANE_SCORER", "rubric-v1")
    assert scorer_from_env().version == "rubric-v1"


def test_breakdown_is_attached_only_for_the_rubric_scorer():
    output = {"summary": "Reviewed.", "findings": [{"severity": "info", "detail": "d", "ref": "diff"}]}
    state = _code_review_state()
    heuristic_outputs, attached = outputs_with_score_breakdown(output, HeuristicQualityScorer(), state)
    assert attached is False
    assert heuristic_outputs == output
    assert "score_breakdown" not in output

    stored, attached = outputs_with_score_breakdown(output, RubricQualityScorer(), state)
    assert attached is True
    assert "score_breakdown" not in output
    assert stored["findings"] == output["findings"]
    assert stored["score_breakdown"]["score"] == 0.95

    stub_outputs, stub_attached = outputs_with_score_breakdown(output, StubQualityScorer(), state)
    assert stub_attached is False
    assert "score_breakdown" not in stub_outputs


def test_default_run_stays_on_the_heuristic(store, monkeypatch):
    monkeypatch.delenv("MIDPLANE_SCORER", raising=False)
    result = run_review(SAMPLE_DIFF, store=store, run_id="run-default-scorer")
    assert result.episode.score_version == "heuristic-v0"
    assert result.episode.quality_score == 0.99
    assert result.episode.quality_score == HeuristicQualityScorer().score(result.state)
    assert "score_breakdown" not in result.episode.outputs
    assert "score_breakdown" not in result.state["output"]


def test_rubric_env_stores_the_breakdown_on_the_episode(store, monkeypatch):
    monkeypatch.setenv("MIDPLANE_SCORER", "rubric-v1")
    result = run_review(SAMPLE_DIFF, store=store, run_id="run-rubric")
    assert result.episode.score_version == "rubric-v1"
    assert result.episode.quality_score == RubricQualityScorer().score(result.state)
    assert result.episode.quality_score == 0.95
    breakdown = result.episode.outputs["score_breakdown"]
    assert breakdown["score"] == result.episode.quality_score
    assert breakdown["criteria"]["llm_judge"]["present"] is False
    assert result.state["output"]["score_breakdown"]["score_version"] == "rubric-v1"
    assert result.episode.outputs["findings"]


def test_explicit_scorer_wins_over_the_env(store, monkeypatch):
    monkeypatch.setenv("MIDPLANE_SCORER", "rubric-v1")
    result = run_review(
        SAMPLE_DIFF,
        store=store,
        scorer=StubQualityScorer(),
        run_id="run-stub-over-env",
    )
    assert result.episode.score_version == "stub-v0"
    assert result.episode.quality_score == 0.5
    assert "score_breakdown" not in result.episode.outputs


def test_export_module_does_not_know_about_the_rubric():
    source = Path(export.__file__).read_text()
    assert "RubricQualityScorer" not in source
    assert "MIDPLANE_SCORER" not in source
    assert "score_breakdown" not in source
