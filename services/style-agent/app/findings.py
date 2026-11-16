from __future__ import annotations

import re
from dataclasses import dataclass

from cs_contracts import AgentKind, CodeLocation, Finding, Language, Severity, Suggestion, SuggestionKind

from .fragments import WRAPPER_OPEN, Fragment
from .sandbox import SandboxFileResult

MERGE_GAP_LINES = 3
MAX_DIFF_LINES = 2000
WARNING_RULE = re.compile(
    r"^(?:ruff/[FB]\d|eslint/(?:no-dupe|no-self|no-cond-assign|no-constant|no-unsafe|use-isnan|valid-typeof))"
)


@dataclass
class _Block:
    a_start: int
    a_end: int
    b_start: int
    b_end: int
    changes: int = 1


def _line_key(line: str) -> str:
    return re.sub(r"[;,]+$", "", re.sub(r"\s+", "", line))


def changed_blocks(a: list[str], b: list[str]) -> list[_Block]:
    if len(a) > MAX_DIFF_LINES or len(b) > MAX_DIFF_LINES:
        return [_Block(0, len(a), 0, len(b))]
    ka = [_line_key(line) for line in a]
    kb = [_line_key(line) for line in b]

    na, nb = len(a), len(b)
    lcs = [[0] * (nb + 1) for _ in range(na + 1)]
    for i in range(na - 1, -1, -1):
        for j in range(nb - 1, -1, -1):
            if ka[i] == kb[j]:
                lcs[i][j] = lcs[i + 1][j + 1] + 1
            else:
                lcs[i][j] = max(lcs[i + 1][j], lcs[i][j + 1])

    blocks: list[_Block] = []
    i = j = 0
    open_block: _Block | None = None

    def close() -> None:
        nonlocal open_block
        if open_block is not None:
            if (open_block.a_end - open_block.a_start) == (open_block.b_end - open_block.b_start):
                span = open_block.a_end - open_block.a_start
                for k in range(span):
                    blocks.append(
                        _Block(
                            open_block.a_start + k,
                            open_block.a_start + k + 1,
                            open_block.b_start + k,
                            open_block.b_start + k + 1,
                        )
                    )
            else:
                blocks.append(open_block)
            open_block = None

    while i < na or j < nb:
        if i < na and j < nb and ka[i] == kb[j]:
            close()
            if a[i] != b[j]:
                blocks.append(_Block(i, i + 1, j, j + 1))
            i += 1
            j += 1
            continue
        if open_block is None:
            open_block = _Block(i, i, j, j)
        if j < nb and (i == na or lcs[i][j + 1] >= lcs[i + 1][j]):
            j += 1
            open_block.b_end = j
        else:
            i += 1
            open_block.a_end = i
    close()

    result: list[_Block] = []
    for blk in blocks:
        prev = result[-1] if result else None
        if blk.a_end > blk.a_start:
            result.append(blk)
        elif prev is not None and prev.a_end == blk.a_start and prev.b_end == blk.b_start:
            prev.b_end = blk.b_end
        elif blk.a_start > 0:
            result.append(_Block(blk.a_start - 1, blk.a_end, blk.b_start - 1, blk.b_end))
        else:
            result.append(_Block(0, 1, blk.b_start, blk.b_end + 1))
    return result


def _strip_wrapper(lines: list[str], fragment: Fragment) -> list[str] | None:
    prefix = fragment.prefix_lines
    suffix = fragment.suffix_lines
    head = lines[:prefix]
    tail = lines[-suffix:] if suffix else []
    if not all(line.strip() == WRAPPER_OPEN for line in head):
        return None
    if not all(line.strip() == "}" for line in tail):
        return None
    end = len(lines) - suffix if suffix else len(lines)
    return lines[prefix:end]


def _lint_findings(fragment: Fragment, result: SandboxFileResult) -> list[Finding]:
    findings: list[Finding] = []
    seen: set[str] = set()
    for diag in result.diagnostics:
        idx = diag.line - 1 - fragment.prefix_lines
        if idx < 0 or idx >= len(fragment.hunk.lines):
            continue
        line = fragment.hunk.lines[idx]
        key = f"{diag.ruleId}:{line.line}"
        if not line.added or key in seen:
            continue
        seen.add(key)
        sev = Severity.WARNING if WARNING_RULE.match(diag.ruleId) else Severity.INFO
        suffix = " (auto-fixable with the linter's --fix)" if diag.fixable else ""
        findings.append(
            Finding(
                agent=AgentKind.STYLE,
                rule_id=f"style/{diag.ruleId}",
                title=diag.message.split("\n")[0][:120],
                description=f"{diag.ruleId}: {diag.message}{suffix}",
                location=CodeLocation(file_path=fragment.file.path, line_start=line.line, line_end=line.line),
                severity=sev,
                confidence=0.95,
            )
        )
    return findings


def _format_findings(fragment: Fragment, result: SandboxFileResult) -> list[Finding]:
    if result.formatted is None:
        return []
    tool = "black" if fragment.file.language == Language.PYTHON else "prettier"
    before = fragment.hunk.lines
    raw_lines = result.formatted.rstrip("\n").split("\n")
    stripped = _strip_wrapper(raw_lines, fragment)
    if stripped is None:
        return []
    after = ["" if line == "" else fragment.indent + line for line in stripped]
    if len(after) == len(before) and all(a == b.text for a, b in zip(after, before, strict=True)):
        return []

    def make_finding(
        start: int,
        end: int,
        original: list[str],
        suggested: list[str] | None,
        changes: int = 1,
    ) -> Finding:
        title = (
            f"{changes} formatting changes from {tool}" if changes > 1 else f"Formatting differs from {tool}"
        )
        if suggested is not None:
            what = f"{changes} nearby places in these lines, in one fix" if changes > 1 else "these lines"
            desc = f"{tool} reformats {what}; the fix below is deterministic and safe to apply (FR-STY-03)."
            suggestion = Suggestion(
                kind=SuggestionKind.DETERMINISTIC,
                original_snippet="\n".join(original),
                suggested_snippet="\n".join(suggested),
                explanation=f"Formatted with {tool}.",
            )
        else:
            desc = (
                f"{tool} would reformat this hunk, which also touches unchanged lines; "
                f"run {tool} on the file."
            )
            suggestion = None
        return Finding(
            agent=AgentKind.STYLE,
            rule_id=f"style/{tool}",
            title=title,
            description=desc,
            location=CodeLocation(file_path=fragment.file.path, line_start=start, line_end=end),
            severity=Severity.INFO,
            confidence=1.0,
            suggestion=suggestion,
        )

    fixable: list[_Block] = []
    touches_context: list[int] = []
    for block in changed_blocks([line.text for line in before], after):
        lines = before[block.a_start : block.a_end]
        if all(line.added for line in lines):
            prev = fixable[-1] if fixable else None
            gap = (block.a_start - prev.a_end) if prev is not None else -1
            if prev is not None and 0 <= gap <= MERGE_GAP_LINES and (block.b_start - prev.b_end) == gap:
                prev.a_end = block.a_end
                prev.b_end = block.b_end
                prev.changes += 1
            else:
                fixable.append(block)
        elif len(lines) > 1 and any(line.added for line in lines):
            touches_context.extend(line.line for line in lines if line.added)

    out = [
        make_finding(
            before[blk.a_start : blk.a_end][0].line,
            before[blk.a_start : blk.a_end][-1].line,
            [line.text for line in before[blk.a_start : blk.a_end]],
            after[blk.b_start : blk.b_end],
            blk.changes,
        )
        for blk in fixable
    ]
    if touches_context:
        out.append(make_finding(min(touches_context), max(touches_context), [], None))
    return out


def fragment_findings(fragment: Fragment, result: SandboxFileResult | None) -> list[Finding]:
    if result is None or result.parseError:
        return []
    return [*_lint_findings(fragment, result), *_format_findings(fragment, result)]
