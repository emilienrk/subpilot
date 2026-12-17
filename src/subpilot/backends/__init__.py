"""The supported agents."""

from ..config import Config
from ..paths import Paths
from .agy import Agy
from .base import Backend
from .claude import Claude
from .codex import Codex
from .opencode import OpenCode

__all__ = ["ALL", "Agy", "Backend", "create"]

ALL: tuple[type[Backend], ...] = (Claude, Agy, OpenCode, Codex)


def create(config: Config, paths: Paths) -> dict[str, Backend]:
    """The enabled agents, by name."""
    return {kind.name: kind(config, paths) for kind in ALL if config.backends[kind.name].enabled}
