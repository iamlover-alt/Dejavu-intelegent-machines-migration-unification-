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

RECONCILE with dev_guild_prompt_templates.md if the training prompt must be the
guild template rather than this reconstruction.
RECONCILE with episode_schema.sql for score and created_at.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from midplane.prompts import render_code_review_prompt, render_schema_agent_prompt
from midplane.store import Episode, open_store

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


def export_episodes(
    *,
    destination: Path,
    since: str | None = None,
    min_score: float | None = None,
    source: str | None = None,
    database_url: str | None = None,
    page_size: int = 200,
) -> int:
    store = open_store(database_url)
    written = 0
    cursor = None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("w", encoding="utf-8") as handle:
            while True:
                page, cursor = store.list_episodes(
                    source=source,
                    min_score=min_score,
                    since=since,
                    cursor=cursor,
                    limit=page_size,
                )
                for episode in page:
                    handle.write(_record_line(episode))
                    written += 1
                if cursor is None:
                    break
    finally:
        store.close()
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
) -> tuple[int, int]:
    """Write disjoint train.jsonl and eval.jsonl using the flywheel record shape."""

    _check_eval_fraction(eval_fraction)
    store = open_store(database_url)
    train_count = 0
    eval_count = 0
    cursor = None
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        with (
            (out_dir / "train.jsonl").open("w", encoding="utf-8") as train_handle,
            (out_dir / "eval.jsonl").open("w", encoding="utf-8") as eval_handle,
        ):
            while True:
                page, cursor = store.list_episodes(
                    source=source,
                    min_score=min_score,
                    since=since,
                    cursor=cursor,
                    limit=page_size,
                )
                train, evaluation = split_episodes(
                    page,
                    eval_fraction=eval_fraction,
                    seed=seed,
                    min_score=min_score,
                    outcomes=outcomes,
                )
                for episode in train:
                    train_handle.write(_record_line(episode))
                    train_count += 1
                for episode in evaluation:
                    eval_handle.write(_record_line(episode))
                    eval_count += 1
                if cursor is None:
                    break
    finally:
        store.close()
    return train_count, eval_count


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
    try:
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
    except ValueError as exc:
        if str(exc) != _FRACTION_ERROR:
            raise
        print(str(exc), file=sys.stderr)
        return 2
    print(f"train={train_count} eval={eval_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
