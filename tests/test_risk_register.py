"""Format checks for docs/plan/risk-register.md and the R-001 dependency drift guard."""

from __future__ import annotations

import re
from importlib import metadata
from pathlib import Path

import pytest

REGISTER = Path(__file__).resolve().parents[1] / "docs" / "plan" / "risk-register.md"

COLUMNS = ["ID", "Risk", "Likelihood", "Impact", "Owner bot", "Mitigation", "Status", "Evidence"]
LEVELS = {"low", "medium", "high"}
STATUSES = {"open", "mitigating", "accepted", "closed"}
OWNERS = {"Platform Architect", "Neutral Ops", "Skeptic Lab", "Clearance Orchestrator", "William Peterson"}
ID_PATTERN = re.compile(r"^R-\d{3}$")


def _split_row(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def register_rows() -> list[dict[str, str]]:
    text = REGISTER.read_text(encoding="utf-8")
    section = text.split("## Register", 1)[1].split("\n## ", 1)[0]
    lines = [line for line in section.splitlines() if line.strip().startswith("|")]
    header = _split_row(lines[0])
    assert header == COLUMNS, f"register header must be {COLUMNS}, got {header}"
    rows = []
    for line in lines[2:]:
        cells = _split_row(line)
        assert len(cells) == len(COLUMNS), f"row has {len(cells)} cells, expected {len(COLUMNS)}: {line}"
        rows.append(dict(zip(COLUMNS, cells)))
    return rows


def test_register_has_rows():
    assert register_rows(), "risk register has no rows"


def test_register_rows_are_well_formed():
    rows = register_rows()
    ids = [row["ID"] for row in rows]
    assert len(ids) == len(set(ids)), f"duplicate risk ids: {ids}"
    for row in rows:
        rid = row["ID"]
        assert ID_PATTERN.match(rid), f"bad risk id {rid!r}"
        assert row["Likelihood"] in LEVELS, f"{rid}: likelihood {row['Likelihood']!r}"
        assert row["Impact"] in LEVELS, f"{rid}: impact {row['Impact']!r}"
        assert row["Status"] in STATUSES, f"{rid}: status {row['Status']!r}"
        assert row["Owner bot"] in OWNERS, f"{rid}: owner {row['Owner bot']!r}"
        for column in ("Risk", "Mitigation", "Evidence"):
            assert row[column], f"{rid}: {column} is empty"


def test_register_relative_links_resolve():
    for row in register_rows():
        for target in re.findall(r"\]\(([^)]+)\)", row["Evidence"] + " " + row["Mitigation"]):
            if target.startswith(("http://", "https://")):
                continue
            path = (REGISTER.parent / target.split("#", 1)[0]).resolve()
            assert path.exists(), f"{row['ID']}: evidence link {target!r} does not resolve"


def _version(dist: str) -> tuple[int, ...] | None:
    try:
        raw = metadata.version(dist)
    except metadata.PackageNotFoundError:
        return None
    return tuple(int(part) for part in re.findall(r"\d+", raw)[:3])


def test_r001_fastapi_opentelemetry_drift_guard():
    """R-001: fastapi 0.165 calls opentelemetry get_logger positionally; 1.46 rejects that."""
    fastapi = _version("fastapi")
    otel = _version("opentelemetry-api")
    if fastapi is None or otel is None:
        pytest.skip("fastapi or opentelemetry-api not installed")
    if fastapi[:2] == (0, 165) and otel[:2] >= (1, 46):
        pytest.fail(
            "R-001 dependency drift: fastapi "
            f"{metadata.version('fastapi')} with opentelemetry-api {metadata.version('opentelemetry-api')} "
            "breaks every gateway request. Pin opentelemetry-api<1.46 (see docs/plan/risk-register.md)."
        )
