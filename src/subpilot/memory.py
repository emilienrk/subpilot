"""Validate quoted memory changes and undo individual entries."""

import json
from dataclasses import dataclass
from pathlib import Path

from .files import write_atomic
from .workspace import MEMORY_LIMITS


@dataclass
class Change:
    date: str
    file: str
    before: str
    after: str
    quotes: str
    position: int


def contents(workspace: Path) -> dict[str, str]:
    return {name: (workspace / name).read_text(encoding="utf-8") for name in ("USER.md", "MEMORY.md")}


def proposals(answer: str) -> list[object]:
    """The array of changes in an agent's answer, which may be fenced or surrounded by text."""
    found: list[list[object]] = []
    position = 0
    while (start := answer.find("[", position)) >= 0:
        try:
            array, position = json.JSONDecoder().raw_decode(answer, start)
        except ValueError:
            position = start + 1
            continue
        if all(isinstance(item, dict) for item in array):
            found.append(array)
    changes = [array for array in found if array]
    if not found or len(changes) > 1:
        raise ValueError(f"{len(changes)} arrays of changes in the answer: {answer[:200]!r}")
    return changes[0] if changes else []


def _quotes(evidence: object, messages: dict[str, str]) -> str:
    if not isinstance(evidence, list):
        return ""
    quotes = []
    for source in evidence:
        if not isinstance(source, dict) or set(source) != {"id", "quote"}:
            return ""
        quote = source["quote"]
        if not isinstance(quote, str) or not quote.strip() or quote not in messages.get(str(source["id"]), ""):
            return ""
        quotes.append(f"“{quote}”")
    return "\n".join(quotes)


def apply(workspace: Path, proposed: list[object], messages: dict[str, str], date: str,
          original: dict[str, str]) -> list[Change]:
    files = contents(workspace)
    changes = []
    for item in proposed[:2]:
        if not isinstance(item, dict) or set(item) != {"file", "before", "after", "evidence"}:
            continue
        name, before, after = item["file"], item["before"], item["after"]
        if not isinstance(name, str) or name not in files or not isinstance(before, str) or not isinstance(after, str):
            continue
        quotes = _quotes(item["evidence"], messages)
        if not quotes or before == after or (after and (not after.strip() or after.splitlines() != [after])):
            continue
        text = files[name]
        lines = text.splitlines()
        if before and (lines.count(before) != 1 or text.count(before) != 1 or original[name].count(before) != 1):
            continue
        if after and after in lines:
            continue
        position = lines.index(before) if before else len(lines)
        lines[position:position + bool(before)] = [after] if after else []
        updated = "\n".join(lines) + ("\n" if lines else "")
        if len(updated) > MEMORY_LIMITS[name]:
            continue
        write_atomic(workspace / name, updated)
        files[name] = updated
        changes.append(Change(date, name, before, after, quotes, position))
    return changes


def undo(workspace: Path, change: Change) -> bool:
    lines = contents(workspace)[change.file].splitlines()
    if change.after and lines.count(change.after) != 1:
        return False
    if change.before and change.before in lines:
        return False
    index = lines.index(change.after) if change.after else min(change.position, len(lines))
    lines[index:index + bool(change.after)] = [change.before] if change.before else []
    updated = "\n".join(lines) + ("\n" if lines else "")
    if len(updated) > MEMORY_LIMITS[change.file]:
        return False
    write_atomic(workspace / change.file, updated)
    return True
