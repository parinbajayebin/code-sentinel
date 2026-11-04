from __future__ import annotations

import math


def estimate_tokens(text: str) -> int:
    """Pessimistic token estimate (~3 UTF-8 bytes per token)."""
    return math.ceil(len(text.encode("utf-8")) / 3)
