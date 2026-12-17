"""Small file helpers: atomic writes and JSON documents."""

import json
import os
from pathlib import Path
from typing import Any


def write_atomic(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w", encoding="utf-8") as file:
        file.write(text)
    tmp.replace(path)


def write_if_changed(path: Path, text: str, mode: int = 0o644) -> None:
    if read_text(path) != text or path.stat().st_mode & 0o777 != mode:
        write_atomic(path, text, mode)


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def read_json(path: Path, default: Any) -> Any:
    """The JSON document at path, or default when the file is missing. A corrupt file is kept aside."""
    text = read_text(path)
    if text is None:
        return default
    try:
        return json.loads(text)
    except ValueError:
        path.replace(path.with_name(f"{path.name}.corrupt"))
        return default


def write_json(path: Path, data: Any) -> None:
    write_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", 0o600)
