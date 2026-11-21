from __future__ import annotations

from cs_agent_kit import AgentContext, AnalysisResult, LlmPassOptions, run_llm_pass
from cs_contracts import AgentKind, ChangedFile, Language

SYSTEM_PROMPT = """You are the Logic Agent of an automated code review.
Read each file as a whole to understand what the changed code is meant to do, then report bugs that the added
lines introduce or expose:
- null, None or undefined values used without a check the surrounding code guarantees
- off-by-one errors and wrong loop or slice bounds
- exceptions or promise rejections that are not handled, and errors that are caught and silently dropped
- conditions that are inverted, always true or always false, and branches that can never run
- a function, defined in this file or in the other changes, used against what it now returns or expects
Explain the bug and the input that triggers it in the description. Give a CWE id when one fits (for example
CWE-476 null dereference, CWE-193 off-by-one, CWE-754 unchecked condition, CWE-755 unhandled exception,
CWE-480 wrong operator). Severity is critical when the bug breaks normal use, warning on an edge case.
Do not report security vulnerabilities, style, performance or documentation: other agents do."""

LOGIC_LLM_PASS = LlmPassOptions(
    agent_kind=AgentKind.LOGIC,
    system_prompt=SYSTEM_PROMPT,
    task="Review these changes for logic bugs.",
    schema_name="logic_findings",
    rule_prefix="logic/",
    agent_name="Logic",
    allow_cwe=True,
    required=True,
)


class LogicAgent:
    kind = AgentKind.LOGIC
    version = "1.0.0"
    languages = [Language.PYTHON, Language.JAVASCRIPT, Language.TYPESCRIPT]
    uses_llm = True
    produces_deterministic_fixes = False
    max_diff_bytes = 5_000_000
    max_file_tokens = 50_000
    rules = None

    async def analyze(self, files: list[ChangedFile], context: AgentContext) -> AnalysisResult:
        res = await run_llm_pass(files, context, LOGIC_LLM_PASS)
        return AnalysisResult(findings=res.findings, llm=res.llm)


logic_agent = LogicAgent()
