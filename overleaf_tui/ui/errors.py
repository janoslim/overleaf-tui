"""How failures reach the user: an expired cookie ends the app with instructions, other expected failures
(network, HTTP status, missing local file) become notifications, anything else crashes loudly.

Input : Worker.StateChanged events of screens whose workers run with ``exit_on_error=False``.
Output: ``app.exit`` with a message, or ``app.notify``.
"""

from __future__ import annotations

from pathlib import Path

import aiohttp
from rich.text import Text
from textual.app import App
from textual.worker import Worker, WorkerState

from overleaf_tui.http_api import SessionExpired

# Process exit status when the cookie file is missing, malformed or no longer accepted.
EXIT_COOKIE_PROBLEM = 2
# Failures a user can act on (retry, fix a name or a path); everything else is a bug and must crash.
USER_VISIBLE_ERRORS = (aiohttp.ClientError, OSError)


def cookie_help(server_url: str, cookie_file: Path) -> str:
    """Explain how to put the browser's Overleaf session cookie into cookie_file (mode 600)."""
    return (
        "overleaf-tui signs in with the session cookie of your web browser.\n"
        f"1. Log in to {server_url} in a browser and open the project list.\n"
        "2. Open the developer tools (F12), Network tab, and reload the page.\n"
        '3. Click the request for "/project" and copy the value of its "Cookie" request header\n'
        "   (it contains overleaf_session2=...).\n"
        "4. Save that value as one line in the cookie file and make it private:\n"
        f"     mkdir -p {cookie_file.parent}\n"
        f"     cat > {cookie_file}      # paste the value, press Enter, then Ctrl-D\n"
        f"     chmod 600 {cookie_file}\n"
    )


def handle_worker_failure(app: App, event: Worker.StateChanged) -> None:
    """React to a failed worker: exit on an expired session, notify on expected errors, re-raise bugs."""
    if event.state != WorkerState.ERROR:
        return
    error = event.worker.error
    if isinstance(error, SessionExpired):
        message = f"{error}\n\n{cookie_help(app.http.base_url, app.http.cookie_file)}"
        app.exit(return_code=EXIT_COOKIE_PROBLEM, message=Text(message))
        return
    if isinstance(error, USER_VISIBLE_ERRORS):
        app.notify(f"{event.worker.name} failed: {error}", severity="error", markup=False, timeout=8)
        return
    raise error
