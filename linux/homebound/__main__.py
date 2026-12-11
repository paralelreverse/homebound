"""Entry point.

  homebound                 open the window (starts the backup server in the background)
  homebound --background    start minimised (used for autostart at login)
  homebound serve|pair|status|add-location|...   command line / headless mode
"""

import logging
import os
import sys

from .cli import COMMANDS


def main() -> int:
    logging.basicConfig(level=logging.DEBUG if os.environ.get("HOMEBOUND_DEBUG") else logging.WARNING)
    argv = sys.argv[1:]
    if argv and (argv[0] in COMMANDS or argv[0] in ("-h", "--help", "--version")):
        from .cli import main as cli_main
        return cli_main(argv)
    try:
        from .gui.app import run_gui
    except (ImportError, ValueError) as e:
        print(f"GTK 4 / libadwaita not available ({e}); running headless. "
              "Use 'homebound pair' in another terminal to pair a phone.", file=sys.stderr)
        from .cli import main as cli_main
        return cli_main(["serve"])
    return run_gui([sys.argv[0], *argv])


if __name__ == "__main__":
    sys.exit(main())
