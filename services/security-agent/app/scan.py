from __future__ import annotations

from cs_agent_kit import parse_patch
from cs_contracts import AgentKind, ChangedFile, CodeLocation, Finding, Severity

from .rules import CODE_RULES, is_comment_line
from .secrets import find_secrets, mask_secrets, mask_value


def scan_file(file: ChangedFile) -> list[Finding]:
    findings: list[Finding] = []
    for added in parse_patch(file.patch).added_lines:
        loc = CodeLocation(file_path=file.path, line_start=added.line, line_end=added.line)
        for secret in find_secrets(added.text):
            shown = mask_value(added.text[secret.start : secret.end])
            findings.append(
                Finding(
                    agent=AgentKind.SECURITY,
                    rule_id=secret.rule_id,
                    title=f"{secret.title} committed in code",
                    description=(
                        f"{secret.title} ({shown}) is hardcoded. Revoke it, then load it from the "
                        "environment or a secret manager."
                    ),
                    location=loc,
                    severity=Severity.CRITICAL,
                    confidence=secret.confidence,
                    cwe_id="CWE-798",
                )
            )
        if is_comment_line(added.text, file.language):
            continue
        seen: set[str] = set()
        for rule in CODE_RULES:
            if file.language not in rule.languages or rule.rule_id in seen:
                continue
            if not rule.pattern.search(added.text):
                continue
            seen.add(rule.rule_id)
            findings.append(
                Finding(
                    agent=AgentKind.SECURITY,
                    rule_id=rule.rule_id,
                    title=rule.title,
                    description=f"{rule.description} Line: {mask_secrets(added.text.strip())[:160]}",
                    location=loc,
                    severity=rule.severity,
                    confidence=rule.confidence,
                    cwe_id=rule.cwe_id,
                )
            )
    return findings
