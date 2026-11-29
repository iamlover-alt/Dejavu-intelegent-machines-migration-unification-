#!/usr/bin/env python3
"""Compare the live contracts to the committed snapshots.

    python scripts/contract_diff.py
    python scripts/contract_diff.py --update
    MIDPLANE_UPDATE_CONTRACTS=1 python scripts/contract_diff.py
"""

from __future__ import annotations

from midplane.contracts.diff import main

if __name__ == "__main__":
    raise SystemExit(main())
