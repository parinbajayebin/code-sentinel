from __future__ import annotations

import re
from dataclasses import dataclass

from cs_agent_kit import Hunk, NewLine, hunk_text, parse_patch
from cs_contracts import ChangedFile, Language

from .sandbox import SandboxFile

WRAPPER_OPEN = "function __cs_wrap__() {"

_DEFAULT_EXT = {
    Language.PYTHON: "py",
    Language.JAVASCRIPT: "js",
    Language.TYPESCRIPT: "ts",
}
_KNOWN_EXT = re.compile(r"\.(py|js|jsx|mjs|cjs|ts|tsx|mts|cts)$", re.IGNORECASE)
_LEADING_WS = re.compile(r"^[ \t]*")


@dataclass(frozen=True)
class Fragment:
    file: ChangedFile
    hunk: Hunk
    indent: str
    prefix_lines: int
    suffix_lines: int
    sandbox_file: SandboxFile


def brace_balance(code: str) -> tuple[int, int]:
    depth = 0
    lowest = 0
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            nl = code.find("\n", i)
            if nl == -1:
                break
            i = nl
        elif ch == "/" and nxt == "*":
            end = code.find("*/", i + 2)
            if end == -1:
                break
            i = end + 1
        elif ch in ('"', "'", "`"):
            i += 1
            while i < n and code[i] != ch:
                if code[i] == "\\":
                    i += 1
                elif code[i] == "\n" and ch != "`":
                    break
                i += 1
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            lowest = min(lowest, depth)
        i += 1
    return abs(lowest), depth - lowest


def _common_indent(lines: list[str]) -> str:
    indents = [_LEADING_WS.match(line).group(0) for line in lines if line.strip() != ""]  # type: ignore[union-attr]
    if not indents:
        return ""
    shortest = indents[0]
    for indent in indents[1:]:
        idx = 0
        limit = min(len(shortest), len(indent))
        while idx < limit and shortest[idx] == indent[idx]:
            idx += 1
        shortest = shortest[:idx]
    return shortest


def build_fragments(files: list[ChangedFile]) -> list[Fragment]:
    fragments: list[Fragment] = []
    for file_idx, file in enumerate(files):
        m = _KNOWN_EXT.search(file.path)
        ext = m.group(1).lower() if m else _DEFAULT_EXT.get(file.language)
        if not ext:
            continue
        parsed = parse_patch(file.patch)
        if file.content is not None:
            if not parsed.added_lines:
                continue
            added_nums = {line.line for line in parsed.added_lines}
            text = file.content.replace("\r\n", "\n").rstrip("\n")
            hunk = Hunk(
                new_start=1,
                lines=[
                    NewLine(line=i + 1, text=line, added=(i + 1) in added_nums)
                    for i, line in enumerate(text.split("\n"))
                ],
            )
            fragments.append(
                Fragment(
                    file=file,
                    hunk=hunk,
                    indent="",
                    prefix_lines=0,
                    suffix_lines=0,
                    sandbox_file=SandboxFile(name=f"f{file_idx}.{ext}", content=f"{text}\n"),
                )
            )
            continue

        for hunk_idx, hunk in enumerate(parsed.hunks):
            if not any(line.added for line in hunk.lines):
                continue
            indent = _common_indent([line.text for line in hunk.lines])
            body = [line.text[len(indent) :] for line in hunk.lines]
            unmatched_close, unclosed = (0, 0) if ext == "py" else brace_balance("\n".join(body))
            wrapped = ([WRAPPER_OPEN] * unmatched_close) + body + (["}"] * unclosed)
            fragments.append(
                Fragment(
                    file=file,
                    hunk=hunk,
                    indent=indent,
                    prefix_lines=unmatched_close,
                    suffix_lines=unclosed,
                    sandbox_file=SandboxFile(
                        name=f"f{file_idx}_h{hunk_idx}.{ext}",
                        content="\n".join(wrapped) + "\n",
                    ),
                )
            )
    return fragments


def original_text(fragment: Fragment) -> str:
    return hunk_text(fragment.hunk)
