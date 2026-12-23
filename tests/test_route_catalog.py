"""Route catalog v0: schema, default-off flag, selection, and step outcome."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from midplane.route_catalog import (
    CatalogRoutingPolicy,
    RouteCatalogError,
    default_route_table_path,
    evaluate_step_outcome,
    load_route_catalog,
    parse_route_catalog,
    route_catalog_enabled_from_env,
)
from midplane.routing import DEFAULT_BUDGET, DEFAULT_ROUTE_TABLE, CostLatencyRoutingPolicy, choose_model

_TASKS = ("code_review", "schema_agent", "clearance")
_FALLBACK = ["timeout", "provider_error", "unparseable"]


def _policy(*, high_impact: bool = False, escalate=None, fallback=None, confidence: float = 0.5) -> dict:
    return {
        "max_cost_usd": "PLACEHOLDER",
        "max_latency_ms": "PLACEHOLDER",
        "min_confidence": confidence,
        "high_impact": high_impact,
        "fallback_on": list(_FALLBACK if fallback is None else fallback),
        "escalate_on": ["low_confidence"] if escalate is None else list(escalate),
    }


def _model(
    model_id: str,
    *,
    cost: int = 0,
    latency: int = 0,
    status: str = "active",
    task_types=None,
    provider: str = "local",
    local: bool = True,
    context: object = "PLACEHOLDER",
    supports_json: bool = True,
) -> dict:
    return {
        "id": model_id,
        "provider": provider,
        "local": local,
        "task_types": list(task_types or ["code_review"]),
        "cost_rank": cost,
        "latency_rank": latency,
        "max_context_tokens": context,
        "supports_json": supports_json,
        "status": status,
    }


def _document() -> dict:
    return {
        "schema_version": "route-table/v0",
        "catalog_version": "catalog-test",
        "models": [_model("fake-small", cost=0, latency=0), _model("fake-large", cost=1, latency=1)],
        "task_policies": {"code_review": _policy()},
    }


def _set_path(document: dict, path: str, value: object) -> None:
    cursor = document
    parts = path.split(".")
    for part in parts[:-1]:
        cursor = cursor[int(part)] if part.isdigit() else cursor[part]
    leaf = parts[-1]
    if leaf.isdigit():
        cursor[int(leaf)] = value
    else:
        cursor[leaf] = value


def test_route_catalog_error_is_a_value_error():
    assert issubclass(RouteCatalogError, ValueError)


def test_checked_in_table_matches_the_v0_contract():
    catalog = load_route_catalog()
    assert catalog.schema_version == "route-table/v0"
    assert catalog.catalog_version == "catalog-v0"
    by_id = {model.id: model for model in catalog.models}
    assert list(by_id) == [
        "fake-small",
        "fake-large",
        "tier-fast-placeholder",
        "tier-strong-placeholder",
    ]
    small = by_id["fake-small"]
    large = by_id["fake-large"]
    assert small.status == "active" and small.local is True and small.provider == "local"
    assert small.cost_rank == 0 and small.latency_rank == 0
    assert small.supports_json is True
    assert small.task_types == _TASKS
    assert large.status == "active" and large.local is True
    assert large.cost_rank == 1 and large.latency_rank == 1
    assert large.task_types == _TASKS
    for name in ("tier-fast-placeholder", "tier-strong-placeholder"):
        slot = by_id[name]
        assert slot.status == "placeholder"
        assert slot.local is False
        assert slot.provider == "unconfirmed"
        assert slot.max_context_tokens == "PLACEHOLDER"
        assert slot.supports_json is False
        assert slot.task_types == _TASKS
    assert set(catalog.task_policies) == set(_TASKS)
    for name in ("code_review", "schema_agent"):
        policy = catalog.task_policies[name]
        assert policy.high_impact is False
        assert policy.max_cost_usd == "PLACEHOLDER"
        assert policy.max_latency_ms == "PLACEHOLDER"
        assert policy.min_confidence == 0.5
        assert policy.fallback_on == tuple(_FALLBACK)
        assert policy.escalate_on == ("low_confidence",)
    clearance = catalog.task_policies["clearance"]
    assert clearance.high_impact is True
    assert clearance.max_cost_usd == "PLACEHOLDER"
    assert clearance.max_latency_ms == "PLACEHOLDER"
    assert clearance.min_confidence == 0.5
    assert clearance.escalate_on == ("low_confidence", "high_impact")
    for model in catalog.models:
        if not model.local:
            assert model.status == "placeholder"
            assert model.max_context_tokens == "PLACEHOLDER"


def test_checked_in_file_has_no_credentials_or_prices():
    text = default_route_table_path().read_text(encoding="utf-8")
    lowered = text.lower()
    for token in ("api_key", "apikey", "secret", "sk-", "bearer", "password", "usd_per"):
        assert token not in lowered
    assert "PLACEHOLDER" in text


def test_load_uses_the_repo_file_from_any_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    catalog = load_route_catalog()
    assert any(model.id == "fake-small" and model.status == "active" for model in catalog.models)


def test_load_explicit_path_and_rejects_missing_or_malformed_yaml(tmp_path):
    path = tmp_path / "route_table.yaml"
    path.write_text(yaml.safe_dump(_document()), encoding="utf-8")
    loaded = load_route_catalog(path)
    assert loaded.catalog_version == "catalog-test"
    assert loaded.models[0].id == "fake-small"

    missing = tmp_path / "missing.yaml"
    with pytest.raises(RouteCatalogError, match="not found"):
        load_route_catalog(missing)
    path.write_text(":\n  - [", encoding="utf-8")
    with pytest.raises(RouteCatalogError, match="not valid YAML"):
        load_route_catalog(path)
    path.write_text("[]\n", encoding="utf-8")
    with pytest.raises(RouteCatalogError, match="must be a mapping"):
        load_route_catalog(path)
    path.write_text("", encoding="utf-8")
    with pytest.raises(RouteCatalogError, match="must be a mapping"):
        load_route_catalog(path)


@pytest.mark.parametrize(
    ("path", "value", "fragment"),
    [
        ("schema_version", "route-table/v1", "schema_version"),
        ("schema_version", " route-table/v0", "schema_version"),
        ("catalog_version", "", "catalog_version"),
        ("catalog_version", " catalog-test", "catalog_version"),
        ("models", {}, "models must be a list"),
        ("models.0.status", "Active", "status"),
        ("models.0.status", "retired", "status"),
        ("models.0.status", True, "status"),
        ("models.0.cost_rank", -1, "cost_rank"),
        ("models.0.cost_rank", True, "cost_rank"),
        ("models.0.cost_rank", 1.5, "cost_rank"),
        ("models.0.cost_rank", "0", "cost_rank"),
        ("models.0.latency_rank", -1, "latency_rank"),
        ("models.0.latency_rank", False, "latency_rank"),
        ("models.0.max_context_tokens", 0, "max_context_tokens"),
        ("models.0.max_context_tokens", -5, "max_context_tokens"),
        ("models.0.max_context_tokens", "placeholder", "max_context_tokens"),
        ("models.0.max_context_tokens", "8192", "max_context_tokens"),
        ("models.0.max_context_tokens", True, "max_context_tokens"),
        ("models.0.supports_json", "true", "supports_json"),
        ("models.0.local", "yes", "local"),
        ("models.0.task_types", [], "task_types"),
        ("models.0.task_types", "code_review", "task_types"),
        ("models.0.task_types", ["code_review", "code_review"], "duplicate"),
        ("models.0.task_types", [""], "task_types"),
        ("models.0.id", "", "model id"),
        ("models.0.provider", "  ", "provider"),
        ("task_policies.code_review.min_confidence", 1.1, "min_confidence"),
        ("task_policies.code_review.min_confidence", -0.01, "min_confidence"),
        ("task_policies.code_review.min_confidence", True, "min_confidence"),
        ("task_policies.code_review.min_confidence", "0.5", "min_confidence"),
        ("task_policies.code_review.max_cost_usd", 1.25, "max_cost_usd"),
        ("task_policies.code_review.max_cost_usd", 1, "max_cost_usd"),
        ("task_policies.code_review.max_cost_usd", "-1", "max_cost_usd"),
        ("task_policies.code_review.max_cost_usd", "1e-3", "max_cost_usd"),
        ("task_policies.code_review.max_cost_usd", "00.5", "max_cost_usd"),
        ("task_policies.code_review.max_cost_usd", "placeholder", "max_cost_usd"),
        ("task_policies.code_review.max_latency_ms", 0, "max_latency_ms"),
        ("task_policies.code_review.max_latency_ms", True, "max_latency_ms"),
        ("task_policies.code_review.max_latency_ms", "1000", "max_latency_ms"),
        ("task_policies.code_review.high_impact", "yes", "high_impact"),
        ("task_policies.code_review.fallback_on", ["timeout", "timeout"], "duplicate"),
        ("task_policies.code_review.fallback_on", ["low_confidence"], "fallback_on"),
        ("task_policies.code_review.fallback_on", "timeout", "fallback_on"),
        ("task_policies.code_review.escalate_on", ["timeout"], "escalate_on"),
        ("task_policies.code_review.escalate_on", ["low_confidence", "low_confidence"], "duplicate"),
    ],
)
def test_parse_rejects_invalid_fields(path, value, fragment):
    document = _document()
    _set_path(document, path, value)
    with pytest.raises(RouteCatalogError, match=fragment):
        parse_route_catalog(document)


def test_parse_rejects_duplicate_ids_unknown_keys_and_missing_policies():
    duplicate = _document()
    duplicate["models"][1]["id"] = "fake-small"
    with pytest.raises(RouteCatalogError, match="duplicate model id"):
        parse_route_catalog(duplicate)

    unknown = _document()
    unknown["prices"] = []
    with pytest.raises(RouteCatalogError, match="unknown route table fields"):
        parse_route_catalog(unknown)

    secret = _document()
    secret["models"][0]["api_key"] = "sk-test"
    with pytest.raises(RouteCatalogError, match="unknown model fields"):
        parse_route_catalog(secret)

    missing = _document()
    missing["models"][0]["task_types"] = ["schema_agent"]
    with pytest.raises(RouteCatalogError, match="task_policies missing"):
        parse_route_catalog(missing)

    with pytest.raises(RouteCatalogError, match="must be a mapping"):
        parse_route_catalog([])  # type: ignore[arg-type]


def test_parse_accepts_boundary_confidence_and_decimal_caps():
    document = _document()
    document["task_policies"]["code_review"]["min_confidence"] = 0
    document["task_policies"]["code_review"]["max_cost_usd"] = "0.50"
    document["task_policies"]["code_review"]["max_latency_ms"] = 1500
    document["models"][0]["max_context_tokens"] = 1024
    catalog = parse_route_catalog(document)
    policy = catalog.task_policies["code_review"]
    assert policy.min_confidence == 0.0
    assert policy.max_cost_usd == "0.50"
    assert policy.max_latency_ms == 1500
    assert catalog.models[0].max_context_tokens == 1024
    document["task_policies"]["code_review"]["min_confidence"] = 1
    assert parse_route_catalog(document).task_policies["code_review"].min_confidence == 1.0


@pytest.mark.parametrize(
    ("raw", "enabled"),
    [
        (None, False),
        ("", False),
        ("0", False),
        ("false", False),
        ("FALSE", False),
        ("no", False),
        ("on", False),
        ("ON", False),
        ("y", False),
        ("2", False),
        ("1", True),
        ("true", True),
        ("TRUE", True),
        (" yes ", True),
        ("Yes", True),
    ],
)
def test_route_catalog_flag_is_default_off(raw, enabled):
    env = {} if raw is None else {"MIDPLANE_ROUTE_CATALOG": raw}
    assert route_catalog_enabled_from_env(env) is enabled


def test_flag_mapping_does_not_read_process_environ(monkeypatch):
    monkeypatch.setenv("MIDPLANE_ROUTE_CATALOG", "yes")
    assert route_catalog_enabled_from_env() is True
    assert route_catalog_enabled_from_env({}) is False
    monkeypatch.setenv("MIDPLANE_ROUTE_CATALOG", "on")
    assert route_catalog_enabled_from_env() is False


def test_catalog_policy_selects_active_models_and_records_the_budget():
    catalog = load_route_catalog()
    policy = CatalogRoutingPolicy(catalog)
    choice = policy.choose("code_review", DEFAULT_BUDGET, {"models": []})
    assert choice["kind"] == "route"
    assert choice["task_type"] == "code_review"
    assert choice["primary"] == "fake-small"
    assert choice["fallback"] == "fake-large"
    assert choice["catalog_version"] == "catalog-v0"
    assert "error" not in choice
    assert choice["criteria"] == {
        "task_type": "code_review",
        "cost": DEFAULT_BUDGET["max_cost"],
        "latency": DEFAULT_BUDGET["max_latency_ms"],
        "confidence": DEFAULT_BUDGET["min_confidence"],
    }
    meta = choice["policy"]
    assert meta["name"] == "catalog_v0"
    assert meta["schema_version"] == "route-table/v0"
    assert meta["ranked"] == ["fake-small", "fake-large"]
    assert "tier-fast-placeholder" not in meta["ranked"]
    assert "tier-strong-placeholder" not in meta["ranked"]
    assert meta["max_cost_usd"] == "PLACEHOLDER"
    assert meta["high_impact"] is False


def test_choose_model_delegates_to_the_catalog_policy():
    catalog = load_route_catalog()
    policy = CatalogRoutingPolicy(catalog)
    assert not isinstance(policy, CostLatencyRoutingPolicy)
    via = choose_model("schema_agent", DEFAULT_BUDGET, DEFAULT_ROUTE_TABLE, policy=policy)
    direct = policy.choose("schema_agent", DEFAULT_BUDGET, DEFAULT_ROUTE_TABLE)
    assert via == direct
    assert via["primary"] == "fake-small"
    assert via["fallback"] == "fake-large"
    assert set(via["criteria"]) == {"task_type", "cost", "latency", "confidence"}
    empty = choose_model("clearance", DEFAULT_BUDGET, {"models": []}, policy=policy)
    assert empty["primary"] == "fake-small"
    assert empty["policy"]["high_impact"] is True
    assert empty["catalog_version"] == "catalog-v0"


def test_placeholders_and_disabled_models_are_excluded():
    document = _document()
    document["models"] = [
        _model("tier-fast-placeholder", cost=0, latency=0, status="placeholder", provider="unconfirmed", local=False),
        _model("retired", cost=0, latency=0, status="disabled"),
        _model("fake-small", cost=5, latency=4, status="active"),
    ]
    policy = CatalogRoutingPolicy(parse_route_catalog(document))
    choice = policy.choose("code_review", DEFAULT_BUDGET, DEFAULT_ROUTE_TABLE)
    assert choice["primary"] == "fake-small"
    assert choice["fallback"] is None
    assert choice["policy"]["ranked"] == ["fake-small"]


def test_no_eligible_model_when_nothing_active_matches():
    document = _document()
    document["models"] = [
        _model("tier-fast-placeholder", status="placeholder", provider="unconfirmed", local=False)
    ]
    choice = CatalogRoutingPolicy(parse_route_catalog(document)).choose(
        "code_review", DEFAULT_BUDGET, {"models": []}
    )
    assert choice["primary"] is None
    assert choice["fallback"] is None
    assert choice["error"] == "no_eligible_model"
    assert choice["policy"]["ranked"] == []
    assert set(choice["criteria"]) == {"task_type", "cost", "latency", "confidence"}


def test_task_type_eligibility_is_exact():
    document = _document()
    document["models"] = [_model("schema-only", task_types=["schema_agent"])]
    document["task_policies"]["schema_agent"] = _policy()
    policy = CatalogRoutingPolicy(parse_route_catalog(document))
    missed = policy.choose("code_review", DEFAULT_BUDGET, {})
    assert missed["error"] == "no_eligible_model"
    hit = policy.choose("schema_agent", DEFAULT_BUDGET, {})
    assert hit["primary"] == "schema-only"
    assert hit["fallback"] is None


def test_equal_ranks_break_ties_by_id_not_file_order():
    document = _document()
    document["models"] = [
        _model("zeta", cost=0, latency=0),
        _model("alpha", cost=0, latency=0),
    ]
    choice = CatalogRoutingPolicy(parse_route_catalog(document)).choose(
        "code_review", DEFAULT_BUDGET, {}
    )
    assert choice["primary"] == "alpha"
    assert choice["fallback"] == "zeta"


def test_priors_match_the_router_bonus_and_keep_equal_signals_stable():
    policy = CatalogRoutingPolicy(load_route_catalog())
    equal = {
        "fake-small": {"expected_free_energy": 0.4, "precision": 0.5},
        "fake-large": {"expected_free_energy": 0.4, "precision": 0.5},
    }
    stayed = policy.choose("code_review", DEFAULT_BUDGET, {}, priors=equal)
    assert stayed["primary"] == "fake-small"
    assert stayed["fallback"] == "fake-large"

    level = policy.choose(
        "code_review",
        DEFAULT_BUDGET,
        {},
        priors={"fake-large": {"expected_free_energy": 0.0, "precision": 1.0}},
    )
    assert level["primary"] == "fake-small"

    flipped = policy.choose(
        "code_review",
        DEFAULT_BUDGET,
        {},
        priors={"fake-large": {"expected_free_energy": 0.0, "precision": 1.1}},
    )
    assert flipped["primary"] == "fake-large"
    assert flipped["fallback"] == "fake-small"
    assert flipped["policy"]["ranked"] == ["fake-large", "fake-small"]


def test_choose_rejects_bad_call_shapes():
    policy = CatalogRoutingPolicy(load_route_catalog())
    with pytest.raises(RouteCatalogError, match="task_type"):
        policy.choose(None, DEFAULT_BUDGET, {})  # type: ignore[arg-type]
    with pytest.raises(RouteCatalogError, match="budget"):
        policy.choose("code_review", {}, {})
    with pytest.raises(RouteCatalogError, match="table"):
        policy.choose("code_review", DEFAULT_BUDGET, [])  # type: ignore[arg-type]
    with pytest.raises(RouteCatalogError, match="priors"):
        policy.choose("code_review", DEFAULT_BUDGET, {}, priors=["fake-small"])  # type: ignore[arg-type]
    with pytest.raises(RouteCatalogError, match="catalog"):
        CatalogRoutingPolicy(object())  # type: ignore[arg-type]


def test_outcome_accepts_at_the_policy_threshold():
    decision = CatalogRoutingPolicy(load_route_catalog()).choose("code_review", DEFAULT_BUDGET, {})
    assert evaluate_step_outcome(decision, confidence=0.5) == {
        "action": "accept",
        "reason": "accepted",
    }
    assert evaluate_step_outcome(decision, confidence=1) == {
        "action": "accept",
        "reason": "accepted",
    }
    tight_budget = {"max_cost": 0.25, "max_latency_ms": 1500, "min_confidence": 0.9}
    recorded = CatalogRoutingPolicy(load_route_catalog()).choose("code_review", tight_budget, {})
    assert recorded["criteria"]["confidence"] == 0.9
    assert recorded["policy"]["min_confidence"] == 0.5
    assert evaluate_step_outcome(recorded, confidence=0.6)["action"] == "accept"


@pytest.mark.parametrize("kind", ["timeout", "provider_error", "unparseable"])
def test_outcome_falls_back_on_configured_errors(kind):
    decision = CatalogRoutingPolicy(load_route_catalog()).choose("code_review", DEFAULT_BUDGET, {})
    assert evaluate_step_outcome(decision, confidence=0.1, error_kind=kind) == {
        "action": "fallback",
        "reason": kind,
    }


def test_outcome_escalates_on_low_confidence_and_high_impact():
    policy = CatalogRoutingPolicy(load_route_catalog())
    review = policy.choose("code_review", DEFAULT_BUDGET, {})
    assert evaluate_step_outcome(review, confidence=0.49) == {
        "action": "escalate",
        "reason": "low_confidence",
    }
    clearance = policy.choose("clearance", DEFAULT_BUDGET, {})
    assert evaluate_step_outcome(clearance, confidence=0.2) == {
        "action": "escalate",
        "reason": "low_confidence",
    }
    assert evaluate_step_outcome(clearance, confidence=0.99) == {
        "action": "escalate",
        "reason": "high_impact",
    }
    assert evaluate_step_outcome(clearance, confidence=0.99, error_kind="timeout") == {
        "action": "fallback",
        "reason": "timeout",
    }


def test_outcome_escalates_when_fallback_is_missing_or_the_error_is_unknown():
    document = _document()
    document["models"] = [_model("only")]
    decision = CatalogRoutingPolicy(parse_route_catalog(document)).choose(
        "code_review", DEFAULT_BUDGET, {}
    )
    assert decision["fallback"] is None
    assert evaluate_step_outcome(decision, confidence=0.9, error_kind="timeout") == {
        "action": "escalate",
        "reason": "fallback_unavailable",
    }
    shared = CatalogRoutingPolicy(load_route_catalog()).choose("code_review", DEFAULT_BUDGET, {})
    shared["fallback"] = shared["primary"]
    assert evaluate_step_outcome(shared, confidence=0.9, error_kind="provider_error")["reason"] == (
        "fallback_unavailable"
    )
    assert evaluate_step_outcome(shared, confidence=0.9, error_kind="rate_limit") == {
        "action": "escalate",
        "reason": "unhandled_error",
    }
    assert evaluate_step_outcome(shared, confidence=0.9, error_kind="Timeout")["reason"] == (
        "unhandled_error"
    )


def test_outcome_escalates_invalid_confidence_and_a_missing_route():
    decision = CatalogRoutingPolicy(load_route_catalog()).choose("schema_agent", DEFAULT_BUDGET, {})
    for confidence in (True, False, None, "0.9", 1.01, -0.01, float("nan")):
        assert evaluate_step_outcome(decision, confidence=confidence) == {
            "action": "escalate",
            "reason": "invalid_confidence",
        }
    empty = _document()
    empty["models"] = [_model("slot", status="placeholder", provider="unconfirmed", local=False)]
    missed = CatalogRoutingPolicy(parse_route_catalog(empty)).choose("code_review", DEFAULT_BUDGET, {})
    assert evaluate_step_outcome(missed, confidence=1.0) == {
        "action": "escalate",
        "reason": "no_eligible_model",
    }
    with pytest.raises(RouteCatalogError, match="route_decision"):
        evaluate_step_outcome([], confidence=0.5)  # type: ignore[arg-type]


def test_outcome_gates_are_independent():
    document = _document()
    document["task_policies"]["code_review"] = _policy(high_impact=True, escalate=["low_confidence"])
    confident = CatalogRoutingPolicy(parse_route_catalog(document)).choose(
        "code_review", DEFAULT_BUDGET, {}
    )
    assert evaluate_step_outcome(confident, confidence=0.9)["action"] == "accept"
    assert evaluate_step_outcome(confident, confidence=0.1)["reason"] == "low_confidence"

    document["task_policies"]["code_review"] = _policy(high_impact=False, escalate=[])
    loose = CatalogRoutingPolicy(parse_route_catalog(document)).choose(
        "code_review", DEFAULT_BUDGET, {}
    )
    assert evaluate_step_outcome(loose, confidence=0.0) == {
        "action": "accept",
        "reason": "accepted",
    }

    bare = {
        "primary": "fake-small",
        "fallback": "fake-large",
        "policy": {"fallback_on": [], "escalate_on": []},
    }
    assert evaluate_step_outcome(bare, confidence=0.9) == {
        "action": "escalate",
        "reason": "missing_task_policy",
    }


def test_spec_and_default_path_live_next_to_the_package():
    root = Path(__file__).resolve().parents[1]
    assert (root / "docs" / "architecture" / "model-routing-v0.md").is_file()
    assert default_route_table_path() == root / "config" / "route_table.yaml"
