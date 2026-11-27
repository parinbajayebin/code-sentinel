from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from cs_contracts import (
    AgentKind,
    AgentLlmUsage,
    ChangedFile,
    Language,
    OtherChange,
    SkippedFile,
    SkipReason,
)
from cs_llm import (
    LlmLimits,
    LlmProviderName,
    QuotaBudget,
    QuotaCost,
    Reservation,
    ReserveOk,
    estimate_tokens,
)

LLM_AGENTS: frozenset[AgentKind] = frozenset(
    {AgentKind.SECURITY, AgentKind.PERFORMANCE, AgentKind.LOGIC, AgentKind.DOCUMENTATION}
)
PROVIDER_ORDER: tuple[LlmProviderName, ...] = ("groq", "gemini")
MIN_CALL_MS = 5_000.0

_JS_IMPORT = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)["']((?:\.{1,2}|[@~])/[^"']+)["']"""
)
_JS_EXTENSIONS = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
_JS_EXT_RE = re.compile(r"\.(?:[mc]?js|jsx)$")
_PY_FROM = re.compile(r"^[ \t]*from[ \t]+(\.*)([\w.]*)[ \t]+import[ \t]+([\w \t,()*]+)", re.MULTILINE)
_PY_IMPORT = re.compile(r"^[ \t]*import[ \t]+([\w.]+(?:[ \t]*,[ \t]*[\w.]+)*)", re.MULTILINE)


def agent_budget_ms(agent: AgentKind, agent_timeout_ms: int, llm_agent_timeout_ms: int | None = None) -> int:
    if llm_agent_timeout_ms is not None and agent in LLM_AGENTS:
        return max(agent_timeout_ms, llm_agent_timeout_ms)
    return agent_timeout_ms


def _normalize_path(path: str) -> str:
    p = path.replace("\\", "/")
    if p.startswith("./"):
        return p[2:]
    if p.startswith("/"):
        return p[1:]
    return p


def _join_rel(dir_parts: list[str], rel: str) -> str:
    parts = list(dir_parts)
    for part in rel.split("/"):
        if part == "..":
            if parts:
                parts.pop()
        elif part not in (".", ""):
            parts.append(part)
    return "/".join(parts)


def _added_text(patch: str) -> str:
    return "\n".join(
        line[1:] for line in patch.split("\n") if line.startswith("+") and not line.startswith("+++")
    )


def _python_imports(text: str, dir_parts: list[str]) -> list[list[str]]:
    modules: list[tuple[int, str]] = []
    for m in _PY_FROM.finditer(text):
        dots = len(m.group(1))
        base = m.group(2)
        if base:
            modules.append((dots, base))
        for item in re.sub(r"[()]", "", m.group(3)).split(","):
            name = item.strip().split()[0] if item.strip() else ""
            if name and name != "*":
                modules.append((dots, f"{base}.{name}" if base else name))
    for m in _PY_IMPORT.finditer(text):
        for name in m.group(1).split(","):
            stripped = name.strip()
            if stripped:
                modules.append((0, stripped))
    out: list[list[str]] = []
    for dots, name in modules:
        parts = [p for p in name.split(".") if p]
        prefix = dir_parts[: len(dir_parts) - (dots - 1)] if dots > 0 else []
        path = "/".join([*prefix, *parts])
        cands = [f"{path}.py", f"{path}/__init__.py"]
        out.append(cands if dots > 0 else [f"*/{c}" for c in cands])
    return out


def imported_paths(file: ChangedFile) -> list[list[str]]:
    text = file.content if file.content is not None else _added_text(file.patch)
    dir_parts = _normalize_path(file.path).split("/")[:-1]
    if file.language == Language.PYTHON:
        return _python_imports(text, dir_parts)
    if file.language in (Language.JAVASCRIPT, Language.TYPESCRIPT):
        results: list[list[str]] = []
        for m in _JS_IMPORT.finditer(text):
            spec = m.group(1)
            alias = spec.startswith("@/") or spec.startswith("~/")
            base = spec[2:] if alias else _join_rel(dir_parts, spec)
            stems = [base, _JS_EXT_RE.sub("", base)] if _JS_EXT_RE.search(base) else [base]
            cands = [
                *[stem + ext for stem in stems for ext in _JS_EXTENSIONS],
                *[f"{stem}/index{ext}" for stem in stems for ext in _JS_EXTENSIONS[1:]],
            ]
            results.append([f"*/{c}" for c in cands] if alias else cands)
        return results
    return []


def related_file_groups(files: list[ChangedFile]) -> list[list[int]]:
    index = {_normalize_path(f.path): i for i, f in enumerate(files)}
    parent = list(range(len(files)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def resolve(candidates: list[str]) -> int | None:
        for cand in candidates:
            if not cand.startswith("*/"):
                if cand in index:
                    return index[cand]
                continue
            suffix = cand[2:]
            if suffix in index:
                return index[suffix]
            matches = [idx for path, idx in index.items() if path.endswith(f"/{suffix}")]
            if len(matches) == 1:
                return matches[0]
        return None

    for i, f in enumerate(files):
        for targets in imported_paths(f):
            j = resolve(targets)
            if j is not None and j != i:
                parent[find(i)] = find(j)

    groups: dict[int, list[int]] = {}
    for i in range(len(files)):
        root = find(i)
        groups.setdefault(root, []).append(i)
    return list(groups.values())


@dataclass(frozen=True)
class PlanLimits:
    max_file_tokens: int
    max_batch_tokens: int
    review_max_tokens: int
    other_changes_tokens: int = 0


@dataclass(frozen=True)
class LlmBatch:
    files: list[ChangedFile]
    tokens: int
    other_changes: list[OtherChange]
    other_tokens: int


@dataclass(frozen=True)
class LlmReviewPlan:
    batches: list[LlmBatch]
    skipped: list[SkippedFile]


def file_tokens(file: ChangedFile) -> int:
    return estimate_tokens(file.patch) + (estimate_tokens(file.content) if file.content else 0)


def _without_content(file: ChangedFile) -> ChangedFile:
    return file.model_copy(update={"content": None})


def _shrink_to_batch(files: list[ChangedFile], max_batch_tokens: int) -> list[ChangedFile]:
    result = list(files)
    while sum(file_tokens(f) for f in result) > max_batch_tokens:
        whole = [(i, file_tokens(f)) for i, f in enumerate(result) if f.content is not None]
        if not whole:
            break
        largest_idx = max(whole, key=lambda item: item[1])[0]
        result[largest_idx] = _without_content(result[largest_idx])
    return result


def plan_llm_review(files: list[ChangedFile], limits: PlanLimits) -> LlmReviewPlan:
    fitted = [
        _without_content(f) if (f.content is not None and file_tokens(f) > limits.max_file_tokens) else f
        for f in files
    ]
    raw_groups = related_file_groups(fitted)
    scored_groups = []
    for idxs in raw_groups:
        members = [(fitted[i], i) for i in idxs]
        tot = sum(file_tokens(f) for f, _ in members)
        is_src = max(0 if f.language == Language.UNKNOWN else 1 for f, _ in members)
        scored_groups.append((members, tot, is_src))
    scored_groups.sort(key=lambda g: (-g[2], g[1], g[0][0][1]))

    batches: list[tuple[list[ChangedFile], int, set[int]]] = []
    skipped: list[SkippedFile] = []
    used = 0
    group_of: dict[str, int] = {}

    for group_id, (members, _, _) in enumerate(scored_groups):
        for f, _ in members:
            group_of[f.path] = group_id
        kept = [f for f, _ in members]
        for f in kept:
            if file_tokens(f) > limits.max_file_tokens:
                skipped.append(SkippedFile(path=f.path, reason=SkipReason.TOO_LARGE))
        kept = [f for f in kept if file_tokens(f) <= limits.max_file_tokens]
        kept = _shrink_to_batch(kept, limits.max_batch_tokens)

        admitted: list[ChangedFile] = []
        for f in kept:
            toks = file_tokens(f)
            if used + toks > limits.review_max_tokens:
                skipped.append(SkippedFile(path=f.path, reason=SkipReason.OVER_BUDGET))
                continue
            used += toks
            admitted.append(f)
        if not admitted:
            continue

        total = sum(file_tokens(f) for f in admitted)
        if total <= limits.max_batch_tokens and batches and batches[-1][1] + total <= limits.max_batch_tokens:
            last_files, last_tokens, last_groups = batches[-1]
            last_files.extend(admitted)
            batches[-1] = (last_files, last_tokens + total, last_groups | {group_id})
            continue

        cur_files: list[ChangedFile] = []
        cur_tokens = 0
        for f in admitted:
            toks = file_tokens(f)
            if cur_files and cur_tokens + toks > limits.max_batch_tokens:
                batches.append((cur_files, cur_tokens, {group_id}))
                cur_files = []
                cur_tokens = 0
            cur_files.append(f)
            cur_tokens += toks
        if cur_files:
            batches.append((cur_files, cur_tokens, {group_id}))

    out_batches: list[LlmBatch] = []
    for batch_files, tokens, batch_groups in batches:
        in_batch = {f.path for f in batch_files}
        others = [(f, i) for i, f in enumerate(files) if f.path not in in_batch]
        others.sort(key=lambda pair: (0 if group_of.get(pair[0].path, -1) in batch_groups else 1, pair[1]))
        other_tokens = 0
        other_changes: list[OtherChange] = []
        for f, _ in others:
            tok = estimate_tokens(f.patch) + estimate_tokens(f.path)
            if other_tokens + tok > limits.other_changes_tokens:
                other_changes.append(OtherChange(path=f.path, change_type=f.change_type))
                other_tokens += estimate_tokens(f.path)
            else:
                other_tokens += tok
                other_changes.append(OtherChange(path=f.path, change_type=f.change_type, patch=f.patch))
        out_batches.append(
            LlmBatch(files=batch_files, tokens=tokens, other_changes=other_changes, other_tokens=other_tokens)
        )
    return LlmReviewPlan(batches=out_batches, skipped=skipped)


@dataclass
class LlmRouting:
    budgets: dict[LlmProviderName, QuotaBudget]
    groq_by_agent: dict[AgentKind, QuotaBudget]
    plan: PlanLimits
    overhead_tokens: int
    groq_max_batch_tokens: int
    llm_agent_timeout_ms: int
    now_ms: Callable[[], float]
    sleep: Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class ReservedCall:
    provider: LlmProviderName
    budget: QuotaBudget
    reservation: Reservation


def create_llm_routing(
    limits: LlmLimits,
    llm_agent_timeout_ms: int,
    groq_accounts: dict[AgentKind, str] | None = None,
) -> LlmRouting | None:
    budgets: dict[LlmProviderName, QuotaBudget] = {}
    if limits.groq is not None:
        budgets["groq"] = QuotaBudget(limits.groq.limits, headroom=limits.headroom)
    if limits.gemini is not None:
        budgets["gemini"] = QuotaBudget(limits.gemini.limits, headroom=limits.headroom)
    if not budgets:
        return None

    groq_by_agent: dict[AgentKind, QuotaBudget] = {}
    accounts: dict[str, QuotaBudget] = {}
    for agent, name in (groq_accounts or {}).items():
        if limits.groq is None or name == "default":
            continue
        if name not in accounts:
            accounts[name] = QuotaBudget(limits.groq.limits, headroom=limits.headroom)
        groq_by_agent[agent] = accounts[name]

    overhead = limits.prompt_reserve_tokens + limits.max_output_tokens
    groq_call_tokens = (
        math.floor(limits.groq.limits.tokens_per_minute * limits.headroom) if limits.groq else 0
    )
    return LlmRouting(
        budgets=budgets,
        groq_by_agent=groq_by_agent,
        plan=PlanLimits(
            max_file_tokens=limits.max_file_tokens,
            max_batch_tokens=limits.max_batch_tokens,
            review_max_tokens=limits.review_max_tokens,
            other_changes_tokens=limits.other_changes_tokens,
        ),
        overhead_tokens=overhead,
        groq_max_batch_tokens=max(0, groq_call_tokens - overhead),
        llm_agent_timeout_ms=llm_agent_timeout_ms,
        now_ms=lambda: time.time() * 1000.0,
        sleep=asyncio.sleep,
    )


async def reserve_batch(
    routing: LlmRouting,
    batch_tokens: int,
    deadline_at_ms: float,
    agent: AgentKind | None = None,
) -> ReservedCall | None:
    cost = QuotaCost(requests=1, tokens=batch_tokens + routing.overhead_tokens)

    def budget_of(provider: LlmProviderName) -> QuotaBudget | None:
        if provider == "groq" and agent is not None and agent in routing.groq_by_agent:
            return routing.groq_by_agent[agent]
        return routing.budgets.get(provider)

    candidates = [
        p
        for p in PROVIDER_ORDER
        if budget_of(p) is not None and (p != "groq" or batch_tokens <= routing.groq_max_batch_tokens)
    ]

    while True:
        earliest: float | None = None
        for provider in candidates:
            budget = budget_of(provider)
            assert budget is not None
            res = budget.try_reserve(cost)
            if isinstance(res, ReserveOk):
                return ReservedCall(provider=provider, budget=budget, reservation=res.reservation)
            if res.retry_at_ms is not None:
                earliest = res.retry_at_ms if earliest is None else min(earliest, res.retry_at_ms)
        if earliest is None or earliest > deadline_at_ms - MIN_CALL_MS:
            return None
        wait_s = max(0.0, (earliest - routing.now_ms()) / 1000.0)
        await routing.sleep(wait_s)


def settle_call(routing: LlmRouting, reserved: ReservedCall, llm: AgentLlmUsage | None) -> None:
    budget = reserved.budget
    used = (llm.prompt_tokens or 0) + (llm.completion_tokens or 0) if llm else 0
    if not llm or not llm.provider or used == 0:
        budget.release(reserved.reservation)
        return
    if llm.provider == reserved.provider:
        budget.settle(reserved.reservation, used)
        return
    budget.release(reserved.reservation)
    if llm.provider == "groq":
        answered = routing.budgets.get("groq")
        if answered is not None:
            answered.charge(QuotaCost(requests=1, tokens=used))
    elif llm.provider == "gemini":
        answered = routing.budgets.get("gemini")
        if answered is not None:
            answered.charge(QuotaCost(requests=1, tokens=used))
