"""`subpilot setup`: asks for the Telegram settings and creates the files; `subpilot service`: the systemd service."""

import getpass
import os
import re
import subprocess
import sys
from pathlib import Path

from .backends import Backend, create
from .config import load, load_env
from .files import write_atomic
from .paths import Paths
from .telegram import Telegram, TelegramError
from .updates import SERVICE
from .workspace import Workspace

_CONFIG = """\
# subpilot settings. Every key is optional: config.example.yaml lists them all.
# default_backend: claude    # claude, agy, opencode or codex
# timezone: Europe/Paris
"""

_UNIT = """\
[Unit]
Description=subpilot
After=network-online.target

[Service]
ExecStart="{python}" -m subpilot run
Environment="PATH={path}"
Environment="SUBPILOT_HOME={home}"
Restart=always
RestartSec=5
# An agent's command that takes too much memory must not stop everything.
OOMPolicy=continue
# Let a stopping turn end its agent.
TimeoutStopSec=20

[Install]
WantedBy=default.target
"""


async def setup(paths: Paths) -> int:
    """Returns the exit code."""
    print(f"subpilot keeps its files in {paths.home}\n")
    paths.home.mkdir(parents=True, exist_ok=True)
    paths.home.chmod(0o700)
    secrets = load_env(paths.env)
    if not _ask_secrets(secrets):
        return 1
    write_atomic(paths.env, "".join(f"{key}={value}\n" for key, value in secrets.items()), 0o600)
    config = load(paths)
    backends = create(config, paths)
    Workspace(paths, config).prepare()
    reachable = await _greet(config.token, config.user_id)
    usable = await _install_agents(list(backends.values()))
    if not paths.config.exists():
        default = _choose_default(usable)
        write_atomic(paths.config, _CONFIG + (f"default_backend: {default}\n" if default else ""))
    print("\nNext: `subpilot run` to try it, then `subpilot service` to keep it running." if reachable else
          "\nRun `subpilot setup` again once Telegram works.")
    return 0 if reachable else 1


async def _install_agents(agents: list[Backend]) -> dict[Backend, str]:
    """Show the agents, and offer to install the missing ones. The usable ones, with their login problem or ""."""
    while True:
        print("\nAgents:")
        usable, missing = {}, {}
        for number, agent in enumerate(agents, 1):
            if problem := await agent.version_problem():
                missing[str(number)] = agent
            else:
                problem = usable[agent] = await agent.login_problem()
            print(f"  {number}. {agent.label}: {problem or 'ready'}")
        if not missing or not sys.stdin.isatty():
            return usable
        chosen = input(f"\nInstall some now? Numbers among {' '.join(missing)}, or Enter to go on: ").split()
        if not chosen:
            return usable
        for agent in (missing[number] for number in chosen if number in missing):
            print(f"\n→ Installing {agent.label}")
            script = f"set -o pipefail; curl -fsSL {agent.installer} | CODEX_NON_INTERACTIVE=1 bash"
            if subprocess.run(["bash", "-c", script], stdin=subprocess.DEVNULL, check=False).returncode:
                print(f"✗ {agent.label} was not installed")


def _choose_default(usable: dict[Backend, str]) -> str:
    """The agent that answers at first. Proposes one that is signed in."""
    if not usable:
        return ""
    proposed = next((agent for agent, problem in usable.items() if not problem), next(iter(usable)))
    if len(usable) == 1 or not sys.stdin.isatty():
        return proposed.name
    names = [agent.name for agent in usable]
    question = f"\nWhich agent answers first? {', '.join(names)} [{proposed.name}]: "
    while (answer := input(question).strip() or proposed.name) not in names:
        pass
    return answer


def _ask_secrets(secrets: dict[str, str]) -> bool:
    """Complete the token and the user id, from the environment or the terminal. False when one is unusable."""
    given = {name: os.environ.get(name, "").strip() for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USER_ID")}
    token, user_id = given.values() if all(given.values()) else _ask(secrets)
    if not re.fullmatch(r"\d+:[\w-]+", token):
        print("✗ This is not a bot token: it looks like 123456:ABC-DEF…", file=sys.stderr)
        return False
    if not re.fullmatch(r"[1-9]\d*", user_id):
        print("✗ The user id must be a number.", file=sys.stderr)
        return False
    secrets |= {"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_ALLOWED_USER_ID": user_id}
    return True


def _ask(secrets: dict[str, str]) -> tuple[str, str]:
    print("Create a bot with @BotFather, and get your own numeric id from @userinfobot.")
    keep = " (empty: keep the current one)" if secrets.get("TELEGRAM_BOT_TOKEN") else ""
    token = _read_hidden(f"Bot token{keep}: ") or secrets.get("TELEGRAM_BOT_TOKEN", "")
    keep = f" (empty: keep {secrets['TELEGRAM_ALLOWED_USER_ID']})" if secrets.get("TELEGRAM_ALLOWED_USER_ID") else ""
    return token, input(f"Your Telegram user id{keep}: ").strip() or secrets.get("TELEGRAM_ALLOWED_USER_ID", "")


def _read_hidden(question: str) -> str:
    return (getpass.getpass(question) if sys.stdin.isatty() else input(question)).strip()


async def _greet(token: str, user_id: int) -> bool:
    """Check the token, and that the bot may write to the user."""
    telegram = Telegram(token, user_id)
    hint = "Check the token."
    try:
        me = await telegram.call("getMe", attempts=1)
        print(f"✓ The bot is @{me['username']}")
        hint = f"Open https://t.me/{me['username']} and press Start, and check your user id."
        await telegram.send(0, "👋 subpilot is set up.")
        print("✓ It sent you a message")
        return True
    except TelegramError as error:
        print(f"✗ {error}\n  {hint}")
        return False
    finally:
        await telegram.close()


def unit_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / SERVICE


def service(paths: Paths) -> int:
    """Write the user unit and start it, now and at every boot. Returns the exit code."""
    unit = _UNIT.format(python=_unit_value(sys.executable), home=_unit_value(str(paths.home)),
                        path=_unit_value(os.environ.get("PATH", "")))
    write_atomic(unit_path(), unit)
    print(f"✓ Wrote {unit_path()}. It holds your current PATH, so that the agents are found.")
    for command in (["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", SERVICE],
                    ["systemctl", "--user", "restart", SERVICE], ["loginctl", "enable-linger"]):
        if not _succeeds(command):
            print(f"✗ This failed, run it yourself: {' '.join(command)}", file=sys.stderr)
            return 1
    print(f"✓ subpilot runs, and starts with the machine.\n  Logs: journalctl --user -u {SERVICE} -f")
    return 0


def _succeeds(command: list[str]) -> bool:
    try:
        return subprocess.run(command, check=False).returncode == 0
    except OSError:
        return False


def _unit_value(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
