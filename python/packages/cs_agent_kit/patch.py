from __future__ import annotations

import re
from dataclasses import dataclass

HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class NewLine:
    line: int
    text: str
    added: bool


@dataclass(frozen=True)
class Hunk:
    new_start: int
    lines: list[NewLine]


@dataclass(frozen=True)
class ParsedPatch:
    hunks: list[Hunk]
    added_lines: list[NewLine]


def parse_patch(patch: str) -> ParsedPatch:
    """Parses a unified diff into hunks and added new-file lines."""
    hunks: list[Hunk] = []
    current: Hunk | None = None
    next_line = 0

    rows = patch.split("\n")
    last_idx = len(rows) - 1
    for index, raw in enumerate(rows):
        text = raw[:-1] if raw.endswith("\r") else raw
        header = HUNK_HEADER.match(text)
        if header:
            next_line = int(header.group(1))
            current = Hunk(new_start=next_line, lines=[])
            hunks.append(current)
            continue
        if current is None:
            continue
        if text.startswith("+"):
            current.lines.append(NewLine(line=next_line, text=text[1:], added=True))
            next_line += 1
        elif text.startswith(" "):
            current.lines.append(NewLine(line=next_line, text=text[1:], added=False))
            next_line += 1
        elif text == "" and index < last_idx:
            current.lines.append(NewLine(line=next_line, text="", added=False))
            next_line += 1

    added = [line for hunk in hunks for line in hunk.lines if line.added]
    return ParsedPatch(hunks=hunks, added_lines=added)


def hunk_text(hunk: Hunk) -> str:
    return "\n".join(line.text for line in hunk.lines)
