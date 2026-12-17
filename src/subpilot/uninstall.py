"""`subpilot uninstall`: removes the service, the command and the code, and the user's data only when asked to."""

import shutil
import subprocess
import sys
from pathlib import Path

from .daemon import Lock
from .paths import Paths
from .setup import unit_path
from .updates import SERVICE

_CHOICE = """\
This stops subpilot, and removes its service, its command and its code.
Your data is in {home}: settings, secrets, tasks, conversations, memory, and the files in workspace/.

  1. Keep my data, to install subpilot again later
  2. Delete everything
"""


def uninstall(paths: Paths) -> int:
    """Ask what to remove, then remove it. Returns the exit code."""
    print(_CHOICE.format(home=paths.home))
    choice = input("1 or 2, or Enter to cancel: ").strip()
    confirmed = choice == "1" or (choice == "2" and input("Type yes to delete your data for ever: ").strip() == "yes")
    if not confirmed:
        print("Nothing was removed.")
        return 1
    unit = unit_path()
    if unit.exists():
        subprocess.run(["systemctl", "--user", "disable", "--now", SERVICE], check=False)
    if paths.home.is_dir():
        with Lock(paths.lock):  # raises AlreadyRunning when the daemon did not stop
            pass
    if unit.exists():
        unit.unlink()
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)

    command, code = Path.home() / ".local/bin/subpilot", paths.home / "app"
    if command.is_symlink() and command.resolve().is_relative_to(code):
        command.unlink()
    # Only what subpilot made: SUBPILOT_HOME may be a folder that holds other things.
    for path in (*(paths.data if choice == "2" else (paths.socket, paths.lock)), code):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    if choice == "2" and paths.home.is_dir() and not any(paths.home.iterdir()):
        paths.home.rmdir()

    print("✓ subpilot is removed." + (f" Your data is still in {paths.home}." if choice == "1" else ""))
    if not Path(sys.prefix).is_relative_to(code):
        print(f"  This copy of the code stays: {sys.prefix}")
    print("  The agents and their logins stay too. To delete the bot, ask @BotFather.")
    return 0
