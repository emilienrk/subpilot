"""Which commands need the user's approval. Standard library only: the hook process imports it."""

import re
from typing import Any


def command_in(tool_input: Any) -> str:
    """The shell command of a tool call, whatever the agent names its parameter."""
    if not isinstance(tool_input, dict):
        return ""
    command = next((tool_input[key] for key in ("command", "CommandLine", "cmd") if tool_input.get(key)), "")
    return " ".join(map(str, command)) if isinstance(command, list) else str(command)


def matching_pattern(patterns: list[str], command: str) -> str | None:
    """The first pattern that the command matches. A line continued with a backslash counts as one line."""
    joined = command.replace("\\\n", " ")
    return next((pattern for pattern in patterns if re.search(pattern, joined)), None)
