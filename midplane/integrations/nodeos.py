"""Optional NodeOS advisory prior. Off unless MIDPLANE_NODEOS is set.

The field returns signals only. It cannot start a run, call a tool, or write
an episode. Cohorts exist for one request and are not stored.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping, Protocol, Sequence

from midplane.ids import new_ulid

DEFAULT_TTL_SECONDS = 30
DEFAULT_MESSAGE_BUDGET = 4
_SIGNAL_KEYS = ("route", "expected_free_energy", "uncertainty", "precision")


def nodeos_enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get("MIDPLANE_NODEOS", "").strip().lower() in {"1", "true", "yes", "on"}


def nodeos_budget_from_env(env: Mapping[str, str] | None = None) -> int:
    source = os.environ if env is None else env
    raw = source.get("MIDPLANE_NODEOS_MESSAGE_BUDGET", str(DEFAULT_MESSAGE_BUDGET))
    return max(0, int(raw))


def nodeos_ttl_from_env(env: Mapping[str, str] | None = None) -> int:
    source = os.environ if env is None else env
    raw = source.get("MIDPLANE_NODEOS_COHORT_TTL", str(DEFAULT_TTL_SECONDS))
    return max(1, int(raw))


@dataclass(frozen=True)
class RouteSignal:
    route: str
    expected_free_energy: float
    uncertainty: float
    precision: float

    def as_dict(self) -> dict:
        return {
            "route": self.route,
            "expected_free_energy": self.expected_free_energy,
            "uncertainty": self.uncertainty,
            "precision": self.precision,
        }


@dataclass(frozen=True)
class Advisory:
    """Signals and ids only. No beliefs, messages, or shared latent state."""

    decision_id: str
    cohort_id: str
    ttl_seconds: int
    messages: int
    budget: int
    deferred: int
    signals: tuple[RouteSignal, ...]

    def as_dict(self) -> dict:
        return {
            "decision_id": self.decision_id,
            "cohort_id": self.cohort_id,
            "ttl_seconds": self.ttl_seconds,
            "messages": self.messages,
            "budget": self.budget,
            "deferred": self.deferred,
            "signals": [item.as_dict() for item in self.signals],
        }


class NodeOSField(Protocol):
    def advise(self, routes: Sequence[str], *, budget: int, ttl_seconds: int) -> Advisory:
        """Return advisory signals for this request. Discard the cohort after."""


class FakeNodeOSField:
    """Deterministic signals. Equal defaults do not outrank cost order."""

    def __init__(self, signals: Mapping[str, Mapping] | None = None) -> None:
        self._signals = {key: dict(value) for key, value in (signals or {}).items()}
        self.calls = 0

    def advise(self, routes: Sequence[str], *, budget: int, ttl_seconds: int) -> Advisory:
        self.calls += 1
        sent: list[RouteSignal] = []
        deferred = 0
        for route in routes:
            if len(sent) >= budget:
                deferred += 1
                continue
            raw = dict(self._signals.get(route) or {})
            raw.pop("action", None)
            raw.pop("belief", None)
            raw.pop("state", None)
            sent.append(
                RouteSignal(
                    route=str(route),
                    expected_free_energy=float(raw.get("expected_free_energy", 0.4)),
                    uncertainty=float(raw.get("uncertainty", 0.2)),
                    precision=float(raw.get("precision", 0.5)),
                )
            )
        return Advisory(
            decision_id=new_ulid(),
            cohort_id=new_ulid(),
            ttl_seconds=ttl_seconds,
            messages=len(sent),
            budget=budget,
            deferred=deferred,
            signals=tuple(sent),
        )


def priors_from_advisory(advisory: Advisory) -> dict[str, dict]:
    """Numeric prior only. Drops anything that is not a signal."""

    priors: dict[str, dict] = {}
    for signal in advisory.signals:
        body = signal.as_dict()
        priors[signal.route] = {key: body[key] for key in _SIGNAL_KEYS}
    return priors
