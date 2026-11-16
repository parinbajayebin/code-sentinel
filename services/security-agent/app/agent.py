from __future__ import annotations

from cs_agent_kit import AgentContext, AnalysisResult, analyze_per_file, merge_rule_and_llm_findings
from cs_contracts import AgentKind, ChangedFile, Language, issue_key

from .llm_pass import run_security_llm_pass
from .rules import capability_rules
from .scan import scan_file
from .secrets import SECRET_RULES


class SecurityAgent:
    kind = AgentKind.SECURITY
    version = "1.0.0"
    languages = [Language.PYTHON, Language.JAVASCRIPT, Language.TYPESCRIPT, Language.UNKNOWN]
    uses_llm = True
    produces_deterministic_fixes = False
    max_diff_bytes = 5_000_000
    max_file_tokens = 50_000
    rules = capability_rules(SECRET_RULES)

    async def analyze(self, files: list[ChangedFile], context: AgentContext) -> AnalysisResult:
        rule_findings, skipped = await analyze_per_file(files, context, scan_file)
        skipped_paths = {s.path for s in skipped}
        reached = [f for f in files if f.path not in skipped_paths]
        if reached:
            llm_res = await run_security_llm_pass(reached, context)
        else:
            llm_res = None
        llm_findings = llm_res.findings if llm_res else []
        merged = merge_rule_and_llm_findings(rule_findings, llm_findings, issue_key)
        return AnalysisResult(
            findings=merged,
            skipped=skipped,
            llm=llm_res.llm if llm_res else None,
        )


security_agent = SecurityAgent()
