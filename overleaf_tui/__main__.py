"""Command-line entry point: ``overleaf-tui [--server URL] [--cookie-file PATH] [PROJECT_URL_OR_ID]``.

Signs in with the browser session cookie saved in the cookie file, then runs the Textual app: the
project list, or the given project directly. A missing or rejected cookie ends with instructions on
how to copy the browser's Cookie header into the file, and a non-zero exit status.
Run: .venv/bin/python -m overleaf_tui --server http://127.0.0.1:8765 --cookie-file /tmp/cookie
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import Path

import aiohttp

from overleaf_tui.http_api import OverleafHttp, SessionExpired
from overleaf_tui.ui.app import OverleafApp
from overleaf_tui.ui.errors import EXIT_COOKIE_PROBLEM, cookie_help

DEFAULT_SERVER_URL = "https://www.overleaf.com"
DEFAULT_COOKIE_FILE = "~/.config/overleaf-tui/cookie"
# Project ids are MongoDB ObjectIds (24 hex digits), alone or inside a .../project/<id> URL.
PROJECT_ID_PATTERN = re.compile(r"(?<![0-9a-f])[0-9a-f]{24}(?![0-9a-f])")
EXIT_USAGE = 2
EXIT_UNREACHABLE = 1


def parse_arguments(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="overleaf-tui", description="Terminal client for Overleaf.")
    parser.add_argument("--server", default=DEFAULT_SERVER_URL, help=f"Overleaf server URL (default {DEFAULT_SERVER_URL})")
    parser.add_argument(
        "--cookie-file",
        default=DEFAULT_COOKIE_FILE,
        help=f"file holding the browser's Cookie header for the server (default {DEFAULT_COOKIE_FILE})",
    )
    parser.add_argument("project", nargs="?", metavar="PROJECT_URL_OR_ID", help="open this project directly")
    return parser.parse_args(argv)


def project_id_from_argument(project_argument: str) -> str | None:
    """Return the project id in a project URL or a bare id, or None when there is none."""
    match = PROJECT_ID_PATTERN.search(project_argument)
    if match is None:
        return None
    return match.group(0)


async def run(server_url: str, cookie_file: Path, project_id: str | None) -> int:
    """Sign in, run the app until it exits, and return the process exit status."""
    if not cookie_file.exists():
        print(f"Cookie file not found: {cookie_file}\n\n{cookie_help(server_url, cookie_file)}", file=sys.stderr)
        return EXIT_COOKIE_PROBLEM
    try:
        http = await OverleafHttp.open(server_url, cookie_file)
    except (SessionExpired, ValueError) as error:
        # ValueError: the file is empty or is not a "name=value; ..." Cookie header.
        print(f"{error}\n\n{cookie_help(server_url, cookie_file)}", file=sys.stderr)
        return EXIT_COOKIE_PROBLEM
    except (aiohttp.ClientError, OSError) as error:
        print(f"Cannot reach {server_url}: {error}", file=sys.stderr)
        return EXIT_UNREACHABLE

    app = OverleafApp(http, project_id)
    try:
        await app.run_async()
    finally:
        await http.close()
    return app.return_code or 0


def main() -> None:
    arguments = parse_arguments(sys.argv[1:])
    project_id = None
    if arguments.project is not None:
        project_id = project_id_from_argument(arguments.project)
        if project_id is None:
            print(f"Not an Overleaf project URL or id: {arguments.project}", file=sys.stderr)
            sys.exit(EXIT_USAGE)
    cookie_file = Path(arguments.cookie_file).expanduser()
    sys.exit(asyncio.run(run(arguments.server.rstrip("/"), cookie_file, project_id)))


if __name__ == "__main__":
    main()
