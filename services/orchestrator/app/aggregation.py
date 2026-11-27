from __future__ import annotations

import hashlib
from dataclasses import dataclass

from cs_contracts import (
    AgentKind,
    AgentRunStatus,
    AgentRunSummary,
    AlsoReported,
    ChangedFile,
    CombinedReport,
    Finding,
    ReportSkippedFile,
    ReviewCoverage,
    ReviewStatus,
    ReviewSummary,
    Severity,
    SkippedFile,
    SuggestionKind,
    issue_key,
)

SEVERITY_WEIGHT: dict[Severity, int] = {
    Severity.CRITICAL: 3,
    Severity.WARNING: 2,
    Severity.INFO: 1,
}


def severity_rank(severity: Severity | str) -> int:
    sev = severity if isinstance(severity, Severity) else Severity(severity)
    return 4 - SEVERITY_WEIGHT[sev]


def dedupe_key(finding: Finding) -> str:
    loc = finding.location
    raw = f"{loc.file_path}:{loc.line_start}:{loc.line_end}:{finding.rule_id}".encode()
    return hashlib.sha1(raw).hexdigest()


def _overlaps(a: Finding, b: Finding) -> bool:
    return (
        a.location.file_path == b.location.file_path
        and a.location.line_start <= b.location.line_end
        and b.location.line_start <= a.location.line_end
    )


def _merge_group(members: list[Finding]) -> Finding:
    ordered = sorted(
        members,
        key=lambda f: (1 if f.suggestion is not None else 0, f.confidence),
        reverse=True,
    )
    primary, others = ordered[0], ordered[1:]
    worst_sev = min((m.severity for m in members), key=severity_rank)
    also = [
        AlsoReported(
            agent=m.agent,
            rule_id=m.rule_id,
            title=m.title,
            description=m.description,
            severity=m.severity,
            confidence=m.confidence,
        )
        for m in others
    ]
    total_dups = sum(m.duplicate_count or 1 for m in members)
    return primary.model_copy(
        update={
            "severity": worst_sev,
            "duplicate_count": total_dups,
            "also_reported_by": also,
        }
    )


class FindingAggregator:
    def dedupe(self, findings: list[Finding]) -> list[Finding]:
        by_key: dict[str, Finding] = {}
        for f in findings:
            key = dedupe_key(f)
            existing = by_key.get(key)
            if existing is None:
                by_key[key] = f.model_copy(update={"duplicate_count": f.duplicate_count or 1})
                continue
            merged = existing if existing.confidence >= f.confidence else f
            by_key[key] = merged.model_copy(
                update={"duplicate_count": (existing.duplicate_count or 1) + (f.duplicate_count or 1)}
            )
        return list(by_key.values())

    def club(self, findings: list[Finding]) -> list[Finding]:
        groups: list[list[Finding]] = []
        for f in findings:
            key = issue_key(f)
            target = next(
                (
                    g
                    for g in groups
                    if issue_key(g[0]) == key
                    and all(m.agent != f.agent for m in g)
                    and any(_overlaps(m, f) for m in g)
                ),
                None,
            )
            if target is not None:
                target.append(f)
            else:
                groups.append([f])
        return [g[0] if len(g) == 1 else _merge_group(g) for g in groups]


class SeverityRanker:
    def rank(self, findings: list[Finding]) -> list[Finding]:
        return sorted(
            findings,
            key=lambda f: (-SEVERITY_WEIGHT[Severity(f.severity)], -f.confidence),
        )


def build_review_summary(findings: list[Finding]) -> ReviewSummary:
    crit = warn = info = auto_fixed = suggested = 0
    for f in findings:
        sev = Severity(f.severity)
        if sev == Severity.CRITICAL:
            crit += 1
        elif sev == Severity.WARNING:
            warn += 1
        else:
            info += 1
        if f.suggestion is not None:
            if SuggestionKind(f.suggestion.kind) == SuggestionKind.DETERMINISTIC:
                auto_fixed += 1
            else:
                suggested += 1
    return ReviewSummary(
        critical_count=crit,
        warning_count=warn,
        info_count=info,
        auto_fixed_count=auto_fixed,
        suggested_fix_count=suggested,
    )


@dataclass(frozen=True)
class AgentSkippedFiles:
    agent: AgentKind
    files: list[SkippedFile]


def merge_skipped_files(
    gateway_skipped: list[SkippedFile],
    agent_skipped: list[AgentSkippedFiles],
) -> list[ReportSkippedFile]:
    by_key: dict[tuple[str, str], ReportSkippedFile] = {}
    for f in gateway_skipped:
        by_key[(f.path, str(f.reason))] = ReportSkippedFile(path=f.path, reason=f.reason)
    for entry in agent_skipped:
        for f in entry.files:
            key = (f.path, str(f.reason))
            existing = by_key.get(key)
            if existing is None:
                by_key[key] = ReportSkippedFile(path=f.path, reason=f.reason, agents=[entry.agent])
            else:
                agents = list(existing.agents or [])
                if entry.agent not in agents:
                    agents.append(entry.agent)
                existing.agents = agents
    return list(by_key.values())


def count_changed_lines(patch: str) -> int:
    return sum(
        1
        for line in patch.split("\n")
        if (line.startswith("+") and not line.startswith("+++"))
        or (line.startswith("-") and not line.startswith("---"))
    )


def build_coverage(
    files: list[ChangedFile],
    gateway_skipped: list[SkippedFile],
    agent_runs: list[AgentRunSummary],
    agent_skipped: list[AgentSkippedFiles],
) -> ReviewCoverage:
    succeeded = [r.agent for r in agent_runs if AgentRunStatus(r.status) == AgentRunStatus.SUCCEEDED]
    skipped_by = {entry.agent: {f.path for f in entry.files} for entry in agent_skipped}
    reviewed = [f for f in files if any(f.path not in skipped_by.get(a, set()) for a in succeeded)]
    return ReviewCoverage(
        files_total=len(files) + len(gateway_skipped),
        files_reviewed=len(reviewed),
        changed_lines_total=sum(count_changed_lines(f.patch) for f in files),
        changed_lines_reviewed=sum(count_changed_lines(f.patch) for f in reviewed),
    )


def derive_status(agent_runs: list[AgentRunSummary]) -> ReviewStatus:
    if not any(AgentRunStatus(r.status) == AgentRunStatus.SUCCEEDED for r in agent_runs):
        return ReviewStatus.FAILED
    missing = any(
        AgentRunStatus(r.status) in (AgentRunStatus.TIMED_OUT, AgentRunStatus.FAILED)
        or r.error_code == "llm_quota_exhausted"
        for r in agent_runs
    )
    return ReviewStatus.PARTIAL if missing else ReviewStatus.COMPLETED


def aggregate(
    *,
    review_id,
    raw_findings: list[Finding],
    agent_runs: list[AgentRunSummary],
    skipped_files: list[ReportSkippedFile] | None = None,
    coverage: ReviewCoverage | None = None,
) -> CombinedReport:
    aggregator = FindingAggregator()
    clubbed = aggregator.club(aggregator.dedupe(raw_findings))
    findings = SeverityRanker().rank(clubbed)
    return CombinedReport(
        review_id=review_id,
        status=derive_status(agent_runs),
        summary=build_review_summary(findings),
        findings=findings,
        agent_runs=agent_runs,
        skipped_files=skipped_files or None,
        coverage=coverage,
    )
