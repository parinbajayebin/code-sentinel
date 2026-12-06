"""Initial Code-Sentinel PostgreSQL + pgvector schema.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-10-28 00:00:00.000000
"""

from __future__ import annotations

from pathlib import Path

from alembic import op

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def _load_schema_statements() -> list[str]:
    bundled = Path(__file__).resolve().parents[2] / "schema.sql"
    repo_doc = Path(__file__).resolve().parents[5] / "docs" / "design" / "schema" / "schema.sql"
    schema_path = bundled if bundled.is_file() else repo_doc
    lines = [
        line
        for line in schema_path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("--")
        and "_prisma_migrations" not in line
        and 'CREATE SCHEMA IF NOT EXISTS "public"' not in line
        and 'CREATE EXTENSION IF NOT EXISTS "vector"' not in line
    ]
    return [stmt.strip() for stmt in "\n".join(lines).split(";") if stmt.strip()]


def upgrade() -> None:
    op.execute(
        "DO $$ BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN "
        'CREATE EXTENSION "vector"; '
        "END IF; "
        "END $$;"
    )
    for stmt in _load_schema_statements():
        op.execute(stmt)


def downgrade() -> None:
    for table in (
        "finding_similarities",
        "finding_embeddings",
        "suggestions",
        "findings",
        "agent_runs",
        "reviews",
        "organization_agent_defaults",
        "repository_agent_config",
        "repository_settings",
        "repository_members",
        "repositories",
        "audit_events",
        "github_user_tokens",
        "github_installations",
        "organization_members",
        "session_activity",
        "users",
        "organizations",
    ):
        op.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE;')
