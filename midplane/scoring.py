"""Quality scores for an episode.

`stub_quality_score` is the first-slice stub (0.5 or 0.0). `HeuristicQualityScorer`
is flywheel v0 and the default. `RubricQualityScorer` is rubric-v1, used only when
`MIDPLANE_SCORER=rubric-v1`. All three implement `QualityScorer`.

1.0 stays reserved. The heuristic caps at 0.99. rubric-v1 tops out at 0.95
because its judge weight is absent. The spec is docs/architecture/quality-rubric.md.
RECONCILE with episode_schema.sql if the column type, scale, or score_version differs.
"""

from __future__ import annotations

import os
import re
from typing import Mapping, Protocol

REQUIRED_FIELDS = (
    "run_id",
    "source",
    "task",
    "plan",
    "model_choices",
    "tool_calls",
    "cost",
    "latency_ms",
    "outcome",
    "trace",
)

HAPPY_PATH_NODES = {"supervisor", "router", "code_review", "episode_writer"}
_HEURISTIC_CORE = {"supervisor", "router", "episode_writer"}
_HEURISTIC_WORKERS = {"code_review", "schema_agent"}


def stub_quality_score(state: Mapping) -> float:
    complete = all(state.get(key) is not None for key in REQUIRED_FIELDS)
    traced = {event.get("node") for event in (state.get("trace") or [])} >= HAPPY_PATH_NODES
    if (
        state.get("outcome") == "success"
        and state.get("error") is None
        and complete
        and traced
        and state.get("output")
    ):
        return 0.5
    return 0.0


class QualityScorer(Protocol):
    version: str

    def score(self, state: Mapping) -> float:
        """Return a deterministic score for this run state."""


class StubQualityScorer:
    """Adapter so the first-slice stub can be injected as a scorer."""

    version = "stub-v0"

    def score(self, state: Mapping) -> float:
        return stub_quality_score(state)


class HeuristicQualityScorer:
    """Four checks, summed, and capped below 1.0.

    * 0.40 the run completed: outcome success, no error, and the trace has
      supervisor, router, episode_writer, plus code_review or schema_agent
    * 0.30 the review produced at least one finding, or the schema agent returned strategies
    * 0.15 latency_ms is within max_latency_ms
    * 0.15 cost.total_usd is within max_cost_usd
    """

    version = "heuristic-v0"

    def __init__(self, max_latency_ms: int = 30_000, max_cost_usd: float = 1.0) -> None:
        self.max_latency_ms = max_latency_ms
        self.max_cost_usd = max_cost_usd

    def score(self, state: Mapping) -> float:
        points = 0.0
        traced = {event.get("node") for event in (state.get("trace") or []) if isinstance(event, dict)}
        completed = (
            state.get("outcome") == "success"
            and state.get("error") is None
            and _HEURISTIC_CORE <= traced
            and bool(_HEURISTIC_WORKERS & traced)
        )
        if completed:
            points += 0.40
        output = state.get("output") or {}
        findings = output.get("findings") if isinstance(output, dict) else None
        strategies = output.get("strategies") if isinstance(output, dict) else None
        has_findings = isinstance(findings, list) and any(
            isinstance(item, dict) and item.get("detail") for item in findings
        )
        has_strategies = isinstance(strategies, list) and any(
            isinstance(item, dict) and item.get("steps") for item in strategies
        )
        if has_findings or has_strategies:
            points += 0.30
        latency = state.get("latency_ms")
        if isinstance(latency, (int, float)) and not isinstance(latency, bool) and latency <= self.max_latency_ms:
            points += 0.15
        cost = state.get("cost") or {}
        total = cost.get("total_usd") if isinstance(cost, dict) else None
        if isinstance(total, (int, float)) and not isinstance(total, bool) and total <= self.max_cost_usd:
            points += 0.15
        return round(min(points, 0.99), 2)


SCORER_ENV = "MIDPLANE_SCORER"
RUBRIC_V1_VERSION = "rubric-v1"

# Weights are hundredths of a point. Active criteria sum to 95; the judge's 5 stay unused.
RUBRIC_V1_WEIGHTS = {
    "completion_trace": 30,
    "output_substance": 30,
    "latency_budget": 15,
    "cost_budget": 10,
    "error_retry_hygiene": 10,
    "llm_judge": 5,
}
RUBRIC_V1_MAX_HUNDREDTHS = 95
RUBRIC_V1_RESERVED_HUNDREDTHS = RUBRIC_V1_WEIGHTS["llm_judge"]

_TASK_ALIASES = {
    "code_review": "code_review",
    "review": "code_review",
    "schema_agent": "schema_agent",
    "schema": "schema_agent",
}
_PASS_THROUGH_ROLES = {"", "auto", "question"}
_CORE_NODES = ("supervisor", "router", "episode_writer")
_WORKERS = {"code_review": "code_review", "schema_agent": "schema_agent"}
_SEVERITIES = {"info", "warn", "block"}
_LINE_REF = re.compile(r"L(\d+)\Z")


def _hundredths(value: int) -> float:
    return round(value / 100, 2)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def rubric_task_type(state: Mapping) -> str:
    """Resolve code_review, schema_agent, or unknown from the episode state."""

    task = state.get("task")
    if not isinstance(task, dict):
        task = {}
    role = str(task.get("role") or "").strip().lower().replace("-", "_")
    if role not in _PASS_THROUGH_ROLES:
        return _TASK_ALIASES.get(role, "unknown")
    for key in ("task_type", "agent"):
        value = str(task.get(key) or "").strip().lower().replace("-", "_")
        mapped = _TASK_ALIASES.get(value)
        if mapped:
            return mapped
    plan = state.get("plan")
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if isinstance(steps, list) and steps:
        first = str(steps[0] or "").strip().lower().replace("-", "_")
        mapped = _TASK_ALIASES.get(first)
        if mapped:
            return mapped
    return "unknown"


def _criterion(
    weight: int,
    numerator: int | None,
    denominator: int | None,
    status: str,
    reason: str,
    **extra: object,
) -> tuple[dict, int]:
    if numerator is None or denominator is None:
        points = 0
        ratio = None
    else:
        points = weight * numerator // denominator
        ratio = round(numerator / denominator, 2)
    payload: dict = {
        "weight": _hundredths(weight),
        "ratio": ratio,
        "points": _hundredths(points),
        "status": status,
        "reason": reason,
    }
    payload.update(extra)
    return payload, points


def _diff_text(task: Mapping) -> str:
    diff = task.get("diff")
    return diff if isinstance(diff, str) else ""


def _cites_input(ref: object, diff: str) -> bool:
    if not isinstance(ref, str) or not ref.strip():
        return False
    if ref == "diff":
        return True
    match = _LINE_REF.fullmatch(ref)
    if match and diff:
        line_no = int(match.group(1))
        return 1 <= line_no <= len(diff.splitlines())
    return len(ref) >= 4 and ref in diff


def _completion(state: Mapping, task_type: str) -> tuple[dict, int]:
    weight = RUBRIC_V1_WEIGHTS["completion_trace"]
    if any(state.get(key) is None for key in REQUIRED_FIELDS):
        return _criterion(weight, 0, 1, "fail", "a required episode field is missing")
    trace = state.get("trace")
    if not isinstance(trace, list) or not trace:
        return _criterion(weight, 0, 1, "fail", "trace is missing or empty")
    nodes: list[str] = []
    for item in trace:
        if not isinstance(item, dict):
            return _criterion(weight, 0, 1, "fail", "trace contains a non-object event")
        node = item.get("node")
        if not isinstance(node, str) or not node.strip():
            return _criterion(weight, 0, 1, "fail", "a trace event is missing its node")
        nodes.append(node)
    if not set(_CORE_NODES) <= set(nodes):
        return _criterion(weight, 0, 1, "fail", "trace is missing supervisor, router, or episode_writer")
    last = trace[-1]
    if last.get("node") != "episode_writer":
        return _criterion(weight, 0, 1, "fail", "trace does not end at episode_writer")
    if "event" in last and last.get("event") != "end":
        return _criterion(weight, 0, 1, "fail", "the episode_writer event is not an end event")
    worker = _WORKERS.get(task_type)
    if worker is not None and worker not in nodes:
        return _criterion(weight, 0, 1, "fail", "trace does not include the worker for this task type")
    if state.get("outcome") == "success" and state.get("error") is None:
        return _criterion(
            weight,
            1,
            1,
            "pass",
            "outcome is success and the trace includes the core nodes and the worker",
        )
    return _criterion(
        weight,
        1,
        2,
        "partial",
        "the trace is intact, and the outcome is not a clean success",
    )


def _finding_counts(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    return item.get("severity") in _SEVERITIES and _nonempty_str(item.get("detail"))


def _code_review_substance(output: Mapping, diff: str) -> tuple[int, int, str, str]:
    summary_ok = _nonempty_str(output.get("summary"))
    findings = output.get("findings")
    counted = [item for item in findings if _finding_counts(item)] if isinstance(findings, list) else []
    if not counted:
        return 0, 1, "fail", "code_review output has no substantive findings"
    cited = any(_cites_input(item.get("ref"), diff) for item in counted)
    if summary_ok and cited:
        return 1, 1, "pass", "code_review findings cite the input and summary is present"
    return 1, 2, "partial", "code_review has findings, and the citation or the summary is missing"


def _schema_substance(output: Mapping) -> tuple[int, int, str, str]:
    summary_ok = _nonempty_str(output.get("summary"))
    strategies = output.get("strategies")
    if not isinstance(strategies, list):
        return 0, 1, "fail", "schema_agent output has no strategies"
    partial = False
    for strategy in strategies:
        if not isinstance(strategy, dict):
            continue
        steps = strategy.get("steps")
        if not isinstance(steps, list) or not steps:
            continue
        if not all(isinstance(step, dict) for step in steps):
            continue
        partial = True
        valid_step = any(
            _nonempty_str(step.get("action")) and _nonempty_str(step.get("connector")) for step in steps
        )
        if summary_ok and valid_step and _nonempty_str(strategy.get("id")):
            return 1, 1, "pass", "schema_agent returned a strategy with steps and a summary"
    if partial:
        return 1, 2, "partial", "schema_agent returned strategies without a complete step or summary"
    return 0, 1, "fail", "schema_agent output has no strategies with steps"


def _substance(state: Mapping, task_type: str) -> tuple[dict, int]:
    weight = RUBRIC_V1_WEIGHTS["output_substance"]
    output = state.get("output")
    if not isinstance(output, dict):
        output = {}
    if task_type == "code_review":
        task = state.get("task")
        diff = _diff_text(task) if isinstance(task, dict) else ""
        numerator, denominator, status, reason = _code_review_substance(output, diff)
    elif task_type == "schema_agent":
        numerator, denominator, status, reason = _schema_substance(output)
    else:
        numerator, denominator, status, reason = (
            0,
            1,
            "fail",
            "no substance rule for this task type",
        )
    return _criterion(weight, numerator, denominator, status, reason, task_type=task_type)


def _latency(state: Mapping, max_latency_ms: int) -> tuple[dict, int]:
    weight = RUBRIC_V1_WEIGHTS["latency_budget"]
    latency = state.get("latency_ms")
    detail = {"latency_ms": latency if _is_number(latency) else None, "max_latency_ms": max_latency_ms}
    if _is_number(latency) and 0 <= latency <= max_latency_ms:
        return _criterion(weight, 1, 1, "pass", "latency_ms is within the budget", **detail)
    return _criterion(weight, 0, 1, "fail", "latency_ms is missing or outside the budget", **detail)


def _cost(state: Mapping, max_cost_usd: float) -> tuple[dict, int]:
    weight = RUBRIC_V1_WEIGHTS["cost_budget"]
    cost = state.get("cost")
    total = cost.get("total_usd") if isinstance(cost, dict) else None
    detail = {"total_usd": total if _is_number(total) else None, "max_cost_usd": max_cost_usd}
    if _is_number(total) and 0 <= total <= max_cost_usd:
        return _criterion(weight, 1, 1, "pass", "cost.total_usd is within the budget", **detail)
    return _criterion(weight, 0, 1, "fail", "cost.total_usd is missing or outside the budget", **detail)


def _attempts(state: Mapping) -> list[dict] | None:
    choices = state.get("model_choices")
    if choices is None:
        return []
    if not isinstance(choices, list):
        return None
    return [item for item in choices if isinstance(item, dict) and item.get("kind") == "attempt"]


def _tool_error(state: Mapping) -> bool | None:
    calls = state.get("tool_calls")
    if calls is None:
        return False
    if not isinstance(calls, list):
        return None
    return any(isinstance(call, dict) and call.get("error") for call in calls)


def _hygiene(state: Mapping) -> tuple[dict, int]:
    weight = RUBRIC_V1_WEIGHTS["error_retry_hygiene"]

    def fail(reason: str) -> tuple[dict, int]:
        return _criterion(weight, 0, 1, "fail", reason)

    attempts = _attempts(state)
    tool_error = _tool_error(state)
    if attempts is None or tool_error is None:
        return fail("model_choices or tool_calls is not a list")
    outcome = state.get("outcome")
    error = state.get("error")
    if len(attempts) > 2:
        return fail("more than one fallback attempt was recorded")
    if outcome == "not_executed" and error is None and not attempts and not tool_error:
        return _criterion(weight, 1, 1, "pass", "not_executed is recorded with no model retry and no tool error")
    if outcome == "success":
        if error is not None or tool_error:
            return fail("a success still carries an error or a tool error")
        statuses = [item.get("status") for item in attempts]
        if statuses in ([], ["success"], ["success", "success"]):
            return _criterion(weight, 1, 1, "pass", "attempts succeeded inside the one-fallback budget")
        if (
            statuses == ["error", "success"]
            and _nonempty_str(attempts[0].get("error"))
        ):
            return _criterion(weight, 1, 2, "partial", "one failed attempt was recovered by a single fallback")
        return fail("the success attempts are not a clean try or a single recorded fallback")
    if outcome == "error":
        if not _nonempty_str(error):
            return fail("an error outcome has no error string")
        if attempts and any(item.get("status") != "error" or not _nonempty_str(item.get("error")) for item in attempts):
            return fail("an error attempt is missing its error string or a later attempt succeeded")
        return _criterion(weight, 1, 1, "pass", "the failure and its attempts are recorded inside the retry budget")
    return fail("outcome is not success, error, or a clean not_executed")


def _judge() -> tuple[dict, int]:
    weight = RUBRIC_V1_WEIGHTS["llm_judge"]
    payload, points = _criterion(weight, None, None, "absent", "absent in rubric-v1", present=False)
    return payload, points


class RubricQualityScorer:
    """Weighted deterministic rubric. Spec: docs/architecture/quality-rubric.md.

    The judge weight is reserved and contributes nothing. A perfect episode
    scores 0.95. 1.0 stays unused.
    """

    version = RUBRIC_V1_VERSION

    def __init__(self, max_latency_ms: int = 30_000, max_cost_usd: float = 1.0) -> None:
        self.max_latency_ms = max_latency_ms
        self.max_cost_usd = max_cost_usd

    def score(self, state: Mapping) -> float:
        return self.breakdown(state)["score"]

    def breakdown(self, state: Mapping) -> dict:
        task_type = rubric_task_type(state)
        named = {
            "completion_trace": _completion(state, task_type),
            "output_substance": _substance(state, task_type),
            "latency_budget": _latency(state, self.max_latency_ms),
            "cost_budget": _cost(state, self.max_cost_usd),
            "error_retry_hygiene": _hygiene(state),
            "llm_judge": _judge(),
        }
        criteria = {name: payload for name, (payload, _points) in named.items()}
        total = sum(points for _payload, points in named.values())
        return {
            "score_version": self.version,
            "score": _hundredths(total),
            "max_score": _hundredths(RUBRIC_V1_MAX_HUNDREDTHS),
            "reserved_weight": _hundredths(RUBRIC_V1_RESERVED_HUNDREDTHS),
            "criteria": criteria,
        }


def scorer_from_env(env: Mapping[str, str] | None = None) -> QualityScorer:
    """Select the writer scorer. rubric-v1 is the only non-default value."""

    source = os.environ if env is None else env
    name = source.get(SCORER_ENV, "heuristic-v0").strip().lower()
    if name in {"", "heuristic-v0"}:
        return HeuristicQualityScorer()
    if name == RUBRIC_V1_VERSION:
        return RubricQualityScorer()
    raise ValueError(f"{SCORER_ENV} must be heuristic-v0 or rubric-v1 (got {name!r})")


def outputs_with_score_breakdown(output: object, scorer: object, state: Mapping) -> tuple[dict, bool]:
    """Copy episode outputs and attach a breakdown when the scorer provides one.

    The bool is true only when `score_breakdown` was written. Callers that see
    false keep the worker output object they already had, so heuristic and stub
    episodes stay shaped as they are today.
    """

    stored = dict(output) if isinstance(output, dict) else {"value": output}
    method = getattr(scorer, "breakdown", None)
    if not callable(method):
        return stored, False
    detail = method(state)
    if not isinstance(detail, dict):
        return stored, False
    stored["score_breakdown"] = detail
    return stored, True
