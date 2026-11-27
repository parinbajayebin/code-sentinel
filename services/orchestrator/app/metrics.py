from __future__ import annotations

from cs_contracts import ALL_AGENTS, AgentHealthSnapshot, AgentRunStatus, CombinedReport
from cs_llm import QuotaBudget
from cs_service_kit import ServiceMetrics, create_metrics


class OrchestratorMetrics:
    def __init__(self, watched_budgets: list[tuple[str, str, QuotaBudget]] | None = None) -> None:
        self.base: ServiceMetrics = create_metrics("orchestrator")
        self.agent_runs = self.base.counter(
            "agent_runs_total", "Agent runs by agent and status", ("agent", "status")
        )
        for agent in ALL_AGENTS:
            for status in AgentRunStatus:
                self.agent_runs.labels(service="orchestrator", agent=agent.value, status=status.value).inc(0)
        self.vector_lookups = self.base.counter(
            "vector_lookups_total", "Similar-issue lookups by outcome", ("outcome",)
        )
        self.quota_ratio = self.base.gauge(
            "llm_quota_remaining_ratio",
            "Smallest share left in any quota window of an LLM key",
            ("provider", "account"),
        )
        self._budgets = watched_budgets or []
        self._last_health: AgentHealthSnapshot | None = None

    def record_health(self, snapshot: AgentHealthSnapshot) -> None:
        self._last_health = snapshot

    def record_report(self, report: CombinedReport) -> None:
        for run in report.agent_runs:
            agent_s = str(run.agent.value if hasattr(run.agent, "value") else run.agent)
            status_s = str(run.status.value if hasattr(run.status, "value") else run.status)
            self.agent_runs.labels(service="orchestrator", agent=agent_s, status=status_s).inc()
        for provider, account, budget in self._budgets:
            self.quota_ratio.labels(service="orchestrator", provider=provider, account=account).set(
                budget.remaining_share()
            )

    def record_lookup(self, outcome: str) -> None:
        self.vector_lookups.labels(service="orchestrator", outcome=outcome).inc()
