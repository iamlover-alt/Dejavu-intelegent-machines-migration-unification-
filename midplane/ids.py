"""ULIDs and content digests. No clock or network beyond the local time."""

from __future__ import annotations

import hashlib
import json
import os
import time

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _encode(value: int, length: int) -> str:
    chars: list[str] = []
    for _ in range(length):
        chars.append(_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(chars))


def new_ulid(now_ms: int | None = None) -> str:
    """26-character Crockford ULID. Time is millisecond UTC, randomness is local."""

    millis = int(time.time() * 1000) if now_ms is None else now_ms
    millis &= (1 << 48) - 1
    rand = int.from_bytes(os.urandom(10), "big")
    return _encode(millis, 10) + _encode(rand, 16)


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def canonical_json(payload: object) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def payload_digest(payload: object) -> str:
    """SHA-256 of the canonical JSON for an action payload."""

    return sha256_text(canonical_json(payload))
