from __future__ import annotations

import time

from cs_agent_kit import AgentContext, AnalysisResult
from cs_contracts import AgentKind, ChangedFile, HealthStatus, Language, SkippedFile, SkipReason
from cs_service_kit import HttpError

from .findings import fragment_findings
from .fragments import build_fragments
from .sandbox import Sandbox, SandboxTimeoutError


class StyleAgent:
    kind = AgentKind.STYLE
    version = "1.0.0"
    languages = [Language.JAVASCRIPT, Language.TYPESCRIPT, Language.PYTHON]
    uses_llm = False
    produces_deterministic_fixes = True
    max_diff_bytes = 5_000_000
    max_file_tokens = 50_000
    rules = None

    def __init__(self, sandbox: Sandbox) -> None:
        self._sandbox = sandbox

    async def analyze(self, files: list[ChangedFile], context: AgentContext) -> AnalysisResult:
        fragments = build_fragments(files)
        if not fragments:
            return AnalysisResult(findings=[])

        timeout_ms: float | None = None
        if context.deadline_at_ms is not None:
            timeout_ms = max(1.0, context.deadline_at_ms - (time.time() * 1000.0))

        try:
            result = await self._sandbox.run([frag.sandbox_file for frag in fragments], timeout_ms=timeout_ms)
        except SandboxTimeoutError:
            context.logger.warn("sandbox stopped at the deadline", {})
            return AnalysisResult(
                findings=[],
                skipped=[SkippedFile(path=f.path, reason=SkipReason.OVER_BUDGET) for f in files],
            )
        except Exception as exc:
            context.logger.error("sandbox run failed", {"error": exc})
            raise HttpError(503, "sandbox_unavailable", "The style sandbox could not run") from exc

        findings = [
            finding
            for frag in fragments
            for finding in fragment_findings(frag, result.files.get(frag.sandbox_file.name))
        ]
        unparsed = sum(
            1
            for frag in fragments
            if (r := result.files.get(frag.sandbox_file.name)) is not None and r.parseError
        )
        if unparsed:
            context.logger.info(
                "hunks left out: they do not parse on their own",
                {"unparsed": unparsed, "total": len(fragments)},
            )
        return AnalysisResult(findings=findings)

    async def health(self) -> dict[str, HealthStatus]:
        return {"sandbox": await self._sandbox.health()}
