"""CI entrypoint: readiness, graph self-test, and contract drift. No network."""

from __future__ import annotations

import tempfile
from pathlib import Path

from midplane.contracts.diff import changelog_text, collect_report, format_report
from midplane.ops.health import run_readiness, run_self_test
from midplane.store import SqliteEpisodeStore


def main() -> int:
    failed = False
    report = collect_report()
    print(format_report(report))
    if not report.accepted(changelog_text()):
        failed = True
    with tempfile.TemporaryDirectory() as directory:
        store = SqliteEpisodeStore(str(Path(directory) / "episodes.sqlite"))
        try:
            ready = run_readiness(store, retrieval_enabled=False)
            print("readiness", ready["status"])
            if ready["status"] != "ready":
                failed = True
            results = run_self_test(store)
            for item in results:
                print("self-test", item["route"], "retrieval" if item["retrieval"] else "direct", item["outcome"])
        except Exception as exc:
            print(f"self-test failed: {type(exc).__name__}: {exc}")
            failed = True
        finally:
            store.close()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
