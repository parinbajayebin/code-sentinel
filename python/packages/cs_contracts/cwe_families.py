from __future__ import annotations

from collections.abc import Mapping
from typing import Any

FAMILIES: dict[str, tuple[str, ...]] = {
    "hardcoded-credentials": ("CWE-798", "CWE-259", "CWE-321", "CWE-522", "CWE-547"),
    "sql-injection": ("CWE-89", "CWE-564", "CWE-943"),
    "command-injection": ("CWE-78", "CWE-77", "CWE-88"),
    "code-injection": ("CWE-94", "CWE-95"),
    "cross-site-scripting": ("CWE-79", "CWE-80"),
    "path-traversal": ("CWE-22", "CWE-23", "CWE-35", "CWE-73"),
    "unsafe-deserialization": ("CWE-502",),
    "open-redirect": ("CWE-601",),
}

FAMILY_OF: dict[str, str] = {cwe_id: family for family, ids in FAMILIES.items() for cwe_id in ids}


def issue_key(finding: Mapping[str, Any] | Any) -> str:
    """Shared deduplication key: CWE family, else CWE id, else ruleId."""
    if isinstance(finding, Mapping):
        cwe_id = finding.get("cwe_id") or finding.get("cweId")
        rule_id = str(finding.get("rule_id") or finding.get("ruleId") or "")
    else:
        cwe_id = getattr(finding, "cwe_id", None)
        rule_id = str(getattr(finding, "rule_id", ""))
    if not cwe_id:
        return rule_id
    return FAMILY_OF.get(str(cwe_id), str(cwe_id))
