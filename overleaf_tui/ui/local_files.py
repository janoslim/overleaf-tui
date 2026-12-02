"""Files overleaf-tui writes on this machine: the last compiled PDF and backups of unsent text.

Output: ~/.cache/overleaf-tui/<project_id>/output.pdf and
        ~/.cache/overleaf-tui/backups/<project_id>/<time>-<doc_id>-<file name> (mode 600, folders 700).
"""

from __future__ import annotations

import datetime
import os
import posixpath
import subprocess
from pathlib import Path

CACHE_DIR = Path("~/.cache/overleaf-tui").expanduser()
# Backups hold manuscript text: readable by the owner only, like the cookie file.
PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
# Keep backup names far below the usual 255-byte file name limit even for long Korean names.
MAX_NAME_PART_BYTES = 120


def save_pdf(project_id: str, pdf_bytes: bytes) -> Path:
    """Write the compiled PDF to the project's cache folder and return its path."""
    pdf_path = CACHE_DIR / project_id / "output.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(pdf_bytes)
    return pdf_path


def write_backup(project_id: str, doc_id: str, doc_path: str, text: str) -> Path:
    """Save a document's text (as the user last saw it) to a new private file; return its path.

    The name is unique without depending on the path: microsecond time plus the doc id. Only the
    file's own name is kept for readability, cut to MAX_NAME_PART_BYTES at a character boundary.
    """
    backup_folder = CACHE_DIR / "backups" / project_id
    for folder in (backup_folder.parent, backup_folder):
        folder.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    readable_name = posixpath.basename(doc_path).encode("utf-8")[:MAX_NAME_PART_BYTES].decode("utf-8", "ignore")
    backup_path = backup_folder / f"{timestamp}-{doc_id}-{readable_name}"
    # O_EXCL never overwrites another backup; mode 600 is set at creation (a umask can only remove bits).
    descriptor = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
    with os.fdopen(descriptor, "w", encoding="utf-8") as backup_file:
        backup_file.write(text)
    return backup_path


def open_in_viewer(path: Path) -> bool:
    """Open path with xdg-open when a graphical display exists; return False when there is none."""
    if not os.environ.get("DISPLAY"):
        return False
    # Detached child: the TUI neither waits for the viewer nor takes it down when it exits.
    subprocess.Popen(
        ["xdg-open", str(path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return True
