"""Settings: config.yaml and .env, validated against the dataclasses below. Unknown keys are errors."""

import os
import re
import types
import typing
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml

from . import cron
from .files import read_text
from .paths import Paths

BACKENDS = ("claude", "agy", "opencode", "codex")
EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
MCP_NAME = re.compile(r"[A-Za-z0-9_-]+")

DEFAULT_APPROVAL_PATTERNS = [
    r"(?<![\w.-])rm\b[^;&|\n]*?\s(?:-[a-zA-Z]*[rR]|--recursive\b)",
    r"(?<![\w.-])find\b[^;|\n]*\s-delete\b",
    r"(?<![\w.-])(?:sudo|doas|pkexec)\b",
    r"(?<![\w.-])(?:mkfs[\w.]*|fdisk|sfdisk|sgdisk|parted|wipefs|shred)\b",
    r"(?<![\w.-])dd\b[^;&|\n]*\bof=",
    r"(?<![\w.-])(?:shutdown|reboot|poweroff|halt)\b",
    r"(?<![\w.-])systemctl\b[^;&|\n]*\b(?:poweroff|reboot|halt|suspend|hibernate)\b",
    r"(?<![\w.-])git\b[^;&|\n]*\bpush\b[^;&|\n]*\s(?:--force\S*|--mirror|--delete|-[a-zA-Z]*[fd][a-zA-Z]*|\+\S+)",
    r"(?<![\w.-])git\b[^;&|\n]*\breset\b[^;&|\n]*--hard\b",
    r"(?<![\w.-])git\b[^;&|\n]*\bclean\b[^;&|\n]*\s-[a-zA-Z]*f",
    r"(?<![\w.-])systemctl\b[^;&|\n]*\s(?:stop|restart|disable|mask)\b",
    r"(?<![\w.-])chmod\b[^;&|\n]*\s(?:0?[0-7]?[0-7][0-7][2367]|[ao]*[ao]\+[rx]*w\S*)\s",  # writable by everyone
    r"(?<![\w.-])chown\b[^;&|\n]*\s(?:-[a-zA-Z]*R|--recursive)",
    r"(?<![\w.-])(?:pkill|killall)\b[^;&|\n]*\s-(?:9|KILL|SIGKILL)\b|(?<![\w.-])kill\b[^;&|\n]*\s-1(?:\s|$)",
    r">\s*/(?:etc|boot|dev/(?:sd|nvme|vd|xvd|mmcblk))|(?<![\w.-])tee\b[^;&|\n]*\s/(?:etc|boot)/",
    r"\b(?:curl|wget)\b[^\n]*\|\s*(?:\w+\s+)?(?:ba|z|da)?sh\b|(?<![\w.-])(?:ba|z)?sh\s+<\(\s*(?:curl|wget)\b",
    r"(?i)\b(?:drop\s+(?:table|database|schema)|truncate\s+table)\b|\bdelete\s+from\s+[\w.\"`]+\s*(?:;|[\"']|$)",
    r":\(\)\s*\{",  # fork bomb
    r"(?<![\w.-])(?:npm|pnpm|yarn|bun|uv|poetry|cargo|hatch|flit)\b[^;&|\n]*\spublish\b",
    r"(?<![\w.-])(?:twine\s+upload|gem\s+push|docker\s+push|gh\s+release\s+create)\b",
    r"(?<![\w.-])(?:vercel|netlify|wrangler|fly|flyctl|firebase|serverless|sls|cdk|eb)\b[^;&|\n]*\s(?:deploy|publish|destroy|--prod)\b",
    r"(?<![\w.-])(?:kubectl|helm|terraform|tofu|pulumi)\b[^;&|\n]*\b(?:apply|delete|destroy|install|upgrade|uninstall|up)\b",
]


class ConfigError(Exception):
    """A setting is missing or wrong; the message says which one."""


@dataclass
class BackendConfig:
    enabled: bool = True
    path: str | None = None
    model: str | None = None
    extra_args: list[str] = field(default_factory=list)


@dataclass
class VoiceConfig:
    replies: Literal["off", "mirror", "always"] = "off"
    name: str = "en-US-AriaNeural"
    stt_model: str = "small"


@dataclass
class McpServer:
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    agents: list[str] | None = None


@dataclass
class ApprovalsConfig:
    enabled: bool = True
    patterns: list[str] = field(default_factory=lambda: list(DEFAULT_APPROVAL_PATTERNS))
    extra_patterns: list[str] = field(default_factory=list)


@dataclass
class WebhookRoute:
    prompt: str = ""
    backend: str | None = None


@dataclass
class WebhookConfig:
    enabled: bool = False
    port: int = 8765
    routes: dict[str, WebhookRoute] = field(default_factory=dict)


@dataclass
class MemoryReviewConfig:
    enabled: bool = True
    schedule: str = "0 20 * * 0"


@dataclass
class UpdatesConfig:
    enabled: bool = True
    schedule: str = "0 4 * * *"


@dataclass
class Config:
    default_backend: str = "claude"
    backends: dict[str, BackendConfig] = field(default_factory=dict)
    effort: str | None = None
    timezone: str | None = None
    projects_dir: str = "~/projects"
    turn_timeout_minutes: int = 60
    verbose: bool = False
    footer: bool = True
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    mcp_servers: dict[str, McpServer] = field(default_factory=dict)
    approvals: ApprovalsConfig = field(default_factory=ApprovalsConfig)
    webhook: WebhookConfig = field(default_factory=WebhookConfig)
    memory_review: MemoryReviewConfig = field(default_factory=MemoryReviewConfig)
    updates: UpdatesConfig = field(default_factory=UpdatesConfig)
    env_passthrough: list[str] = field(default_factory=list)

    secrets: dict[str, str] = field(default_factory=dict, metadata={"internal": True}, repr=False)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone or "UTC")

    @property
    def projects(self) -> Path:
        return Path(self.projects_dir).expanduser()

    @property
    def token(self) -> str:
        return self.secrets.get("TELEGRAM_BOT_TOKEN", "")

    @property
    def user_id(self) -> int:
        return int(self.secrets.get("TELEGRAM_ALLOWED_USER_ID", "0"))

    @property
    def webhook_secret(self) -> str:
        return self.secrets.get("WEBHOOK_SECRET", "")

    @property
    def enabled_backends(self) -> list[str]:
        return [name for name in BACKENDS if self.backends[name].enabled]

    @property
    def approval_patterns(self) -> list[str]:
        return [*self.approvals.patterns, *self.approvals.extra_patterns]


def load(paths: Paths) -> Config:
    """The validated settings. Raises ConfigError."""
    secrets = load_env(paths.env)
    try:
        raw = yaml.safe_load(read_text(paths.config) or "") or {}
    except yaml.YAMLError as error:
        raise ConfigError(f"config.yaml is not valid YAML: {error}") from error
    config: Config = _build(Config, raw, "")
    config.secrets = secrets
    config.timezone = config.timezone or _system_timezone()
    for name in BACKENDS:
        config.backends.setdefault(name, BackendConfig())
    _validate(config)
    for name, server in config.mcp_servers.items():
        _expand_server(server, secrets, f"mcp_servers.{name}")
    return config


def require_telegram(config: Config) -> None:
    if not config.token:
        raise ConfigError("TELEGRAM_BOT_TOKEN is missing from .env: run `subpilot setup`")
    if not re.fullmatch(r"[1-9]\d*", config.secrets.get("TELEGRAM_ALLOWED_USER_ID", "")):
        raise ConfigError("TELEGRAM_ALLOWED_USER_ID is missing from .env or is not a number: run `subpilot setup`")


def load_env(path: Path) -> dict[str, str]:
    values = {}
    for line in (read_text(path) or "").splitlines():
        key, separator, value = line.strip().removeprefix("export ").partition("=")
        if separator and not key.startswith("#"):
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key.strip()] = value
    return values


def _build(kind: Any, raw: Any, where: str) -> Any:
    """Turn parsed YAML into the annotated type, naming the faulty key in errors."""
    origin, args = typing.get_origin(kind), typing.get_args(kind)
    if origin is types.UnionType:
        return None if raw is None else _build(args[0], raw, where)
    if origin is Literal:
        # YAML reads a bare `off` as False.
        raw = "off" if raw is False and "off" in args else raw
        if raw not in args:
            raise ConfigError(f"{where}: expected one of {', '.join(args)}, got {raw!r}")
        return raw
    if origin is list:
        if not isinstance(raw, list):
            raise ConfigError(f"{where}: expected a list, got {raw!r}")
        return [_build(args[0], item, f"{where}[{index}]") for index, item in enumerate(raw)]
    if origin is dict:
        if not isinstance(raw, dict):
            raise ConfigError(f"{where}: expected a mapping, got {raw!r}")
        return {str(key): _build(args[1], value, f"{where}.{key}") for key, value in raw.items()}
    if is_dataclass(kind):
        return _build_dataclass(kind, raw, where)
    if kind is str and isinstance(raw, int | float) and not isinstance(raw, bool):
        return str(raw)
    if not isinstance(raw, kind) or (kind is int and isinstance(raw, bool)):
        raise ConfigError(f"{where}: expected {kind.__name__}, got {raw!r}")
    return raw


def _build_dataclass(kind: Any, raw: Any, where: str) -> Any:
    raw = {} if raw is None else raw
    if not isinstance(raw, dict):
        raise ConfigError(f"{where or 'config.yaml'}: expected a mapping, got {raw!r}")
    hints = typing.get_type_hints(kind)
    known = {f.name for f in fields(kind) if not f.metadata.get("internal")}
    prefix = f"{where}." if where else ""
    for key in raw:
        if key not in known:
            raise ConfigError(f"unknown key {prefix}{key} (known: {', '.join(sorted(known))})")
    # A key left empty in YAML means "use the default".
    values = {key: _build(hints[key], value, f"{prefix}{key}") for key, value in raw.items() if value is not None}
    try:
        return kind(**values)
    except TypeError as error:
        raise ConfigError(f"{where}: {error}".replace(f"{kind.__name__}.__init__()", "").strip()) from error


def _validate(config: Config) -> None:
    for name in config.backends:
        _check_backend(name, "backends")
    if not config.enabled_backends:
        raise ConfigError("backends: every agent is disabled")
    _check_backend(config.default_backend, "default_backend")
    if not config.backends[config.default_backend].enabled:
        raise ConfigError(f"default_backend: {config.default_backend} is disabled")
    if config.effort is not None and config.effort not in EFFORTS:
        raise ConfigError(f"effort: expected one of {', '.join(EFFORTS)}, got {config.effort!r}")
    try:
        ZoneInfo(config.timezone or "")
    except (KeyError, OSError, ValueError) as error:
        raise ConfigError(f"timezone: unknown time zone {config.timezone!r}") from error
    if config.turn_timeout_minutes < 1:
        raise ConfigError("turn_timeout_minutes: must be at least 1")
    for name, server in config.mcp_servers.items():
        _check_mcp_server(name, server)
    for pattern in config.approval_patterns:
        try:
            re.compile(pattern)
        except re.error as error:
            raise ConfigError(f"approvals: invalid pattern {pattern!r}: {error}") from error
    for name, route in config.webhook.routes.items():
        _check_backend(route.backend, f"webhook.routes.{name}.backend")
    if config.webhook.enabled and len(config.webhook_secret) < 16:
        raise ConfigError("webhook: set WEBHOOK_SECRET in .env (16 characters at least)")
    for where, schedule in (("memory_review", config.memory_review.schedule), ("updates", config.updates.schedule)):
        try:
            cron.parse(schedule)
        except ValueError as error:
            raise ConfigError(f"{where}.schedule: {error}") from error


def _check_backend(name: str | None, where: str) -> None:
    if name is not None and name not in BACKENDS:
        raise ConfigError(f"{where}: unknown agent {name!r} (known: {', '.join(BACKENDS)})")


def _check_mcp_server(name: str, server: McpServer) -> None:
    where = f"mcp_servers.{name}"
    if name == "subpilot" or not MCP_NAME.fullmatch(name):
        raise ConfigError(f"{where}: this name is reserved or has characters other than letters, digits, _ and -")
    if (server.command is None) == (server.url is None):
        raise ConfigError(f"{where}: set either command or url")
    for agent in server.agents or ():
        _check_backend(agent, f"{where}.agents")


def _expand_server(server: McpServer, secrets: dict[str, str], where: str) -> None:
    def expand(text: str) -> str:
        def value(match: re.Match[str]) -> str:
            if match[1] not in secrets:
                raise ConfigError(f"{where}: ${{{match[1]}}} is not set in .env")
            return secrets[match[1]]
        return re.sub(r"\$\{(\w+)\}", value, text)

    server.command = expand(server.command) if server.command else None
    server.url = expand(server.url) if server.url else None
    server.args = [expand(arg) for arg in server.args]
    server.env = {key: expand(value) for key, value in server.env.items()}
    server.headers = {key: expand(value) for key, value in server.headers.items()}


def _system_timezone() -> str:
    for candidate in (os.environ.get("TZ", ""), _localtime_link()):
        try:
            ZoneInfo(candidate)
        except (KeyError, OSError, ValueError):
            continue
        return candidate
    return "UTC"


def _localtime_link() -> str:
    return str(Path("/etc/localtime").resolve()).rpartition("zoneinfo/")[2]
