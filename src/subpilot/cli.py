"""The `subpilot` command."""

import argparse
import asyncio
import logging
import os
import sys

from . import daemon, doctor, setup, uninstall
from .backends import create
from .config import ConfigError, load
from .paths import Paths
from .telegram import TelegramError


def main() -> None:
    parser = argparse.ArgumentParser(prog="subpilot", description="CLI agents as one assistant on Telegram.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("setup", help="ask for the Telegram settings and create the files")
    commands.add_parser("run", help="run the daemon in the foreground")
    commands.add_parser("doctor", help="check the installation")
    commands.add_parser("service", help="run the daemon in the background, with systemd")
    commands.add_parser("uninstall", help="remove subpilot, and your data if you want")
    command = parser.parse_args().command
    paths = Paths.default()
    try:
        sys.exit(_run(command, paths))
    except (ConfigError, TelegramError, daemon.AlreadyRunning) as error:
        sys.exit(f"subpilot: {error}")
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)


def _run(command: str, paths: Paths) -> int:
    if command in ("setup", "run") and os.geteuid() == 0:
        sys.exit("Run subpilot as a normal user, not root.")
    if command == "setup":
        return asyncio.run(setup.setup(paths))
    if command == "service":
        return setup.service(paths)
    if command == "uninstall":
        return uninstall.uninstall(paths)
    if command == "doctor":
        return asyncio.run(_doctor(paths))
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    asyncio.run(daemon.run(paths))
    return 0


async def _doctor(paths: Paths) -> int:
    config = load(paths)
    lines = await doctor.report(config, paths, create(config, paths))
    print("\n".join(lines))
    return 1 if any("✗" in line for line in lines) else 0
