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


def upgrade() -> None:
    schema_path = Path(__file__).resolve().parents[4] / "docs" / "design" / "schema" / "schema.sql"
    sql = schema_path.read_text(encoding="utf-8")
    # Skip Prisma's internal _prisma_migrations ALTER statement if the table doesn't exist
    filtered = "\n".join(line for line in sql.splitlines() if "_prisma_migrations" not in line)
    op.execute(filtered)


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
