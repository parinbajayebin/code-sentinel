from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from cs_contracts import (
    AgentKind,
    AgentLlmUsage,
    ChangedFile,
    CodeLocation,
    Finding,
    OtherChange,
    Severity,
    Suggestion,
    SuggestionKind,
)
from cs_llm import LlmProviderError, LlmRequest

from .agent import AgentContext
from .patch import parse_patch

FORMAT_RULES = """Input format:
Each file starts with "### File: <path> (<language>)". When the whole file is given, every line is printed as
"<line number> <mark> <code>", where the mark is "+" for an added line and " " for an unchanged line.
When only hunks are given, they are separated by "...". Read the whole file to understand the change, but
report only problems on ADDED lines ("+"): never on unchanged code.
A section "Other changes in this pull request" may follow: diffs of files reviewed in a separate call.
Use them to understand linked changes (a changed return value, a renamed field), but never report on them.
Output:
lineStart must be the number printed on the line that contains the problem itself. For each issue give the
file path, lineStart and lineEnd, a severity (critical, warning or info), a confidence between 0 and 1, and a
CWE id such as "CWE-476" (empty string if none). Use a ruleId of the form "<prefix><kebab-case-name>".
suggestedCode is the complete replacement for lines lineStart..lineEnd with the problem fixed, keeping the
original indentation and nothing else changed; use "" when no safe local fix exists.
Do not report issues you are unsure about. Return {"findings": []} when there is nothing to report."""

RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ruleId": {"type": "string"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "filePath": {"type": "string"},
                    "lineStart": {"type": "integer"},
                    "lineEnd": {"type": "integer"},
                    "severity": {"type": "string", "enum": ["critical", "warning", "info"]},
                    "confidence": {"type": "number"},
                    "cweId": {"type": "string"},
                    "suggestedCode": {"type": "string"},
                },
                "required": [
                    "ruleId",
                    "title",
                    "description",
                    "filePath",
                    "lineStart",
                    "lineEnd",
                    "severity",
                    "confidence",
                    "cweId",
                    "suggestedCode",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["findings"],
    "additionalProperties": False,
}

CWE_RE = re.compile(r"^CWE-\d{1,5}$")
MAX_SPAN = 20
DUPLICATE_LINES = 3


class _LlmFindingItem(BaseModel):
    ruleId: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=2000)
    filePath: str
    lineStart: int
    lineEnd: int
    severity: Severity
    confidence: float
    cweId: str
    suggestedCode: str = Field(default="", max_length=4000)


class _LlmAnswer(BaseModel):
    findings: list[_LlmFindingItem]


@dataclass(frozen=True)
class LlmPassOptions:
    agent_kind: AgentKind
    system_prompt: str
    task: str
    schema_name: str
    rule_prefix: str
    agent_name: str
    allow_cwe: bool
    mask: Callable[[str], str] | None = None
    required: bool = False


@dataclass
class LlmPassResult:
    findings: list[Finding]
    llm: AgentLlmUsage | None = None


class LlmPassError(Exception):
    def __init__(self, message: str, cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.__cause__ = cause


def build_llm_prompt(
    task: str,
    files: list[ChangedFile],
    other_changes: list[OtherChange] | None = None,
    mask: Callable[[str], str] | None = None,
) -> str:
    mask_fn = mask or (lambda s: s)
    sections: list[str] = []
    for f in files:
        header = f"### File: {f.path} ({f.language})"
        parsed = parse_patch(f.patch)
        if f.content is not None:
            added_nums = {line.line for line in parsed.added_lines}
            content = f.content.replace("\r\n", "\n")
            if content.endswith("\n"):
                content = content[:-1]
            rows = [
                f"{idx + 1:>5} {'+' if (idx + 1) in added_nums else ' '} {mask_fn(text)}"
                for idx, text in enumerate(content.split("\n"))
            ]
            sections.append(f"{header}\n" + "\n".join(rows))
        else:
            hunk_blocks = [
                "\n".join(
                    f"{line.line:>5} {'+' if line.added else ' '} {mask_fn(line.text)}" for line in hunk.lines
                )
                for hunk in parsed.hunks
            ]
            sections.append(f"{header}\n" + "\n   ...\n".join(hunk_blocks))

    prompt = f"{task}\n\n" + "\n\n".join(sections)
    if not other_changes:
        return prompt
    others = [
        (
            f"### {ch.path} ({ch.change_type}; diff not shown)"
            if ch.patch is None
            else f"### {ch.path} ({ch.change_type})\n{mask_fn(ch.patch).rstrip(chr(10))}"
        )
        for ch in other_changes
    ]
    return (
        f"{prompt}\n\n## Other changes in this pull request (context only; do not report on them)\n\n"
        + "\n\n".join(others)
    )


def _ai_suggestion(
    added_lines: dict[int, str],
    line_start: int,
    line_end: int,
    code: str,
    agent_name: str,
) -> Suggestion | None:
    replacement = code.replace("\r\n", "\n").rstrip("\n")
    if not replacement.strip() or "****" in replacement:
        return None
    original: list[str] = []
    for line_no in range(line_start, line_end + 1):
        text = added_lines.get(line_no)
        if text is None:
            return None
        original.append(text)
    original_snippet = "\n".join(original)
    if replacement == original_snippet:
        return None
    return Suggestion(
        kind=SuggestionKind.AI_SUGGESTED,
        original_snippet=original_snippet,
        suggested_snippet=replacement,
        explanation=f"Suggested by the {agent_name} Agent's LLM pass; review before committing.",
    )


async def run_llm_pass(
    files: list[ChangedFile],
    context: AgentContext,
    options: LlmPassOptions,
) -> LlmPassResult:
    mask_fn = options.mask or (lambda s: s)

    def _fail(message: str, fields: dict[str, Any], err: BaseException | None = None) -> LlmPassResult:
        if options.required:
            raise LlmPassError(message, cause=err)
        log_fields = dict(fields)
        if err is not None:
            log_fields["error"] = err
        context.logger.warn(f"{message}; returning rule findings only", log_fields)
        return LlmPassResult(findings=[])

    if context.llm is None:
        return _fail("no LLM provider was reserved for this request", {})

    request = LlmRequest(
        system_prompt=f"{options.system_prompt}\n\n{FORMAT_RULES.replace('<prefix>', options.rule_prefix)}",
        prompt=build_llm_prompt(options.task, files, context.other_changes, mask_fn),
        schema_name=options.schema_name,
        response_schema=RESPONSE_SCHEMA,
    )

    try:
        answer = await context.llm.client.complete(
            request,
            provider=context.llm.provider,
            deadline_at_ms=context.deadline_at_ms,
        )
    except LlmProviderError as exc:
        return _fail(
            "llm pass failed", {"provider": exc.provider, "kind": exc.kind, "status": exc.status}, exc
        )
    except Exception as exc:
        return _fail("llm pass failed", {}, exc)

    llm_usage = AgentLlmUsage(
        provider=answer.provider,
        model=answer.model,
        fallback_depth=answer.fallback_depth,
        prompt_tokens=answer.prompt_tokens,
        completion_tokens=answer.completion_tokens,
    )

    try:
        parsed = _LlmAnswer.model_validate(json.loads(answer.text))
    except Exception as exc:
        if options.required:
            raise LlmPassError("llm answer did not match the schema", cause=exc) from exc
        context.logger.warn(
            "llm answer did not match the schema; ignored", {"provider": answer.provider, "error": exc}
        )
        return LlmPassResult(findings=[], llm=llm_usage)

    added_by_file = {
        f.path: {line.line: line.text for line in parse_patch(f.patch).added_lines} for f in files
    }
    findings: list[Finding] = []
    dropped = 0
    for item in parsed.findings:
        lines = added_by_file.get(item.filePath)
        if not lines or item.lineStart not in lines:
            dropped += 1
            continue
        line_end = min(max(item.lineEnd, item.lineStart), item.lineStart + MAX_SPAN)
        suggestion = _ai_suggestion(lines, item.lineStart, line_end, item.suggestedCode, options.agent_name)
        rule_id = (
            item.ruleId
            if item.ruleId.startswith(options.rule_prefix)
            else f"{options.rule_prefix}{item.ruleId}"
        )
        cwe = item.cweId if (options.allow_cwe and CWE_RE.match(item.cweId)) else None
        findings.append(
            Finding(
                agent=options.agent_kind,
                rule_id=rule_id,
                title=item.title,
                description=mask_fn(item.description),
                location=CodeLocation(file_path=item.filePath, line_start=item.lineStart, line_end=line_end),
                severity=item.severity,
                confidence=min(1.0, max(0.0, item.confidence)),
                cwe_id=cwe,
                suggestion=suggestion,
            )
        )
    if dropped:
        context.logger.info("llm findings dropped: not on an added line", {"dropped": dropped})
    return LlmPassResult(findings=findings, llm=llm_usage)


def merge_rule_and_llm_findings(
    rules: list[Finding],
    llm: list[Finding],
    key_fn: Callable[[Finding], str],
) -> list[Finding]:
    merged = [f.model_copy(deep=True) for f in rules]
    extra: list[Finding] = []
    for finding in llm:
        duplicate = any(
            rule.location.file_path == finding.location.file_path
            and key_fn(rule) == key_fn(finding)
            and abs(rule.location.line_start - finding.location.line_start) <= DUPLICATE_LINES
            for rule in merged
        )
        if not duplicate:
            extra.append(finding)
            continue
        if finding.suggestion is None:
            continue
        for candidate in merged:
            if (
                candidate.suggestion is None
                and candidate.location.file_path == finding.location.file_path
                and finding.location.line_start <= candidate.location.line_start <= finding.location.line_end
                and key_fn(candidate) == key_fn(finding)
            ):
                candidate.suggestion = finding.suggestion
                candidate.location = finding.location.model_copy()
                break
    return [*merged, *extra]
