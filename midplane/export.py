"""Export episodes as JSONL for training.

One JSON object per line, whether written to a single file or to one side of a
train/eval split:

* episode_id, source, created_at, score, score_version, outcome
* model_choice: the router record when the episode has one
* prompt: the user text reconstructed for a code_review input
* messages: [{role: user, content: prompt}, {role: assistant, content: outputs JSON}]

`--out` writes one file. `--out-dir` writes disjoint train.jsonl and eval.jsonl.
The split is a pure function of (seed, run_id), so an episode stays in the same
set across exports and the two sets never share an episode id.

Both commands ask the training-export gate first. `recorded_sign_offs()` is
empty, so this version refuses, does not open the episode database, and does
not create a file. No environment variable and no CLI flag changes that.
Passing sign-off records is the in-process seam for a later store. This module
does not ship a record.

The JSONL this module writes is a full projection (prompts and outputs). It is
not a stripped Clearance export.

RECONCILE with dev_guild_prompt_templates.md if the training prompt must be the
guild template rather than this reconstruction.
RECONCILE with episode_schema.sql for score and created_at.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Sequence

from midplane.integrations.clearance import CONSENT_DESKS
from midplane.prompts import render_code_review_prompt, render_schema_agent_prompt
from midplane.store import Episode, open_store
from midplane.training_export_gate import (
    MODALITIES,
    AuditLog,
    ExportRequest,
    GateDecision,
    LegalSignOff,
    NoTrainingExportConsent,
    TrainingExportConsentHook,
    TrainingExportDenied,
    evaluate,
    recorded_sign_offs,
)

# Owner-stated client footprint. These are labels the command puts on the
# request. They are not a conclusion about which law applies.
CLIENT_FOOTPRINT = ("US-CA", "US-IL", "US-OTHER", "EU")

SOURCES = ("dev_guild", "trading", "app")
_BUCKETS = 10_000
_FRACTION_ERROR = "eval_fraction must be between 0 and 1"


def training_record(episode: Episode) -> dict:
    inputs = episode.inputs or {}
    if inputs.get("role") == "schema_agent" or inputs.get("agent") == "schema_agent":
        prompt = render_schema_agent_prompt(
            goal=str(inputs.get("goal") or inputs.get("instructions") or ""),
            constraints=inputs.get("constraints") if isinstance(inputs.get("constraints"), dict) else {},
        )
    else:
        prompt = render_code_review_prompt(
            repo=str(inputs.get("repo", "")),
            instructions=str(inputs.get("instructions", "")),
            diff=str(inputs.get("diff", "")),
        )
    assistant = json.dumps(episode.outputs, sort_keys=True, separators=(",", ":"))
    model_choice = next(
        (
            item
            for item in episode.model_choices
            if isinstance(item, dict) and item.get("kind") == "route"
        ),
        None,
    )
    return {
        "episode_id": episode.run_id,
        "source": episode.source,
        "created_at": episode.created_at,
        "score": episode.quality_score,
        "score_version": episode.score_version,
        "outcome": episode.outcome,
        "model_choice": model_choice,
        "prompt": prompt,
        "messages": [
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": assistant},
        ],
    }


def _record_line(episode: Episode) -> str:
    return json.dumps(training_record(episode), separators=(",", ":"), sort_keys=True) + "\n"


def _check_eval_fraction(eval_fraction: float) -> None:
    if not 0.0 <= eval_fraction <= 1.0:
        raise ValueError(_FRACTION_ERROR)


def is_eval(run_id: str, *, eval_fraction: float, seed: str = "") -> bool:
    digest = hashlib.sha256(f"{seed}:{run_id}".encode()).digest()
    bucket = int.from_bytes(digest[:8], "big") % _BUCKETS
    return bucket < round(eval_fraction * _BUCKETS)


def split_episodes(
    episodes: list[Episode],
    *,
    eval_fraction: float = 0.2,
    seed: str = "",
    min_score: float | None = None,
    outcomes: set[str] | None = None,
) -> tuple[list[Episode], list[Episode]]:
    _check_eval_fraction(eval_fraction)
    train: list[Episode] = []
    evaluation: list[Episode] = []
    for episode in episodes:
        if min_score is not None and episode.quality_score < min_score:
            continue
        if outcomes is not None and episode.outcome not in outcomes:
            continue
        target = evaluation if is_eval(episode.run_id, eval_fraction=eval_fraction, seed=seed) else train
        target.append(episode)
    return train, evaluation


def _string_list(value: object) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple)):
        found: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                found.append(item.strip())
        return found
    return []


def _dicts(value: object) -> list[dict]:
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _blobs(episode: Episode) -> list[dict]:
    blobs = [episode.inputs or {}]
    blobs.extend(_dicts(episode.trace))
    return blobs


def _is_clearance(episode: Episode) -> bool:
    if episode.source == "clearance":
        return True
    inputs = episode.inputs or {}
    if any(inputs.get(key) == "clearance" for key in ("task_type", "role", "agent")):
        return True
    for event in _dicts(episode.trace):
        if event.get("node") == "clearance" or event.get("role") == "clearance":
            return True
    steps = (episode.plan or {}).get("steps")
    return isinstance(steps, list) and "clearance" in steps


def _consent_desk(episode: Episode) -> bool:
    found: set[str] = set()
    for blob in _blobs(episode):
        found.update(_string_list(blob.get("agent_id")))
        found.update(_string_list(blob.get("agent_ids")))
    return any(item in CONSENT_DESKS for item in found)


def _declared_modalities(episode: Episode) -> list[str]:
    found: list[str] = []
    for blob in _blobs(episode):
        for key in ("modality", "modalities"):
            for item in _string_list(blob.get(key)):
                name = item.lower()
                if name not in found:
                    found.append(name)
    return found


def _subjects(episode: Episode) -> list[str]:
    found: list[str] = []
    for blob in _blobs(episode):
        for key in ("subject", "subjects", "subject_id", "subject_ids"):
            for item in _string_list(blob.get(key)):
                if item not in found:
                    found.append(item)
    return found


def classify_episodes_for_export(episodes: Sequence[Episode]) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Data classes, modalities, and subject ids for rows this command would write.

    The result is always a full projection. Structural markers only: this does
    not scan brief text, handoff text, or diffs for a face or a voice. A
    consent-desk id with no declared modality requires every modality. A
    declared modality the gate does not know is passed through so the gate
    denies it.
    """

    classes = ["interaction"]
    modalities: list[str] = []
    subjects: list[str] = []
    desk = False
    for episode in episodes:
        if _is_clearance(episode) and "clearance_run" not in classes:
            classes.append("clearance_run")
        if _consent_desk(episode):
            desk = True
        for name in _declared_modalities(episode):
            if name not in modalities:
                modalities.append(name)
        for subject in _subjects(episode):
            if subject not in subjects:
                subjects.append(subject)
    if desk:
        unknown = [name for name in modalities if name not in MODALITIES]
        modalities = [name for name in MODALITIES] + unknown
    return tuple(classes), tuple(modalities), tuple(subjects)


def _request_for(
    purpose: str,
    *,
    data_classes: tuple[str, ...],
    modalities: tuple[str, ...],
    subject_ids: tuple[str, ...],
) -> ExportRequest:
    return ExportRequest(
        purpose=purpose,
        data_classes=data_classes,
        jurisdictions=CLIENT_FOOTPRINT,
        modalities=modalities,
        subject_ids=subject_ids,
        projection="full",
    )


def _unconfigured_request(purpose: str) -> ExportRequest:
    return _request_for(purpose, data_classes=("interaction",), modalities=(), subject_ids=())


def _authorize(
    episodes: Sequence[Episode],
    *,
    purposes: tuple[str, ...],
    sign_offs: Sequence[LegalSignOff],
    consent_hook: TrainingExportConsentHook,
    audit_log: AuditLog,
    now: datetime | None,
) -> GateDecision | None:
    data_classes, modalities, subject_ids = classify_episodes_for_export(episodes)
    denied: GateDecision | None = None
    for purpose in purposes:
        decision = evaluate(
            _request_for(
                purpose,
                data_classes=data_classes,
                modalities=modalities,
                subject_ids=subject_ids,
            ),
            sign_offs=sign_offs,
            consent_hook=consent_hook,
            audit_log=audit_log,
            now=now,
        )
        if not decision.allowed and denied is None:
            denied = decision
    return denied


def _resolve_sign_offs(sign_offs: Sequence[LegalSignOff] | None) -> tuple[LegalSignOff, ...]:
    if sign_offs is None:
        return recorded_sign_offs()
    return tuple(sign_offs)


def _refuse_unconfigured(
    purposes: tuple[str, ...],
    *,
    consent_hook: TrainingExportConsentHook,
    audit_log: AuditLog,
    now: datetime | None,
) -> None:
    denied: GateDecision | None = None
    for purpose in purposes:
        decision = evaluate(
            _unconfigured_request(purpose),
            sign_offs=(),
            consent_hook=consent_hook,
            audit_log=audit_log,
            now=now,
        )
        if denied is None:
            denied = decision
    assert denied is not None
    raise TrainingExportDenied(denied)


def _load_episodes(
    *,
    since: str | None,
    min_score: float | None,
    source: str | None,
    database_url: str | None,
    page_size: int,
) -> list[Episode]:
    store = open_store(database_url)
    episodes: list[Episode] = []
    cursor = None
    try:
        while True:
            page, cursor = store.list_episodes(
                source=source,
                min_score=min_score,
                since=since,
                cursor=cursor,
                limit=page_size,
            )
            episodes.extend(page)
            if cursor is None:
                break
    finally:
        store.close()
    return episodes


def export_episodes(
    *,
    destination: Path,
    since: str | None = None,
    min_score: float | None = None,
    source: str | None = None,
    database_url: str | None = None,
    page_size: int = 200,
    sign_offs: Sequence[LegalSignOff] | None = None,
    consent_hook: TrainingExportConsentHook | None = None,
    audit_log: AuditLog | None = None,
    now: datetime | None = None,
) -> int:
    log = audit_log if audit_log is not None else AuditLog()
    hook = consent_hook if consent_hook is not None else NoTrainingExportConsent()
    records = _resolve_sign_offs(sign_offs)
    if not records:
        _refuse_unconfigured(("training",), consent_hook=hook, audit_log=log, now=now)
    episodes = _load_episodes(
        since=since,
        min_score=min_score,
        source=source,
        database_url=database_url,
        page_size=page_size,
    )
    denied = _authorize(
        episodes,
        purposes=("training",),
        sign_offs=records,
        consent_hook=hook,
        audit_log=log,
        now=now,
    )
    if denied is not None:
        raise TrainingExportDenied(denied)
    destination.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with destination.open("w", encoding="utf-8") as handle:
        for episode in episodes:
            handle.write(_record_line(episode))
            written += 1
    return written


def export_train_eval(
    *,
    out_dir: Path,
    eval_fraction: float = 0.2,
    seed: str = "",
    since: str | None = None,
    min_score: float | None = None,
    source: str | None = None,
    outcomes: set[str] | None = None,
    database_url: str | None = None,
    page_size: int = 200,
    sign_offs: Sequence[LegalSignOff] | None = None,
    consent_hook: TrainingExportConsentHook | None = None,
    audit_log: AuditLog | None = None,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Write disjoint train.jsonl and eval.jsonl using the flywheel record shape.

    Refuses before opening the database when no sign-off is recorded. The eval
    file is an eval-set export, not publication of eval results.
    """

    _check_eval_fraction(eval_fraction)
    log = audit_log if audit_log is not None else AuditLog()
    hook = consent_hook if consent_hook is not None else NoTrainingExportConsent()
    records = _resolve_sign_offs(sign_offs)
    if not records:
        _refuse_unconfigured(
            ("training", "eval_set_export"),
            consent_hook=hook,
            audit_log=log,
            now=now,
        )
    episodes = _load_episodes(
        since=since,
        min_score=min_score,
        source=source,
        database_url=database_url,
        page_size=page_size,
    )
    train: list[Episode] = []
    evaluation: list[Episode] = []
    # Split page-sized chunks the same way the unguarded writer did, so the
    # hash split stays a property of each loaded page. The gate sees the rows
    # that would be written, after the outcome filter.
    for start in range(0, len(episodes), page_size):
        page_train, page_eval = split_episodes(
            episodes[start : start + page_size],
            eval_fraction=eval_fraction,
            seed=seed,
            min_score=min_score,
            outcomes=outcomes,
        )
        train.extend(page_train)
        evaluation.extend(page_eval)
    denied = _authorize(
        [*train, *evaluation],
        purposes=("training", "eval_set_export"),
        sign_offs=records,
        consent_hook=hook,
        audit_log=log,
        now=now,
    )
    if denied is not None:
        raise TrainingExportDenied(denied)
    out_dir.mkdir(parents=True, exist_ok=True)
    with (
        (out_dir / "train.jsonl").open("w", encoding="utf-8") as train_handle,
        (out_dir / "eval.jsonl").open("w", encoding="utf-8") as eval_handle,
    ):
        for episode in train:
            train_handle.write(_record_line(episode))
        for episode in evaluation:
            eval_handle.write(_record_line(episode))
    return len(train), len(evaluation)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m midplane.export")
    parser.add_argument("--since", default=None, help="ISO-8601 UTC lower bound on created_at, inclusive")
    parser.add_argument("--min-score", type=float, default=None)
    parser.add_argument("--source", choices=SOURCES, default=None)
    parser.add_argument("--out", default=None, help="JSONL output path for one training file")
    parser.add_argument("--out-dir", default=None, help="Directory for disjoint train.jsonl and eval.jsonl")
    parser.add_argument("--eval-fraction", type=float, default=0.2)
    parser.add_argument("--seed", default="", help="Changing the seed reshuffles the train/eval split")
    parser.add_argument("--outcome", action="append", default=None, help="Keep only this outcome (repeatable)")
    parser.add_argument("--database", default=None, help="Defaults to DATABASE_URL, then MIDPLANE_DATABASE_URL")
    args = parser.parse_args(argv)
    if (args.out is None) == (args.out_dir is None):
        parser.error("pass exactly one of --out or --out-dir")
    try:
        if args.out is not None:
            count = export_episodes(
                destination=Path(args.out),
                since=args.since,
                min_score=args.min_score,
                source=args.source,
                database_url=args.database,
            )
            print(count, file=sys.stderr)
            return 0
        train_count, eval_count = export_train_eval(
            out_dir=Path(args.out_dir),
            eval_fraction=args.eval_fraction,
            seed=args.seed,
            since=args.since,
            min_score=args.min_score,
            source=args.source,
            outcomes=set(args.outcome) if args.outcome else None,
            database_url=args.database,
        )
    except TrainingExportDenied as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except ValueError as exc:
        if str(exc) != _FRACTION_ERROR:
            raise
        print(str(exc), file=sys.stderr)
        return 2
    print(f"train={train_count} eval={eval_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
