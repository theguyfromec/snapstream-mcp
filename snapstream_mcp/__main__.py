"""Entry point: `python -m snapstream_mcp` runs the MCP server over stdio; with a subcommand
(setup, check, register, unregister, uninstall) it runs that instead. See cli.py."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
