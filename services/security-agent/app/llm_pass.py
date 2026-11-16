from __future__ import annotations

from cs_agent_kit import AgentContext, LlmPassOptions, LlmPassResult, build_llm_prompt, run_llm_pass
from cs_contracts import AgentKind, ChangedFile

from .secrets import mask_secrets

SYSTEM_PROMPT = """You are the Security Agent of an automated code review.
Report security vulnerabilities introduced by the added lines: injection (SQL, command, code, LDAP, template),
XSS, insecure deserialization, path traversal, SSRF, broken auth/authz, weak cryptography,
insecure randomness for secrets, sensitive data exposure, and unsafe file or network handling. Use the rest of
the file to judge whether input is really untrusted and whether it is already validated or escaped.
Do not report style, performance, documentation or general bugs.
Secrets in the input are already masked as "****"; do not report masked values. For a leaked key there is no
safe local fix (it must be revoked), so its suggestedCode is "".
lineStart is the line with the vulnerable code itself (e.g. the query call, not the connection setup)."""

TASK = "Review these changes for security vulnerabilities."

OPTIONS = LlmPassOptions(
    agent_kind=AgentKind.SECURITY,
    system_prompt=SYSTEM_PROMPT,
    task=TASK,
    schema_name="security_findings",
    rule_prefix="security/",
    agent_name="Security",
    allow_cwe=True,
    mask=mask_secrets,
    required=False,
)


def build_prompt(files: list[ChangedFile]) -> str:
    return build_llm_prompt(TASK, files, [], mask_secrets)


async def run_security_llm_pass(files: list[ChangedFile], context: AgentContext) -> LlmPassResult:
    return await run_llm_pass(files, context, OPTIONS)
