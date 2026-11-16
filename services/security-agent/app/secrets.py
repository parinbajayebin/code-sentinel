from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass


@dataclass(frozen=True)
class SecretMatch:
    rule_id: str
    title: str
    start: int
    end: int
    confidence: float


@dataclass(frozen=True)
class _SecretPattern:
    rule_id: str
    title: str
    pattern: re.Pattern[str]
    confidence: float
    group: int | None = None


_PATTERNS: tuple[_SecretPattern, ...] = (
    _SecretPattern(
        "security/secret-aws-access-key", "AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), 0.95
    ),
    _SecretPattern(
        "security/secret-github-token",
        "GitHub token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b"),
        0.95,
    ),
    _SecretPattern(
        "security/secret-google-api-key", "Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), 0.9
    ),
    _SecretPattern(
        "security/secret-slack-token", "Slack token", re.compile(r"\bxox[abprs]-[0-9A-Za-z-]{10,}\b"), 0.9
    ),
    _SecretPattern(
        "security/secret-stripe-key", "Stripe live key", re.compile(r"\b[sr]k_live_[0-9A-Za-z]{20,}\b"), 0.95
    ),
    _SecretPattern("security/secret-groq-key", "Groq API key", re.compile(r"\bgsk_[0-9A-Za-z]{40,}\b"), 0.9),
    _SecretPattern(
        "security/secret-private-key",
        "Private key",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"),
        0.95,
    ),
    _SecretPattern(
        "security/secret-hardcoded-credential",
        "Hardcoded credential",
        re.compile(
            r"[\w.-]*(?:password|passwd|pwd|secret|api[_-]?key|auth[_-]?token|access[_-]?token)[\w.-]*[\"']?\s*[:=]\s*[\"']([^\"'\s]{8,})[\"']",
            re.IGNORECASE,
        ),
        0.7,
        group=1,
    ),
)

SECRET_RULES: list[tuple[str, str]] = [(p.rule_id, p.title) for p in _PATTERNS]

_PLACEHOLDER = re.compile(
    r"^(?:x+|\*+|changeme|password|secret|example|dummy|test|sample|placeholder|your[_-]|<|\$\{|\{\{|%\(|process\.env|os\.environ)",
    re.IGNORECASE,
)


def _entropy(value: str) -> float:
    counts = Counter(value)
    length = len(value)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def find_secrets(line: str) -> list[SecretMatch]:
    matches: list[SecretMatch] = []
    for pat in _PATTERNS:
        for m in pat.pattern.finditer(line):
            value = m.group(0) if pat.group is None else m.group(pat.group)
            if not value:
                continue
            if pat.group is not None and (_PLACEHOLDER.match(value) or _entropy(value) < 3.0):
                continue
            start = m.start(0 if pat.group is None else pat.group)
            end = start + len(value)
            if any(start < existing.end and existing.start < end for existing in matches):
                continue
            matches.append(
                SecretMatch(
                    rule_id=pat.rule_id, title=pat.title, start=start, end=end, confidence=pat.confidence
                )
            )
    matches.sort(key=lambda item: item.start)
    return matches


def mask_value(value: str) -> str:
    prefix_len = min(4, len(value) // 4)
    return f"{value[:prefix_len]}****"


def mask_secrets(line: str) -> str:
    masked = line
    for match in reversed(find_secrets(line)):
        masked = masked[: match.start] + mask_value(line[match.start : match.end]) + masked[match.end :]
    return masked
