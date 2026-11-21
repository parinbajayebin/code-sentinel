from __future__ import annotations

from cs_agent_kit import AgentContext, AnalysisResult, LlmPassOptions, run_llm_pass
from cs_contracts import AgentKind, ChangedFile, Language, Severity

SYSTEM_PROMPT = """You are the Documentation Agent of an automated code review.
Read each file as a whole. Look only at PUBLIC functions, methods and classes whose signature or body has
added lines: exported ones in JS/TS, and in Python those whose name does not start with "_".
Report one finding for each such symbol that has no docstring or JSDoc ("documentation/missing-docstring"),
or whose docstring does not describe every parameter and the return value
("documentation/incomplete-docstring"). Point lineStart and lineEnd at the symbol's signature line(s).
Write the documentation from what the code actually does, in the style the file already uses (Google or reST
docstrings in Python, JSDoc with @param and @returns in JavaScript and TypeScript).
suggestedCode replaces the signature line(s) with the documented version: for JS/TS the JSDoc block
followed by the unchanged signature; for Python the unchanged signature followed by the docstring, indented
one level deeper. If the signature lines were not added by this PR, use "" and put the suggested text in
the description instead.
Use severity "info" and "" as the CWE id. Do not report anything else: other agents review bugs, security,
performance and style."""

ALLOWED_RULES = frozenset({"documentation/missing-docstring", "documentation/incomplete-docstring"})

DOCUMENTATION_LLM_PASS = LlmPassOptions(
    agent_kind=AgentKind.DOCUMENTATION,
    system_prompt=SYSTEM_PROMPT,
    task="Review these changes for missing or incomplete documentation of public code.",
    schema_name="documentation_findings",
    rule_prefix="documentation/",
    agent_name="Documentation",
    allow_cwe=False,
    required=True,
)


class DocumentationAgent:
    kind = AgentKind.DOCUMENTATION
    version = "1.0.0"
    languages = [Language.PYTHON, Language.JAVASCRIPT, Language.TYPESCRIPT]
    uses_llm = True
    produces_deterministic_fixes = False
    max_diff_bytes = 5_000_000
    max_file_tokens = 50_000
    rules = None

    async def analyze(self, files: list[ChangedFile], context: AgentContext) -> AnalysisResult:
        res = await run_llm_pass(files, context, DOCUMENTATION_LLM_PASS)
        kept = [
            f.model_copy(update={"severity": Severity.INFO})
            for f in res.findings
            if f.rule_id in ALLOWED_RULES
        ]
        if len(kept) < len(res.findings):
            context.logger.info(
                "off-topic documentation findings dropped",
                {"dropped": len(res.findings) - len(kept)},
            )
        return AnalysisResult(findings=kept, llm=res.llm)


documentation_agent = DocumentationAgent()
