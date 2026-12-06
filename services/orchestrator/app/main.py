from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import uvicorn

ROOT_DIR = Path(__file__).resolve().parents[3]
PACKAGES_DIR = ROOT_DIR / "python" / "packages"
if str(PACKAGES_DIR) not in sys.path:
    sys.path.insert(0, str(PACKAGES_DIR))

from cs_contracts import AgentKind, ReviewJob, ReviewJobRequest  # noqa: E402
from cs_db import create_db_engine, create_session_factory, ping_database  # noqa: E402
from cs_llm import GeminiEmbedder, QuotaBudget, load_llm_limits  # noqa: E402
from cs_service_kit import Logger, load_env_file  # noqa: E402

from .agents import AgentClient, AgentClientLike  # noqa: E402
from .app import create_orchestrator_app  # noqa: E402
from .budget import create_llm_routing  # noqa: E402
from .config import load_orchestrator_config  # noqa: E402
from .context import PgVectorRepository, SimilarIssueLookup  # noqa: E402
from .graph import build_review_graph  # noqa: E402
from .jobs import InMemoryJobStore, JobStore, ReviewJobController, SqlJobStore  # noqa: E402
from .metrics import OrchestratorMetrics  # noqa: E402


def build_app():
    service_dir = Path(__file__).resolve().parents[1]
    env = load_env_file(service_dir)
    cfg = load_orchestrator_config(env)
    llm_limits = load_llm_limits(env)
    routing = create_llm_routing(llm_limits, cfg.llm_agent_timeout_ms, cfg.groq_accounts)
    logger = Logger()

    watched: list[tuple[str, str, QuotaBudget]] = []
    if routing is not None:
        if "groq" in routing.budgets:
            watched.append(("groq", "default", routing.budgets["groq"]))
        if "gemini" in routing.budgets:
            watched.append(("gemini", "default", routing.budgets["gemini"]))
        for agent, budget in routing.groq_by_agent.items():
            watched.append(("groq", cfg.groq_accounts.get(agent, agent.value), budget))

    metrics = OrchestratorMetrics(watched)
    clients: dict[AgentKind, AgentClientLike] = {
        agent: AgentClient(
            agent=agent,
            base_url=url,
            timeout_ms=cfg.agent_timeout_ms,
            service_token=cfg.service_token,
        )
        for agent, url in cfg.agent_urls.items()
    }

    store: JobStore
    db_probe = None
    similar_lookup: SimilarIssueLookup | None = None
    vectors: PgVectorRepository | None = None

    if cfg.database_url:
        engine = create_db_engine(cfg.database_url)
        sessions = create_session_factory(engine)
        store = SqlJobStore(sessions, llm_agent_timeout_ms=cfg.llm_agent_timeout_ms if routing else None)

        async def _probe() -> None:
            await ping_database(engine)

        db_probe = _probe

        if llm_limits.embedding is not None:
            embed_budget = QuotaBudget(llm_limits.embedding.limits, headroom=llm_limits.headroom)
            embedder = GeminiEmbedder(
                api_key=llm_limits.embedding.api_key,
                model=llm_limits.embedding.model,
                budget=embed_budget,
            )
            vectors = PgVectorRepository(
                sessions,
                embedder=embedder,
                embedding_model=llm_limits.embedding.model,
                min_similarity=cfg.context.min_similarity,
            )
            similar_lookup = SimilarIssueLookup(
                vectors,
                max_findings=cfg.context.max_findings,
                timeout_ms=cfg.context.timeout_ms,
                on_lookup=metrics.record_lookup,
            )
    else:
        store = InMemoryJobStore()

    run_graph = build_review_graph(
        clients=clients,
        routing=routing,
        similar_lookup=similar_lookup,
        agent_wake_ms=cfg.agent_wake_ms,
    )

    async def after_complete(job: ReviewJob, _req: ReviewJobRequest) -> None:
        if job.report is not None:
            metrics.record_report(job.report)
            if similar_lookup is not None:
                await similar_lookup.index(
                    job.report.findings,
                    organization_id=_req.organization_id,
                    confidence_threshold=job.report.confidence_threshold or 0.8,
                )

    controller = ReviewJobController(run=run_graph, store=store, logger=logger, after_complete=after_complete)
    app = create_orchestrator_app(
        service_token=cfg.service_token,
        logger=logger,
        controller=controller,
        clients=clients,
        database_probe=db_probe,
        metrics=metrics,
        metrics_token=cfg.metrics_token,
        wake_ms=cfg.agent_wake_ms,
    )

    if isinstance(store, SqlJobStore):

        @app.on_event("startup")
        async def _cleanup_orphans() -> None:
            try:
                await store.fail_orphaned(datetime.now(UTC))
            except Exception as exc:
                logger.warn("orphaned job cleanup skipped on startup", {"error": str(exc)})

    return app, cfg.port


if __name__ == "__main__":
    app, port = build_app()
    uvicorn.run(app, host="0.0.0.0", port=port)
else:
    if os.environ.get("SERVICE_TOKEN"):
        app, _ = build_app()
