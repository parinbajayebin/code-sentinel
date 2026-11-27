from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Literal, Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cs_contracts import Finding, SimilarPastIssue
from cs_db import format_vector_literal

DEFAULT_MIN_SIMILARITY = 0.8
MAX_CACHED_VECTORS = 500


class Embedder(Protocol):
    async def embed_many(self, texts: list[str]) -> list[list[float]]: ...


class VectorRepository(Protocol):
    async def query_similar(
        self, finding: Finding, *, organization_id: UUID, review_id: UUID, limit: int
    ) -> list[SimilarPastIssue]: ...

    async def index(self, finding: Finding, *, organization_id: UUID) -> None: ...


def embedding_text(finding: Finding) -> str:
    suffix = Path(finding.location.file_path).suffix
    ext_part = f" {suffix}" if suffix else ""
    cwe_part = f" {finding.cwe_id}" if finding.cwe_id else ""
    agent_str = str(finding.agent.value if hasattr(finding.agent, "value") else finding.agent)
    return f"{agent_str} {finding.rule_id}{cwe_part}{ext_part}\n{finding.title}\n{finding.description}"


def resolution_of(state: str | None, commit_sha: str | None, rejection_reason: str | None) -> str | None:
    if state == "accepted":
        return f"Fixed in {commit_sha[:7]}" if commit_sha else "Fixed"
    if state == "rejected":
        return f"Dismissed ({rejection_reason.replace('_', ' ')})" if rejection_reason else "Dismissed"
    if state == "proposed":
        return "Open"
    return None


class PgVectorRepository:
    """Exact cosine similarity lookup over an organization's pgvector rows."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        embedder: Embedder,
        embedding_model: str,
        min_similarity: float = DEFAULT_MIN_SIMILARITY,
    ) -> None:
        self._sessions = session_factory
        self._embedder = embedder
        self._embedding_model = embedding_model
        self._min_similarity = min_similarity
        self._vectors: dict[UUID, list[float]] = {}

    async def _vector_of(self, finding: Finding) -> list[float]:
        assert finding.id is not None
        cached = self._vectors.get(finding.id)
        if cached is not None:
            return cached
        vectors = await self._embedder.embed_many([embedding_text(finding)])
        if not vectors:
            raise RuntimeError(f"No embedding returned for finding {finding.id}")
        if len(self._vectors) >= MAX_CACHED_VECTORS:
            oldest = next(iter(self._vectors))
            del self._vectors[oldest]
        self._vectors[finding.id] = vectors[0]
        return vectors[0]

    async def query_similar(
        self, finding: Finding, *, organization_id: UUID, review_id: UUID, limit: int
    ) -> list[SimilarPastIssue]:
        vec_lit = format_vector_literal(await self._vector_of(finding))
        sql = text(
            """
            WITH current_review AS (
              SELECT repository_id, pr_number FROM reviews WHERE id = :review_id
            ), nearest AS (
              SELECT DISTINCT ON (r.repository_id, r.pr_number)
                     f.id AS finding_id, f.title,
                     1 - (e.embedding <=> CAST(:vec AS vector)) AS score,
                     r.id AS review_id, r.pr_number, repo.full_name, r.created_at,
                     s.state::text AS state, s.resolution_commit_sha,
                     s.rejection_reason::text AS rejection_reason
                FROM finding_embeddings e
                JOIN findings f ON f.id = e.finding_id
                JOIN reviews r ON r.id = f.review_id
                JOIN repositories repo ON repo.id = r.repository_id
                LEFT JOIN current_review cur ON TRUE
                LEFT JOIN LATERAL (
                  SELECT state, resolution_commit_sha, rejection_reason
                    FROM suggestions
                   WHERE finding_id = f.id
                   ORDER BY created_at DESC LIMIT 1
                ) s ON TRUE
               WHERE e.organization_id = :org_id
                 AND f.review_id <> :review_id
                 AND (cur.pr_number IS NULL OR r.repository_id <> cur.repository_id
                      OR r.pr_number IS DISTINCT FROM cur.pr_number)
                 AND 1 - (e.embedding <=> CAST(:vec AS vector)) >= :min_sim
               ORDER BY r.repository_id, r.pr_number, e.embedding <=> CAST(:vec AS vector), r.created_at DESC
            )
            SELECT * FROM nearest ORDER BY score DESC, created_at DESC LIMIT :limit
            """
        )
        async with self._sessions() as session:
            rows = (
                (
                    await session.execute(
                        sql,
                        {
                            "review_id": review_id,
                            "org_id": organization_id,
                            "vec": vec_lit,
                            "min_sim": self._min_similarity,
                            "limit": limit,
                        },
                    )
                )
                .mappings()
                .all()
            )

        return [
            SimilarPastIssue(
                finding_id=row["finding_id"],
                similarity_score=min(1.0, max(0.0, float(row["score"]))),
                title=row["title"],
                repository_full_name=row["full_name"],
                review_id=row["review_id"],
                pull_request_number=row["pr_number"],
                resolution=resolution_of(row["state"], row["resolution_commit_sha"], row["rejection_reason"]),
                occurred_at=row["created_at"],
            )
            for row in rows
        ]

    async def index(self, finding: Finding, *, organization_id: UUID) -> None:
        assert finding.id is not None
        vec_lit = format_vector_literal(await self._vector_of(finding))
        async with self._sessions() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO finding_embeddings (finding_id, organization_id, embedding, embedding_model)
                    VALUES (:fid, :oid, CAST(:vec AS vector), :model)
                    ON CONFLICT (finding_id) DO NOTHING
                    """
                ),
                {
                    "fid": finding.id,
                    "oid": organization_id,
                    "vec": vec_lit,
                    "model": self._embedding_model,
                },
            )
            self._vectors.pop(finding.id, None)
            for issue in finding.similar_past_issues or []:
                if issue.finding_id == finding.id:
                    continue
                await session.execute(
                    text(
                        """
                        INSERT INTO finding_similarities (finding_id, similar_finding_id, similarity_score)
                        SELECT :fid, f.id, :score
                          FROM findings f
                         WHERE f.id = :sid
                        ON CONFLICT DO NOTHING
                        """
                    ),
                    {
                        "fid": finding.id,
                        "sid": issue.finding_id,
                        "score": round(issue.similarity_score, 4),
                    },
                )
            await session.commit()


class SimilarIssueLookup:
    def __init__(
        self,
        vectors: VectorRepository,
        *,
        limit: int = 3,
        max_findings: int = 20,
        timeout_ms: int = 5000,
        on_lookup: Callable[[Literal["found", "none", "failed"]], None] | None = None,
    ) -> None:
        self._vectors = vectors
        self._limit = limit
        self._max_findings = max_findings
        self._timeout_ms = timeout_ms
        self._on_lookup = on_lookup

    def candidates(self, findings: list[Finding], confidence_threshold: float) -> list[Finding]:
        return [f for f in findings if f.id is not None and f.confidence >= confidence_threshold][
            : self._max_findings
        ]

    async def attach(
        self,
        findings: list[Finding],
        *,
        organization_id: UUID,
        review_id: UUID,
        confidence_threshold: float,
    ) -> list[Finding]:
        wanted_ids = {f.id for f in self.candidates(findings, confidence_threshold)}

        async def _enrich(f: Finding) -> Finding:
            if f.id not in wanted_ids:
                return f
            try:
                similar = await asyncio.wait_for(
                    self._vectors.query_similar(
                        f, organization_id=organization_id, review_id=review_id, limit=self._limit
                    ),
                    timeout=self._timeout_ms / 1000.0,
                )
                if self._on_lookup:
                    self._on_lookup("found" if similar else "none")
                return f.model_copy(update={"similar_past_issues": similar}) if similar else f
            except Exception:
                if self._on_lookup:
                    self._on_lookup("failed")
                return f

        return list(await asyncio.gather(*(_enrich(f) for f in findings)))

    async def index(
        self,
        findings: list[Finding],
        *,
        organization_id: UUID,
        confidence_threshold: float,
    ) -> int:
        failed = 0
        for f in self.candidates(findings, confidence_threshold):
            try:
                await self._vectors.index(f, organization_id=organization_id)
            except Exception:
                failed += 1
        return failed
