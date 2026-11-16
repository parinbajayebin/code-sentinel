from __future__ import annotations

import re
from dataclasses import dataclass

from cs_contracts import CapabilityRule, Language, Severity

PY_LANGUAGES = (Language.PYTHON,)
JS_LANGUAGES = (Language.JAVASCRIPT, Language.TYPESCRIPT)

PY_INPUT = r"\b(?:request\.|input\(|sys\.argv|params\[|args\.get|kwargs\[)"
JS_INPUT = r"\b(?:req|request)\.(?:params|query|body|headers|cookies)\b"


@dataclass(frozen=True)
class CodeRule:
    rule_id: str
    title: str
    description: str
    severity: Severity
    confidence: float
    cwe_id: str
    languages: tuple[Language, ...]
    pattern: re.Pattern[str]


CODE_RULES: tuple[CodeRule, ...] = (
    CodeRule(
        rule_id="security/sql-injection",
        title="SQL built from string formatting",
        description=(
            "The query text is assembled from variables. "
            "Pass values as query parameters so the driver escapes them."
        ),
        severity=Severity.CRITICAL,
        confidence=0.85,
        cwe_id="CWE-89",
        languages=PY_LANGUAGES,
        pattern=re.compile(
            r"\.(?:execute|executemany|raw)\s*\(\s*(?:f[\"']|[\"'][^\"']*[\"']\s*(?:%|\+|\.format\s*\())"
        ),
    ),
    CodeRule(
        rule_id="security/sql-injection",
        title="SQL built from string interpolation",
        description=(
            "The query text is assembled from variables. "
            "Pass values as query parameters (placeholders) instead."
        ),
        severity=Severity.CRITICAL,
        confidence=0.85,
        cwe_id="CWE-89",
        languages=JS_LANGUAGES,
        pattern=re.compile(
            r"\.(?:query|execute|raw|\$queryRawUnsafe|\$executeRawUnsafe)\s*\(\s*(?:`[^`]*\$\{|[\"'][^\"']*[\"']\s*\+)"
        ),
    ),
    CodeRule(
        rule_id="security/command-injection",
        title="Shell command with shell=True",
        description=(
            "Running through the shell lets crafted input chain extra commands. "
            "Pass an argument list and drop shell=True."
        ),
        severity=Severity.CRITICAL,
        confidence=0.8,
        cwe_id="CWE-78",
        languages=PY_LANGUAGES,
        pattern=re.compile(
            r"\bsubprocess\.(?:run|call|Popen|check_output|check_call)\s*\(.*\bshell\s*=\s*True"
        ),
    ),
    CodeRule(
        rule_id="security/command-injection",
        title="Shell command via os.system or os.popen",
        description="os.system and os.popen run a shell string. Use subprocess with an argument list.",
        severity=Severity.WARNING,
        confidence=0.7,
        cwe_id="CWE-78",
        languages=PY_LANGUAGES,
        pattern=re.compile(r"\bos\.(?:system|popen)\s*\("),
    ),
    CodeRule(
        rule_id="security/command-injection",
        title="Shell command built from a string",
        description=(
            "exec runs a shell string assembled from variables. Use execFile or spawn with an argument array."
        ),
        severity=Severity.CRITICAL,
        confidence=0.8,
        cwe_id="CWE-78",
        languages=JS_LANGUAGES,
        pattern=re.compile(r"\bexec(?:Sync)?\s*\(\s*(?:`[^`]*\$\{|[\"'][^\"']*[\"']\s*\+)"),
    ),
    CodeRule(
        rule_id="security/insecure-deserialization",
        title="Untrusted pickle / marshal data",
        description=(
            "Unpickling runs arbitrary code from the data. "
            "Use a safe format such as JSON for anything not produced by this process."
        ),
        severity=Severity.CRITICAL,
        confidence=0.8,
        cwe_id="CWE-502",
        languages=PY_LANGUAGES,
        pattern=re.compile(r"\b(?:pickle|cPickle|marshal|dill)\.loads?\s*\("),
    ),
    CodeRule(
        rule_id="security/insecure-deserialization",
        title="yaml.load without a safe loader",
        description=(
            "yaml.load with the default loader can build arbitrary objects. "
            "Use yaml.safe_load or Loader=yaml.SafeLoader."
        ),
        severity=Severity.CRITICAL,
        confidence=0.85,
        cwe_id="CWE-502",
        languages=PY_LANGUAGES,
        pattern=re.compile(r"\byaml\.(?:load|load_all)\s*\((?![^)]*Safe)"),
    ),
    CodeRule(
        rule_id="security/insecure-deserialization",
        title="node-serialize unserialize",
        description=(
            "unserialize evaluates functions embedded in the payload. Parse untrusted data with JSON.parse."
        ),
        severity=Severity.CRITICAL,
        confidence=0.85,
        cwe_id="CWE-502",
        languages=JS_LANGUAGES,
        pattern=re.compile(r"\bunserialize\s*\("),
    ),
    CodeRule(
        rule_id="security/code-injection",
        title="Dynamic code execution",
        description="eval / exec run a string as code. Replace with explicit parsing or a lookup table.",
        severity=Severity.WARNING,
        confidence=0.75,
        cwe_id="CWE-95",
        languages=PY_LANGUAGES,
        pattern=re.compile(r"(?<![\w.])(?:eval|exec)\s*\("),
    ),
    CodeRule(
        rule_id="security/code-injection",
        title="Dynamic code execution",
        description=(
            "eval / new Function run a string as code. Replace with explicit parsing or a lookup table."
        ),
        severity=Severity.WARNING,
        confidence=0.75,
        cwe_id="CWE-95",
        languages=JS_LANGUAGES,
        pattern=re.compile(r"(?<![\w.])eval\s*\(|\bnew\s+Function\s*\("),
    ),
    CodeRule(
        rule_id="security/xss",
        title="HTML written without escaping",
        description=(
            "Assigning to innerHTML / outerHTML or calling document.write renders markup as-is. "
            "Use textContent or sanitise first."
        ),
        severity=Severity.WARNING,
        confidence=0.7,
        cwe_id="CWE-79",
        languages=JS_LANGUAGES,
        pattern=re.compile(
            r"\.(?:innerHTML|outerHTML)\s*\+?=(?!=)|\bdocument\.write(?:ln)?\s*\(|\binsertAdjacentHTML\s*\("
        ),
    ),
    CodeRule(
        rule_id="security/xss",
        title="dangerouslySetInnerHTML",
        description="React renders this HTML without escaping. Sanitise it or render text instead.",
        severity=Severity.WARNING,
        confidence=0.7,
        cwe_id="CWE-79",
        languages=JS_LANGUAGES,
        pattern=re.compile(r"\bdangerouslySetInnerHTML\s*="),
    ),
    CodeRule(
        rule_id="security/xss",
        title="Template output marked safe",
        description="Marking request data as safe disables auto-escaping.",
        severity=Severity.WARNING,
        confidence=0.65,
        cwe_id="CWE-79",
        languages=PY_LANGUAGES,
        pattern=re.compile(rf"\b(?:mark_safe|Markup)\s*\(.*{PY_INPUT}"),
    ),
    CodeRule(
        rule_id="security/path-traversal",
        title="File path from request data",
        description="A path built from request data can escape the intended folder with ../.",
        severity=Severity.WARNING,
        confidence=0.7,
        cwe_id="CWE-22",
        languages=PY_LANGUAGES,
        pattern=re.compile(rf"\b(?:open|send_file|os\.path\.join|Path)\s*\(.*{PY_INPUT}"),
    ),
    CodeRule(
        rule_id="security/path-traversal",
        title="File path from request data",
        description="A path built from request data can escape the intended folder with ../.",
        severity=Severity.WARNING,
        confidence=0.7,
        cwe_id="CWE-22",
        languages=JS_LANGUAGES,
        pattern=re.compile(
            rf"\b(?:readFile|readFileSync|createReadStream|writeFile|writeFileSync|sendFile|unlink|path\.join|path\.resolve)\s*\(.*{JS_INPUT}"
        ),
    ),
)


def is_comment_line(text: str, language: Language) -> bool:
    trimmed = text.lstrip()
    if language == Language.PYTHON:
        return trimmed.startswith("#")
    return trimmed.startswith("//") or trimmed.startswith("/*") or trimmed.startswith("*")


def capability_rules(secret_rules: list[tuple[str, str]]) -> list[CapabilityRule]:
    seen: dict[str, CapabilityRule] = {}
    for rule in CODE_RULES:
        if rule.rule_id not in seen:
            seen[rule.rule_id] = CapabilityRule(
                rule_id=rule.rule_id, title=rule.title, default_severity=rule.severity
            )
    for rule_id, title in secret_rules:
        if rule_id not in seen:
            seen[rule_id] = CapabilityRule(rule_id=rule_id, title=title, default_severity=Severity.CRITICAL)
    return list(seen.values())
