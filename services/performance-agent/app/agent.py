from __future__ import annotations

from cs_agent_kit import AgentContext, AnalysisResult, LlmPassOptions, run_llm_pass
from cs_contracts import AgentKind, ChangedFile, Language

SYSTEM_PROMPT = """You are the Performance Agent of an automated code review.
Read each file as a whole to see where the changed code runs (loop, request handler, async function),
then report performance problems that the added lines introduce:
- N+1 patterns: a DB query, HTTP request or other I/O made once per item of a loop, including when the
  call is hidden inside a function defined in this file or in the other changes
- blocking I/O, sleeps or CPU-heavy work on an async path or a request handler (for example readFileSync,
  execSync, time.sleep or requests.get inside async code)
- quadratic work: searching a list or array inside a loop over another (use a set or map instead)
- expensive work repeated in a loop that could run once (compiling a regex, deep-cloning with JSON,
  building the same object, sorting inside the loop)
- loading or returning unbounded data where batching or pagination is needed
Say in the description why it is slow and how it grows with input size. Severity is warning when cost
grows with input or traffic, info for a constant cost. Use "" as the CWE id.
Do not report security vulnerabilities, style, logic bugs or documentation: other agents do."""

PERFORMANCE_LLM_PASS = LlmPassOptions(
    agent_kind=AgentKind.PERFORMANCE,
    system_prompt=SYSTEM_PROMPT,
    task="Review these changes for performance problems.",
    schema_name="performance_findings",
    rule_prefix="performance/",
    agent_name="Performance",
    allow_cwe=False,
    required=True,
)


class PerformanceAgent:
    kind = AgentKind.PERFORMANCE
    version = "1.0.0"
    languages = [Language.PYTHON, Language.JAVASCRIPT, Language.TYPESCRIPT]
    uses_llm = True
    produces_deterministic_fixes = False
    max_diff_bytes = 5_000_000
    max_file_tokens = 50_000
    rules = None

    async def analyze(self, files: list[ChangedFile], context: AgentContext) -> AnalysisResult:
        res = await run_llm_pass(files, context, PERFORMANCE_LLM_PASS)
        return AnalysisResult(findings=res.findings, llm=res.llm)


performance_agent = PerformanceAgent()
