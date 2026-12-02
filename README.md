# overleaf-tui

A terminal client for [overleaf.com](https://www.overleaf.com) built with [Textual](https://textual.textualize.io/).
It edits documents through the same real-time protocol as the Overleaf web editor, so you can type in the terminal
while co-authors edit the same file in their browsers, and both sides end up with the same text.

Not affiliated with Overleaf. The real-time protocol is not a public API and may change; `scripts/live_check.py`
tells whether the client still works against the live server.

## Features

- Project list (archived and trashed projects hidden, `ctrl+t` shows them), type-to-filter.
- File tree with live updates when collaborators add, rename, move or delete files.
- Real-time collaborative editing (ShareJS operational transformation, the algorithm the web editor uses), automatic
  reconnect that re-sends unacknowledged edits exactly once, undo/redo of your own edits only.
- Collaborators: who is online, which file and line they are on, their cursors highlighted in the editor.
- Compile: status, parsed LaTeX errors and warnings (Enter jumps to the file and line), PDF saved to
  `~/.cache/overleaf-tui/<project_id>/output.pdf` and opened with `ctrl+o`.
- File operations: new document, new folder, upload, rename, move, delete.
- Review panel (read-only): comments with their thread messages and tracked changes of the open document.

Not supported yet: projects whose documents use Overleaf's newer `history-ot` format (the app says so when you open
such a document), chat, syntax highlighting, accepting or rejecting tracked changes, in-terminal PDF preview.

## Install

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
```

## Sign in

Logging in to overleaf.com with a password is protected by reCAPTCHA, so overleaf-tui reuses the session cookie of
your browser (the same approach as the Overleaf-Workshop VS Code extension):

1. Log in to overleaf.com in a browser and open the project list.
2. Developer tools (F12) → Network → reload → click the `/project` request → copy the value of its `Cookie` request
   header (it contains `overleaf_session2=...`).
3. Save it as one line in `~/.config/overleaf-tui/cookie` and run `chmod 600 ~/.config/overleaf-tui/cookie`.

The cookie gives full access to your account: keep the file private. When the server renews the session cookie,
overleaf-tui writes the new value back to the file (atomic replace, mode 600). When the session expires, the app
exits with these instructions.

## Run

```bash
.venv/bin/overleaf-tui                                   # project list
.venv/bin/overleaf-tui https://www.overleaf.com/project/<id>   # open a project directly
.venv/bin/overleaf-tui --server URL --cookie-file PATH   # another server or cookie file
```

| Key | Action |
|---|---|
| `ctrl+s`, `F5` | Compile |
| `ctrl+o` | Open the last compiled PDF (`xdg-open` when a display is available, otherwise shows the path) |
| `ctrl+p` | Open a file by path |
| `ctrl+z`, `ctrl+y` | Undo, redo (your own edits only) |
| `F2`, `F3`, `F4` | Focus files, editor, side panels (`F4` again cycles People / Compile / Review) |
| `n`, `N`, `u`, `r`, `m`, `Delete` | In the file tree: new document, new folder, upload, rename, move, delete |
| `ctrl+q` | Quit after all edits are saved (press again to quit at once; unsent text is backed up) |

If a document falls out of sync with the server, the app saves your unsent text to `~/.cache/overleaf-tui/backups/`
and reloads the document, like the web editor's "out of sync" dialog.

## How it works

| Module | Role |
|---|---|
| `overleaf_tui/http_api.py` | Cookie session, CSRF token, project list, compile and outputs, file operations |
| `overleaf_tui/compile_log.py` | LaTeX log parser (port of Overleaf's `latex-log-parser`) |
| `overleaf_tui/socketio.py` | socket.io 0.9 client (the protocol version Overleaf's real-time service speaks) |
| `overleaf_tui/realtime.py` | Project connection: join project and documents, send and receive edits, reconnect, presence, tree and review events |
| `overleaf_tui/ot.py` | ShareJS text operations: apply, transform, compose, invert (port of Overleaf's `sharejs.js`) |
| `overleaf_tui/doc_sync.py` | Per-document client state: one in-flight edit plus a pending buffer, remote edit transformation, undo history, ranges |
| `overleaf_tui/ranges_tracker.py` | Comment and tracked-change positions (port of Overleaf's `ranges-tracker`) |
| `overleaf_tui/text_encoding.py` | Overleaf positions count UTF-16 code units; conversions between those and Python strings |
| `overleaf_tui/file_tree.py` | Project tree model updated by server events |
| `overleaf_tui/ui/` | Textual screens; `synced_text_area.py` reports every local edit once and applies remote edits without moving your view |

Each document keeps at most one edit waiting for the server's acknowledgement, like the web client. Edits typed
meanwhile are combined into a pending edit. An edit from a co-author is transformed against both before it reaches
the editor, so the text matches the server once all acknowledgements arrive.

## Tests

```bash
.venv/bin/python -m pytest -q          # 205 tests, about 15 s, no network access to overleaf.com
```

`tests/fake_overleaf.py` is an in-process fake of overleaf.com (HTTP routes, socket.io 0.9, server-side OT with
Overleaf's strict message schemas) used by the integration and UI tests. It also runs standalone for manual testing:

```bash
.venv/bin/python -m tests.fake_overleaf --port 8765     # prints base URL, project id and cookie file
.venv/bin/overleaf-tui --server http://127.0.0.1:8765 --cookie-file <printed cookie file>
```

## Live check against overleaf.com

`scripts/live_check.py` checks the client against the real server: it opens two real-time connections to a project,
edits a scratch document from both at the same spots, verifies that both clients and the server's copy are identical,
compiles once, and deletes the scratch document. It refuses any project whose name does not start with
`overleaf-tui-test`, so create a throwaway project with such a name first.

```bash
.venv/bin/python -m pytest -q          # about 16 s, never contacts overleaf.com
```

Exit status 0 means every check passed.
