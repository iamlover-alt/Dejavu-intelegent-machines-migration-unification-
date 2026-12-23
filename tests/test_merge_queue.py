"""Link checks for docs/plan/merge-queue.md."""

from __future__ import annotations

import re
from pathlib import Path

QUEUE = Path(__file__).resolve().parents[1] / "docs" / "plan" / "merge-queue.md"
REPO = "iamlover-alt/Dejavu-intelegent-machines-migration-unification-"
LINK = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
PR_NUMBER = re.compile(r"#(\d+)\b")
HEADER = (
    "| Order | PR | Title | Depends on | Conflicts with | CI status | Rebase needed | Safety gate |"
)


def test_every_pr_number_in_the_merge_queue_is_linked():
    text = QUEUE.read_text(encoding="utf-8")
    for label, url in LINK.findall(text):
        for number in PR_NUMBER.findall(label):
            prefix = f"https://github.com/{REPO}/pull/{number}"
            assert url == prefix or url.startswith(prefix + "#"), (
                f"#{number} in {label!r} points at {url!r}"
            )
    bare = PR_NUMBER.findall(LINK.sub(" ", text))
    assert bare == [], f"unlinked PR numbers: {bare}"


def test_merge_queue_table_names_the_queue_columns():
    text = QUEUE.read_text(encoding="utf-8")
    assert HEADER in text


def test_merge_queue_relative_links_resolve():
    text = QUEUE.read_text(encoding="utf-8")
    for _label, url in LINK.findall(text):
        if url.startswith(("http://", "https://", "#")):
            continue
        path = (QUEUE.parent / url.split("#", 1)[0]).resolve()
        assert path.is_file(), url


def test_merge_queue_states_that_william_must_approve_and_nothing_merges():
    text = QUEUE.read_text(encoding="utf-8")
    assert "Merging needs William's yes." in text
    assert "Nothing in this file merges" in text
