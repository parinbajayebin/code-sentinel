from __future__ import annotations

import base64
import math
from dataclasses import dataclass

EMBEDDING_DIMENSIONS = 768
DEFAULT_DEV_ENCRYPTION_KEY = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")

SEED_IDS = {
    "organizations": {
        "code_sentinel": "7d9e1f2a-3b4c-4d5e-8f60-718293a4b5c6",
        "acme_payments": "8e0f2a3b-4c5d-4e6f-9a70-8293a4b5c6d7",
    },
    "installations": {
        "code_sentinel": "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d",
        "acme_payments": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
    },
    "repositories": {
        "consumer_api": "2b0c6b0e-0b1a-4f6e-9c3d-1a2b3c4d5e6f",
        "checkout_service": "3c1d7c1f-1c2b-4a7f-8d4e-2b3c4d5e6f70",
        "settlement_engine": "4d2e8d20-2d3c-4b80-9e5f-3c4d5e6f7081",
    },
    "users": {
        "octo_dev": "3c4d5e6f-7a8b-4c9d-8e0f-1a2b3c4d5e6f",
        "priya_sec": "4d5e6f7a-8b9c-4d0e-9f1a-2b3c4d5e6f70",
        "arjun_dev": "5e6f7a8b-9c0d-4e1f-8a2b-3c4d5e6f7081",
        "riley_acme": "6f7a8b9c-0d1e-4f2a-9b3c-4d5e6f708192",
    },
}


@dataclass(frozen=True)
class RepositoryOverride:
    full_name: str
    github_repo_id: int


def parse_repository_override(raw: str | None = None) -> RepositoryOverride:
    if not raw or not raw.strip():
        return RepositoryOverride(full_name="code-sentinel/consumer-api", github_repo_id=123456789)
    trimmed = raw.strip()
    parts = trimmed.split(":")
    if len(parts) != 2 or "/" not in parts[0] or not parts[1].isdigit():
        raise ValueError("SEED_GITHUB_REPOSITORY must look like owner/name:githubRepoId")
    return RepositoryOverride(full_name=parts[0], github_repo_id=int(parts[1]))


def build_deterministic_embedding(cluster: int, offset: int = 0) -> list[float]:
    vec = [0.0] * EMBEDDING_DIMENSIONS
    base = (cluster * 37) % EMBEDDING_DIMENSIONS
    for idx in range(16):
        pos = (base + idx) % EMBEDDING_DIMENSIONS
        vec[pos] = 1.0 - (idx * 0.02) + (offset * 0.01)
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def format_vector_literal(values: list[float]) -> str:
    return "[" + ",".join(f"{v:.8f}" for v in values) + "]"
