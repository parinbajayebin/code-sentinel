from __future__ import annotations

import math

import pytest
from cryptography.exceptions import InvalidTag

from cs_db import (
    DEFAULT_DEV_ENCRYPTION_KEY,
    EMBEDDING_DIMENSIONS,
    SEED_IDS,
    SecretBox,
    build_deterministic_embedding,
    format_vector_literal,
    parse_repository_override,
    to_asyncpg_url,
)


def test_secret_box_roundtrip_and_tamper() -> None:
    box = SecretBox(DEFAULT_DEV_ENCRYPTION_KEY)
    sealed = box.seal("gho_super_secret_token")
    assert sealed.startswith("v1.")
    assert len(sealed.split(".")) == 4
    assert box.open(sealed) == "gho_super_secret_token"

    parts = sealed.split(".")
    tampered = ".".join([parts[0], parts[1], parts[2], ("A" if parts[3][0] != "A" else "B") + parts[3][1:]])
    with pytest.raises(InvalidTag):
        box.open(tampered)

    with pytest.raises(ValueError, match="32 bytes"):
        SecretBox("c2hvcnQ=")


def test_seed_data_helpers() -> None:
    assert SEED_IDS["organizations"]["code_sentinel"] == "7d9e1f2a-3b4c-4d5e-8f60-718293a4b5c6"
    assert parse_repository_override().full_name == "code-sentinel/consumer-api"
    override = parse_repository_override("  parinbajayebin/code-sentinel-playground:1390792507  ")
    assert override.full_name == "parinbajayebin/code-sentinel-playground"
    assert override.github_repo_id == 1390792507

    with pytest.raises(ValueError, match="SEED_GITHUB_REPOSITORY"):
        parse_repository_override("invalid-repo")

    v1 = build_deterministic_embedding(1, 0)
    v2 = build_deterministic_embedding(1, 1)
    v3 = build_deterministic_embedding(2, 0)
    assert len(v1) == EMBEDDING_DIMENSIONS
    assert math.isclose(sum(x * x for x in v1), 1.0, rel_tol=1e-6)
    sim_same = sum(a * b for a, b in zip(v1, v2, strict=True))
    sim_diff = sum(a * b for a, b in zip(v1, v3, strict=True))
    assert sim_same > 0.9 > sim_diff
    assert format_vector_literal(v1).startswith("[")


def test_asyncpg_url_conversion() -> None:
    assert to_asyncpg_url("postgres://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"
    assert to_asyncpg_url("postgresql://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"


def test_initial_alembic_migration_parses_schema_statements() -> None:
    import importlib.util
    from pathlib import Path

    mig_path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0001_initial_schema.py"
    spec = importlib.util.spec_from_file_location("cs_db_init_mig", mig_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    stmts = mod._load_schema_statements()
    assert len(stmts) > 50
    assert any('CREATE TABLE "organizations"' in s for s in stmts)
    assert any('ALTER TABLE "organizations" ENABLE ROW LEVEL SECURITY' in s for s in stmts)
    assert all("_prisma_migrations" not in s for s in stmts)
    assert all('CREATE SCHEMA IF NOT EXISTS "public"' not in s for s in stmts)
