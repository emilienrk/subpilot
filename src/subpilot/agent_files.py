"""Generated files that give each CLI the shared skills, and the MCP servers, in its own format."""

import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from .config import Config, McpServer
from .files import write_if_changed
from .paths import Paths

# Longer than the 10 minutes left to the user to answer a question.
ANSWER_TIMEOUT_S = 660
PRIVATE = 0o600  # the MCP servers' settings may hold secrets
TOOL_NAMES = ("task", "telegram_send", "ask_user")


def claude_settings(paths: Paths) -> Path:
    return paths.workspace / ".claude" / "subpilot-settings.json"


def claude_mcp_config(paths: Paths) -> Path:
    return paths.workspace / ".claude" / "subpilot-mcp.json"


def write(paths: Paths, config: Config) -> None:
    for directory in (".agents", ".claude"):
        _link_skills(paths.workspace / directory / "skills")
    _write_claude(paths, config)
    _write_agy(paths, config)
    _write_opencode(paths, config)
    _write_codex(paths, config)


def _link_skills(link: Path) -> None:
    link.parent.mkdir(exist_ok=True)
    if not link.is_symlink():
        link.symlink_to(Path("..") / "skills", target_is_directory=True)


def _servers(paths: Paths, config: Config, agent: str) -> dict[str, McpServer]:
    own = McpServer(command=sys.executable, args=["-I", "-m", "subpilot.mcp_server", agent, str(paths.home)])
    shared = {name: replace(server) for name, server in config.mcp_servers.items()
              if server.agents is None or agent in server.agents}
    return {"subpilot": own, **shared}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    write_if_changed(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", PRIVATE)


def _write_claude(paths: Paths, config: Config) -> None:
    servers: dict[str, Any] = {}
    for name, server in _servers(paths, config, "claude").items():
        servers[name] = ({"type": "http", "url": server.url, "headers": server.headers} if server.url else
                         {"command": server.command, "args": server.args, "env": server.env})
    # Without alwaysLoad, Claude has to search for our tools before it can call them.
    servers["subpilot"] |= {"timeout": ANSWER_TIMEOUT_S * 1000, "alwaysLoad": True}
    _write_json(claude_mcp_config(paths), {"mcpServers": servers})
    _write_json(claude_settings(paths), {"attribution": {"commit": "", "pr": ""}})


def _write_agy(paths: Paths, config: Config) -> None:
    servers: dict[str, Any] = {}
    for name, server in _servers(paths, config, "agy").items():
        servers[name] = ({"serverUrl": server.url, "headers": server.headers} if server.url else
                         {"command": server.command, "args": server.args, "env": server.env})
    servers["subpilot"] |= {"timeoutSeconds": ANSWER_TIMEOUT_S, "tools": {tool: {"eager": True} for tool in TOOL_NAMES}}
    _write_json(paths.workspace / ".agents" / "mcp_config.json", {"mcpServers": servers})


def _write_opencode(paths: Paths, config: Config) -> None:
    servers: dict[str, Any] = {}
    for name, server in _servers(paths, config, "opencode").items():
        servers[name] = ({"type": "remote", "url": server.url, "headers": server.headers} if server.url else
                         {"type": "local", "command": [server.command, *server.args], "environment": server.env})
    # codemode: false makes our tools direct calls instead of code to write for the `execute` tool.
    servers["subpilot"] |= {"codemode": False, "timeout": {"execution": ANSWER_TIMEOUT_S * 1000}}
    _write_json(paths.workspace / ".opencode" / "opencode.json", {
        "$schema": "https://opencode.ai/config.json", "update": "disable", "share": "disabled", "automations": False,
        "mcp": {"servers": servers}})


def _write_codex(paths: Paths, config: Config) -> None:
    lines = []
    for name, server in _servers(paths, config, "codex").items():
        lines.append(f"[mcp_servers.{name}]")
        if server.url:
            lines += [f"url = {_toml(server.url)}", f"http_headers = {_toml(server.headers)}"]
        else:
            lines += [f"command = {_toml(server.command)}", f"args = {_toml(server.args)}"]
            lines.append(f"env = {_toml(server.env)}")
        if name == "subpilot":
            # codex starts MCP servers with a minimal environment: the run's id has to be let through.
            lines += [f"tool_timeout_sec = {ANSWER_TIMEOUT_S}", 'env_vars = ["SUBPILOT_RUN"]']
        lines.append("")
    write_if_changed(paths.workspace / ".codex" / "config.toml", "\n".join(lines), PRIVATE)


def _toml(value: Any) -> str:
    """A string, a list or a flat table as inline TOML. JSON strings are valid TOML strings."""
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_toml(key)} = {_toml(item)}" for key, item in value.items()) + " }"
    return json.dumps(value, ensure_ascii=False)
