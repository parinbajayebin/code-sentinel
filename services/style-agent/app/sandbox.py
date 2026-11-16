from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from pydantic import BaseModel

from cs_contracts import HealthStatus

DEFAULT_SANDBOX_IMAGE = "code-sentinel/style-sandbox:2"


@dataclass(frozen=True)
class SandboxFile:
    name: str
    content: str


class SandboxDiagnostic(BaseModel):
    line: int
    column: int
    ruleId: str
    message: str
    fixable: bool


class SandboxFileResult(BaseModel):
    diagnostics: list[SandboxDiagnostic]
    formatted: str | None = None
    parseError: str | None = None


class SandboxResult(BaseModel):
    files: dict[str, SandboxFileResult]


class SandboxTimeoutError(Exception):
    pass


class Sandbox(Protocol):
    async def run(self, files: list[SandboxFile], *, timeout_ms: float | None = None) -> SandboxResult: ...
    async def health(self) -> HealthStatus: ...


async def _exec_no_shell(
    *args: str,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 60.0,
) -> str:
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise SandboxTimeoutError(f"{args[0]} timed out after {timeout_s}s") from exc

    if proc.returncode != 0:
        err = stderr_b.decode("utf-8", errors="replace")[:2000]
        raise RuntimeError(f"{args[0]} exited with {proc.returncode}: {err}")
    return stdout_b.decode("utf-8")


class DockerSandbox:
    def __init__(
        self,
        *,
        image: str = DEFAULT_SANDBOX_IMAGE,
        memory: str = "512m",
        cpus: str = "1",
        pids_limit: int = 128,
        timeout_ms: float = 60_000.0,
    ) -> None:
        self.image = image
        self.memory = memory
        self.cpus = cpus
        self.pids_limit = pids_limit
        self.timeout_ms = timeout_ms

    async def run(self, files: list[SandboxFile], *, timeout_ms: float | None = None) -> SandboxResult:
        work_dir = tempfile.mkdtemp(prefix="style-sandbox-")
        name = f"style-sandbox-{uuid4()}"
        effective_ms = min(self.timeout_ms, timeout_ms) if timeout_ms is not None else self.timeout_ms
        try:
            for item in files:
                (Path(work_dir) / item.name).write_text(item.content, encoding="utf-8")
            try:
                stdout = await _exec_no_shell(
                    "docker",
                    "run",
                    "--rm",
                    "--name",
                    name,
                    "--network",
                    "none",
                    "--read-only",
                    "--memory",
                    self.memory,
                    "--cpus",
                    self.cpus,
                    "--pids-limit",
                    str(self.pids_limit),
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--tmpfs",
                    "/tmp:rw,size=64m",
                    "--mount",
                    f"type=bind,source={work_dir},target=/opt/lint/work,readonly",
                    self.image,
                    timeout_s=max(1.0, effective_ms / 1000.0),
                )
            except SandboxTimeoutError:
                with contextlib.suppress(Exception):
                    await _exec_no_shell("docker", "kill", name, timeout_s=10.0)
                raise
            return SandboxResult.model_validate(json.loads(stdout))
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    async def health(self) -> HealthStatus:
        try:
            await _exec_no_shell(
                "docker", "image", "inspect", "--format", "{{.Id}}", self.image, timeout_s=10.0
            )
            return HealthStatus.OK
        except Exception:
            return HealthStatus.UNAVAILABLE


class ProcessSandbox:
    def __init__(
        self,
        *,
        root: str = "/opt/lint",
        timeout_ms: float = 60_000.0,
        max_old_space_mb: int = 384,
    ) -> None:
        self.root = Path(root)
        self.timeout_ms = timeout_ms
        self.max_old_space_mb = max_old_space_mb
        self._lock = asyncio.Lock()
        self._healthy = False

    async def run(self, files: list[SandboxFile], *, timeout_ms: float | None = None) -> SandboxResult:
        async with self._lock:
            work_dir = self.root / "work" / str(uuid4())
            work_dir.mkdir(parents=True, exist_ok=True)
            effective_ms = min(self.timeout_ms, timeout_ms) if timeout_ms is not None else self.timeout_ms
            try:
                for item in files:
                    (work_dir / item.name).write_text(item.content, encoding="utf-8")
                env = {
                    "PATH": os.environ.get("PATH", ""),
                    "HOME": tempfile.gettempdir(),
                    "LINT_ROOT": str(self.root),
                    "LINT_WORK": str(work_dir),
                    "NODE_ENV": "production",
                    "RUFF_NO_CACHE": "true",
                    "BLACK_CACHE_DIR": str(Path(tempfile.gettempdir()) / "black"),
                }
                stdout = await _exec_no_shell(
                    "node",
                    f"--max-old-space-size={self.max_old_space_mb}",
                    str(self.root / "run.mjs"),
                    cwd=str(self.root),
                    env=env,
                    timeout_s=max(1.0, effective_ms / 1000.0),
                )
                return SandboxResult.model_validate(json.loads(stdout))
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)

    async def health(self) -> HealthStatus:
        if self._healthy:
            return HealthStatus.OK
        try:
            if not (self.root / "run.mjs").is_file():
                return HealthStatus.UNAVAILABLE
            if not (self.root / "node_modules" / "eslint" / "package.json").is_file():
                return HealthStatus.UNAVAILABLE
            await _exec_no_shell("ruff", "--version", timeout_s=10.0)
            await _exec_no_shell("black", "--version", timeout_s=10.0)
            self._healthy = True
            return HealthStatus.OK
        except Exception:
            return HealthStatus.UNAVAILABLE
