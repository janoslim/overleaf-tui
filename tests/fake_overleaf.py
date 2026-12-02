"""In-process fake of overleaf.com for integration tests and manual TUI testing.

What it serves (one aiohttp app, one seeded project, everything in memory):
- the web HTTP routes the client uses (session cookie + CSRF, project list, file-tree
  operations, doc/file download, comment threads, compile and output files);
- the real-time service: socket.io 0.9 handshake + websocket transport, auto-join of the
  project (`joinProjectResponse`), joinDoc / leaveDoc / applyOtUpdate with the strict
  argument schemas of `services/real-time/app/js/Router.js`, server-side ShareJS OT
  (`overleaf_tui.ot`), ranges (`overleaf_tui.ranges_tracker`) and clientTracking.

Positions and doc text inside the server are UTF-16 "unit strings" (see the contract),
exactly like the JavaScript services.

Run standalone (prints base URL, project id and cookie file path):
    .venv/bin/python -m tests.fake_overleaf --port 8765
Tests use the `fake_overleaf` fixture from tests/conftest.py and the control API on
`FakeOverleaf` (inject_edit, emit_to_all, emit_ot_update_error, disconnect_all, ...).
"""

import argparse
import asyncio
import base64
import copy
import hashlib
import json
import re
import secrets
import struct
import tempfile
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web

from overleaf_tui import ot
from overleaf_tui.ranges_tracker import RangesError, RangesTracker
from overleaf_tui.text_encoding import from_units, to_units

# Session cookie name on overleaf.com (Overleaf-Workshop README L54; CE uses overleaf.sid).
SESSION_COOKIE_NAME = "overleaf_session2"
# Stand-in for the load-balancer affinity cookie set on the socket.io handshake.
# The real name is unconfirmed (research report); the fake requires it on the websocket
# so clients must share one cookie jar between handshake and websocket.
AFFINITY_COOKIE_NAME = "GCLB"

# socket.io 0.9 defaults (socket.io lib/manager.js L74-L76); tests shorten the interval.
DEFAULT_HEARTBEAT_INTERVAL_S = 25.0
DEFAULT_HEARTBEAT_TIMEOUT_S = 60.0
CLOSE_TIMEOUT_S = 60
# WebsocketController.CLIENT_REFRESH_DELAY: getConnectedUsers answers after 1 s.
DEFAULT_CLIENT_REFRESH_DELAY_S = 1.0
# Router._handleError disconnects 100 ms after answering a validation error.
DISCONNECT_AFTER_ERROR_S = 0.1

PROTOCOL_VERSION = 2  # WebsocketController.PROTOCOL_VERSION
MAX_OP_AGE = 80  # ShareJsUpdateManager MAX_AGE_OF_OP -> 'Op too old'
MAX_KEPT_OPS = 100  # RedisManager keeps the last 100 ops per doc for catch-up
MAX_DOC_LENGTH_UNITS = 2 * 1024 * 1024  # settings max_doc_length (2 MB)
MAX_ENTITY_NAME_LENGTH = 150  # EditorHttpController._nameIsAcceptableLength
GENERIC_REALTIME_ERROR = "Something went wrong in real-time service"
USER_KEY = web.RequestKey("user", dict)  # logged-in user stored by the auth middleware

OBJECT_ID_PATTERN = re.compile(r"^[0-9a-f]{24}$")
RAW_BLOB_HASH_PATTERN = re.compile(r"^[0-9a-f]{40}$")
HEX_PATTERN = re.compile(r"^[0-9a-f]+$")
SOCKET_IO_PACKET_PATTERN = re.compile(r"^([^:]+):([0-9]+)?(\+)?:([^:]+)?:?([\s\S]*)?")

# Upload: names with these extensions become editable docs (Overleaf FileTypeManager idea).
TEXT_EXTENSIONS = {".tex", ".bib", ".txt", ".cls", ".sty", ".bst", ".md", ".bbx", ".cbx"}

COMPILE_GROUP = "standard"
CLSI_SERVER_ID = "clsi-reg-fake-1"
# The web adds outputUrlPrefix to pdfDownloadDomain (CompileController); value is made up.
OUTPUT_URL_PREFIX = "/zone/b"

MAIN_USER = {
    "_id": "6650a0b0c0d0e0f001000001",
    "first_name": "Chaemin",
    "last_name": "Lim",
    "email": "chaemin@example.com",
    "signUpDate": "2024-03-01T09:00:00.000Z",
}
OTHER_USER = {
    "_id": "6650a0b0c0d0e0f001000002",
    "first_name": "Jiwoo",
    "last_name": "Park",
    "email": "jiwoo@example.com",
    "signUpDate": "2024-05-10T09:00:00.000Z",
}

# main.tex line numbers matter: the compile log below points at lines 5-6 and 8.
MAIN_TEX = (
    "\\documentclass{article}\n"
    "\\usepackage{kotex}\n"
    "\\begin{document}\n"
    "\\section{소개}\n"
    "안녕하세요, Overleaf TUI 클라이언트입니다.\n"
    "수학 기호 𝔸는 BMP 밖 문자입니다.\n"
    "\\input{sections/intro}\n"
    "그림~\\ref{fig:missing}을 보세요.\n"
    "\\includegraphics{figure.png}\n"
    "\\end{document}"
)
INTRO_TEX = "\\section{Introduction}\nThis is the introduction.\n\\badcommand here.\n"
LEGACY_HISTORY_TEX = "% this doc uses the history-ot type\n"
SEEDED_COMMENT_TEXT = "안녕하세요"
SEEDED_TRACKED_INSERT = "Overleaf TUI"

# pdflatex -file-line-error output for the seeded project: one error in
# ./sections/intro.tex line 3, one overfull hbox and one undefined-reference warning.
COMPILE_LOG = """This is pdfTeX, Version 3.141592653-2.6-1.40.26 (TeX Live 2025) (preloaded format=pdflatex 2025.3.1)  3 DEC 2026 12:00
entering extended mode
 \\write18 enabled.
 file:line:error style messages enabled.
 %&-line parsing enabled.
**main.tex
(./main.tex
LaTeX2e <2024-11-01> patch level 2
L3 programming layer <2025-01-18>
(/usr/local/texlive/2025/texmf-dist/tex/latex/base/article.cls
Document Class: article 2024/06/29 v1.4n Standard LaTeX document class
(/usr/local/texlive/2025/texmf-dist/tex/latex/base/size10.clo
File: size10.clo 2024/06/29 v1.4n Standard LaTeX file (size option)
))
(/usr/local/texlive/2025/texmf-dist/tex/latex/kotex/kotex.sty
Package: kotex 2025/01/01 v3.0 typesetting Korean documents
)
(./output.aux)
Overfull \\hbox (12.34567pt too wide) in paragraph at lines 5--6
[]\\TU/UnBatang(0)/m/n/10 안녕하세요, Overleaf TUI 클라이언트입니다.|
 []

(./sections/intro.tex
./sections/intro.tex:3: Undefined control sequence.
l.3 \\badcommand
                 here.
The control sequence at the end of the top line
of your error message was never \\def'ed. If you have
misspelled it (e.g., `\\hobx'), type `I' and the correct
spelling (e.g., `I\\hbox'). Otherwise just continue,
and I'll forget about whatever was undefined.

)

LaTeX Warning: Reference `fig:missing' on page 1 undefined on input line 8.

[1

{/usr/local/texlive/2025/texmf-var/fonts/map/pdftex/updmap/pdftex.map}]
(./output.aux)

LaTeX Warning: There were undefined references.

 )
Output written on output.pdf (1 page, 1234 bytes).
"""


def build_minimal_pdf() -> bytes:
    """Return a small but valid one-page PDF (correct xref offsets)."""
    content_stream = b"BT /F1 12 Tf 20 50 Td (Fake Overleaf output) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 100] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content_stream) + content_stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref_offset = len(pdf)
    pdf += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        pdf += b"%010d 00000 n \n" % offset
    pdf += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref_offset)
    return bytes(pdf)


def build_one_pixel_png() -> bytes:
    """Return a valid 1x1 RGB PNG for the seeded binary file."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixel_row = b"\x00\x30\x60\x90"  # filter byte + one RGB pixel
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixel_row)) + chunk(b"IEND", b"")


PDF_BYTES = build_minimal_pdf()
FIGURE_PNG = build_one_pixel_png()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def new_object_id() -> str:
    """Mongo-like ObjectId: 4-byte timestamp + 8 random bytes, 24 lowercase hex."""
    return f"{int(time.time()):08x}{secrets.token_hex(8)}"


def new_base64_id() -> str:
    """Like the base64id package used for socket.io sids and publicIds (URL-safe)."""
    return base64.b64encode(secrets.token_bytes(15)).decode().replace("/", "_").replace("+", "-")


def iso_now() -> str:
    """JavaScript `new Date().toISOString()` format."""
    moment = datetime.now(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def now_ms() -> int:
    """JavaScript Date.now()."""
    return int(time.time() * 1000)


def is_object_id(value) -> bool:
    return isinstance(value, str) and OBJECT_ID_PATTERN.match(value) is not None


def is_number(value) -> bool:
    """JSON number as zod sees it (Python bools are ints, JS booleans are not numbers)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_integer(value) -> bool:
    return is_number(value) and float(value).is_integer()


def is_js_object(value) -> bool:
    """`typeof value === 'object'` in JavaScript (null and arrays included)."""
    return value is None or isinstance(value, (dict, list))


def encode_for_websockets(units: str) -> str:
    """`unescape(encodeURIComponent(text))`: UTF-8 bytes packed as Latin-1 characters."""
    return from_units(units).encode("utf-8").decode("latin-1")


def split_lines(units: str) -> list[str]:
    """Split like document-updater: /\\r\\n|\\n|\\r/ (ShareJsUpdateManager.js)."""
    return re.split(r"\r\n|\n|\r", units)


def to_json(value) -> str:
    """Compact JSON; ensure_ascii keeps lone surrogates as \\uXXXX escapes, like JS would."""
    return json.dumps(value, separators=(",", ":"))


def units_in_op(op: list[dict]) -> list[dict]:
    """Convert strings of an incoming op (decoded by Python's json) back to unit strings."""
    converted = []
    for component in op:
        component = dict(component)
        for key in ("i", "d", "c"):
            if key in component:
                component[key] = to_units(component[key])
        converted.append(component)
    return converted


def pug_escape(text: str) -> str:
    """Attribute escaping done by pug (& < > ")."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def display_name(user: dict) -> str:
    """`first last` as WebsocketController.updateClientPosition builds it."""
    return f"{user['first_name']} {user['last_name']}".strip()


def user_ref(user: dict) -> dict:
    """UserRef of the project list API (ProjectListController._injectProjectUsers)."""
    return {"id": user["_id"], "email": user["email"], "firstName": user["first_name"], "lastName": user["last_name"]}


# ---------------------------------------------------------------------------
# Strict argument schemas (zod schemas in services/real-time/app/js/Router.js)
# Each validator returns None or the first zod-like issue message.
# ---------------------------------------------------------------------------


def unknown_key_message(value: dict, allowed: set[str]) -> str | None:
    unknown = [key for key in value if key not in allowed]
    if unknown:
        return f'Unrecognized key: "{unknown[0]}"'
    return None


def validate_join_doc(doc_id, from_version, options) -> str | None:
    """joinDocSchema: doc_id ObjectId, fromVersion int, options strict {age, supportsHistoryOT, encodeRanges}."""
    if not is_object_id(doc_id):
        return "Invalid ObjectId"
    if not is_integer(from_version):
        return "Invalid input: expected int"
    if not isinstance(options, dict):
        return "Invalid input: expected object"
    message = unknown_key_message(options, {"age", "supportsHistoryOT", "encodeRanges"})
    if message:
        return message
    if "age" in options and not is_number(options["age"]):
        return "Invalid input: expected number"
    for key in ("supportsHistoryOT", "encodeRanges"):
        if key in options and not isinstance(options[key], bool):
            return "Invalid input: expected boolean"
    return None


def validate_op_component(component) -> str | None:
    """One ShareJS text component: {i,p[,u]} | {d,p[,u]} | {c,p,t[,u]}, all strict."""
    if not isinstance(component, dict):
        return "Invalid input"
    if "i" in component:
        allowed, text_key = {"i", "p", "u"}, "i"
    elif "d" in component:
        allowed, text_key = {"d", "p", "u"}, "d"
    elif "c" in component:
        allowed, text_key = {"c", "p", "t", "u"}, "c"
        if not is_object_id(component.get("t")):
            return "Invalid input"
    else:
        return "Invalid input"
    if unknown_key_message(component, allowed):
        return "Invalid input"
    if not isinstance(component[text_key], str):
        return "Invalid input"
    if not is_integer(component.get("p")) or component["p"] < 0:
        return "Invalid input"
    if "u" in component and not isinstance(component["u"], bool):
        return "Invalid input"
    return None


def validate_apply_ot_update(doc_id, update) -> str | None:
    """applyOtUpdateSchema (ShareJS branch only; history-ot raw edit ops are not modelled)."""
    if not is_object_id(doc_id):
        return "Invalid ObjectId"
    if not isinstance(update, dict):
        return "Invalid input: expected object"
    message = unknown_key_message(update, {"doc", "dupIfSource", "hash", "lastV", "meta", "op", "v"})
    if message:
        return message
    if "doc" in update and not is_object_id(update["doc"]):
        return "Invalid ObjectId"
    if "dupIfSource" in update:
        sources = update["dupIfSource"]
        if not isinstance(sources, list) or not all(isinstance(source, str) for source in sources):
            return "Invalid input: expected array"
    if "hash" in update and not (isinstance(update["hash"], str) and RAW_BLOB_HASH_PATTERN.match(update["hash"])):
        return "Invalid hash"
    if "lastV" in update and not is_number(update["lastV"]):
        return "Invalid input: expected number"
    if "meta" in update:
        meta = update["meta"]
        if not isinstance(meta, dict):
            return "Invalid input: expected object"
        message = unknown_key_message(meta, {"tc"})
        if message:
            return message
        seed = meta.get("tc")
        if "tc" in meta and not (isinstance(seed, str) and len(seed) == 18 and HEX_PATTERN.match(seed)):
            return "Invalid hex string"
    op = update.get("op")
    if not isinstance(op, list) or len(op) == 0:
        return "Invalid input"
    for component in op:
        message = validate_op_component(component)
        if message:
            return message
    if not is_integer(update.get("v")) or update["v"] < 0:
        return "Invalid input: expected int"
    return None


def validate_cursor_data(cursor_data) -> str | None:
    """cursorDataSchema: strict {row?, column?, doc_id?: ObjectId | null}."""
    if not isinstance(cursor_data, dict):
        return "Invalid input: expected object"
    message = unknown_key_message(cursor_data, {"row", "column", "doc_id"})
    if message:
        return message
    for key in ("row", "column"):
        if key in cursor_data and not is_number(cursor_data[key]):
            return "Invalid input: expected number"
    doc_id = cursor_data.get("doc_id")
    if doc_id is not None and not is_object_id(doc_id):
        return "Invalid ObjectId"
    return None


# ---------------------------------------------------------------------------
# Server state
# ---------------------------------------------------------------------------


class UpdateError(Exception):
    """document-updater error message that becomes an otUpdateError."""


@dataclass
class DocState:
    """One document as document-updater holds it in Redis."""

    doc_id: str
    units: str  # snapshot as a unit string
    version: int
    doc_type: str  # "sharejs-text-ot" | "history-ot"
    ranges: dict = field(default_factory=dict)  # {"changes"?: [...], "comments"?: [...]}, unit strings
    ops: list[dict] = field(default_factory=list)  # last MAX_KEPT_OPS applied updates, oldest first


@dataclass
class Handshake:
    """Data socket.io keeps per sid between the handshake GET and the websocket."""

    user: dict | None  # None when the session cookie was missing or unknown
    project_id: str | None
    affinity_cookie: str


@dataclass
class Connection:
    """One socket.io client connected to the project."""

    sid: str
    public_id: str
    user: dict
    websocket: web.WebSocketResponse
    connected_at_s: float
    joined_doc_ids: set[str] = field(default_factory=set)
    cursor: dict | None = None
    last_updated_at_ms: int = 0
    heartbeat_received: asyncio.Event = field(default_factory=asyncio.Event)
    closed: bool = False


class FakeOverleaf:
    """The fake server plus its test control API (see module docstring)."""

    def __init__(
        self,
        cookie_dir: Path,
        heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
        heartbeat_timeout_s: float = DEFAULT_HEARTBEAT_TIMEOUT_S,
        client_refresh_delay_s: float = DEFAULT_CLIENT_REFRESH_DELAY_S,
    ):
        self.heartbeat_interval_s = heartbeat_interval_s
        self.heartbeat_timeout_s = heartbeat_timeout_s
        self.client_refresh_delay_s = client_refresh_delay_s
        self.users = {MAIN_USER["_id"]: MAIN_USER, OTHER_USER["_id"]: OTHER_USER}
        self.user_id = MAIN_USER["_id"]
        self.other_user_id = OTHER_USER["_id"]

        # Sessions: cookie value -> {"user_id", "csrf_token"}.
        self.sessions: dict[str, dict] = {}
        self.session_cookie = self._new_session(self.user_id)
        self.other_session_cookie = self._new_session(self.other_user_id)
        self.pending_session_rotation: str | None = None
        self.cookie_file = Path(cookie_dir) / "cookie"
        self._write_cookie_file()

        # Test switches.
        self.hold_acks = False
        self.reject_connections_with: str | None = None

        self.handshakes: dict[str, Handshake] = {}
        self.connections: dict[str, Connection] = {}  # by public_id
        self.other_public_id = "P." + new_base64_id()  # source of inject_edit updates
        self.builds: dict[str, dict[str, bytes]] = {}  # build id -> output file name -> bytes
        self._seed_project()

        self.base_url = ""
        self._runner: web.AppRunner | None = None
        self._background_tasks: set[asyncio.Task] = set()

    # -- seed ------------------------------------------------------------------

    def _new_session(self, user_id: str) -> str:
        """Create a signed-cookie-looking session value for a user."""
        cookie_value = f"s%3A{new_base64_id()}.{new_base64_id()}"
        self.sessions[cookie_value] = {"user_id": user_id, "csrf_token": new_base64_id()}
        return cookie_value

    def _write_cookie_file(self) -> None:
        """Cookie file = one Cookie header value line, mode 600 (contract)."""
        self.cookie_file.write_text(f"{SESSION_COOKIE_NAME}={self.session_cookie}\n")
        self.cookie_file.chmod(0o600)

    def _seed_project(self) -> None:
        """Build the seeded project: tree, docs, file, one thread, one tracked change."""
        self.project_id = new_object_id()
        self.project_name = "Fake Overleaf Paper"
        self.thread_id = new_object_id()

        main_id, intro_id, legacy_id = new_object_id(), new_object_id(), new_object_id()
        figure_id, sections_id, root_id = new_object_id(), new_object_id(), new_object_id()
        self.root_doc_id = main_id
        self.doc_ids = {"main.tex": main_id, "sections/intro.tex": intro_id, "legacy-history.tex": legacy_id}
        self.file_ids = {"figure.png": figure_id}
        self.folder_ids = {"": root_id, "sections": sections_id}

        sections_folder = {"_id": sections_id, "name": "sections", "folders": [], "fileRefs": [], "docs": [{"_id": intro_id, "name": "intro.tex"}]}
        figure_ref = {"_id": figure_id, "name": "figure.png", "linkedFileData": None, "created": iso_now(), "hash": hashlib.sha1(FIGURE_PNG).hexdigest()}
        self.root_folder = {
            "_id": root_id,
            "name": "rootFolder",
            "folders": [sections_folder],
            "fileRefs": [figure_ref],
            "docs": [{"_id": main_id, "name": "main.tex"}, {"_id": legacy_id, "name": "legacy-history.tex"}],
        }
        self.file_contents = {figure_id: FIGURE_PNG}

        main_units = to_units(MAIN_TEX)
        comment_start = main_units.index(to_units(SEEDED_COMMENT_TEXT))
        insert_start = main_units.index(SEEDED_TRACKED_INSERT)
        seeded_ranges = {
            "changes": [
                {
                    "id": new_object_id(),
                    "op": {"p": insert_start, "i": SEEDED_TRACKED_INSERT},
                    "metadata": {"user_id": self.other_user_id, "ts": iso_now()},
                }
            ],
            "comments": [
                {"id": self.thread_id, "op": {"p": comment_start, "c": to_units(SEEDED_COMMENT_TEXT), "t": self.thread_id}}
            ],
        }
        self.docs = {
            main_id: DocState(main_id, main_units, 42, "sharejs-text-ot", seeded_ranges),
            intro_id: DocState(intro_id, to_units(INTRO_TEX), 7, "sharejs-text-ot"),
            legacy_id: DocState(legacy_id, to_units(LEGACY_HISTORY_TEX), 3, "history-ot"),
        }
        self.threads = {
            self.thread_id: {
                "messages": [
                    self._thread_message(self.other_user_id, "인사말을 조금 더 다듬으면 좋겠어요."),
                    self._thread_message(self.user_id, "Agreed, I'll rewrite it."),
                ]
            }
        }
        # Extra list-only entries so filters/sort have something to act on.
        self.project_summaries = [
            self._project_summary(self.project_id, self.project_name, MAIN_USER, "owner", "owner", "2026-12-01T10:00:00.000Z"),
            self._project_summary(new_object_id(), "Shared Survey", OTHER_USER, "readAndWrite", "invite", "2026-11-20T08:30:00.000Z"),
            self._project_summary(new_object_id(), "Archived Thesis", MAIN_USER, "owner", "owner", "2025-06-01T12:00:00.000Z", archived=True),
            self._project_summary(new_object_id(), "Old Draft", MAIN_USER, "owner", "owner", "2024-01-15T12:00:00.000Z", trashed=True),
        ]

    def _thread_message(self, user_id: str, content: str) -> dict:
        user = self.users[user_id]
        return {
            "id": new_object_id(),
            "content": content,
            "timestamp": now_ms(),
            "user_id": user_id,
            "user": {"id": user_id, "email": user["email"], "first_name": user["first_name"], "last_name": user["last_name"]},
        }

    @staticmethod
    def _project_summary(project_id, name, owner, access_level, source, last_updated, archived=False, trashed=False) -> dict:
        """Project entry exactly as POST /api/project returns it."""
        return {
            "id": project_id,
            "name": name,
            "archived": archived,
            "trashed": trashed,
            "accessLevel": access_level,
            "source": source,
            "lastUpdated": last_updated,
            "lastUpdatedBy": user_ref(owner),
            "owner": user_ref(owner),
        }

    # -- lifecycle -------------------------------------------------------------

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> None:
        """Bind and serve; port 0 picks a free port. Sets base_url."""
        self._runner = web.AppRunner(self._build_app())
        await self._runner.setup()
        site = web.TCPSite(self._runner, host, port)
        await site.start()
        bound_host, bound_port = self._runner.addresses[0][:2]
        self.base_url = f"http://{bound_host}:{bound_port}"

    async def stop(self) -> None:
        """Close every websocket and the HTTP server."""
        await self.disconnect_all()
        for task in list(self._background_tasks):
            task.cancel()
        await self._runner.cleanup()

    def _spawn(self, coroutine) -> None:
        """Run a fire-and-forget coroutine, keeping a reference until it finishes."""
        task = asyncio.get_running_loop().create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    # -- control API for tests ---------------------------------------------------

    def doc_text(self, doc_id: str) -> str:
        """Current display text of a doc."""
        return from_units(self.docs[doc_id].units)

    def doc_version(self, doc_id: str) -> int:
        return self.docs[doc_id].version

    def connected_public_ids(self) -> list[str]:
        return list(self.connections)

    def rotate_session(self) -> str:
        """Issue a new session cookie; the next GET /project sends it with Set-Cookie.

        The new cookie points at the same session data (user and csurf secret), as a
        re-issued express-session cookie does, so CSRF tokens already on a page stay valid.
        The old cookie stays valid too, so clients can be tested for writing the new one back.
        """
        new_cookie = f"s%3A{new_base64_id()}.{new_base64_id()}"
        self.sessions[new_cookie] = self.sessions[self.session_cookie]
        self.pending_session_rotation = new_cookie
        return new_cookie

    async def inject_edit(self, doc_id: str, op: list[dict], version: int | None = None, track_changes_seed: str | None = None) -> int:
        """Apply an edit as the other user (as if from a browser) and broadcast it.

        `op` uses unit-string positions and text; `version` defaults to the current one.
        Returns the version the op was applied at. OT errors raise UpdateError.
        """
        update = {"doc": doc_id, "op": copy.deepcopy(op), "v": self.docs[doc_id].version if version is None else version}
        update["meta"] = {"source": self.other_public_id, "user_id": self.other_user_id}
        if track_changes_seed is not None:
            update["meta"]["tc"] = track_changes_seed
        return await self._apply_update(doc_id, update)

    async def emit_to_all(self, name: str, *args) -> None:
        """Send any server event to every connected client."""
        for connection in list(self.connections.values()):
            await self._emit(connection, name, *args)

    async def emit_ot_update_error(self, doc_id: str, error: str = "Delete component does not match") -> None:
        """otUpdateError to clients that joined the doc, then disconnect them (DocumentUpdaterController.js)."""
        message = {"project_id": self.project_id, "doc_id": doc_id, "error": error}
        for connection in list(self.connections.values()):
            if doc_id in connection.joined_doc_ids:
                await self._emit(connection, "otUpdateError", error, message)
                await self._disconnect(connection)

    async def disconnect_client(self, public_id: str) -> None:
        """Server-side client.disconnect(): `0::` then close (socket.io transport onForcedDisconnect)."""
        await self._disconnect(self.connections[public_id])

    async def disconnect_all(self) -> None:
        """Drop every websocket abruptly (transport loss: no `0::` packet)."""
        for connection in list(self.connections.values()):
            connection.closed = True
            await connection.websocket.close()

    # -- app ---------------------------------------------------------------------

    def _build_app(self) -> web.Application:
        """Routes. Express matches paths case-insensitively, so /Project and /project both work."""
        app = web.Application(middlewares=[self._auth_middleware], client_max_size=50 * 1024 * 1024)
        routes = [
            ("GET", "/login", self.handle_login_page),
            ("GET", "/project", self.handle_project_page),
            ("POST", "/api/project", self.handle_project_list),
            ("POST", "/project/{project_id}/doc", self.handle_add_doc),
            ("POST", "/project/{project_id}/folder", self.handle_add_folder),
            ("POST", "/project/{project_id}/upload", self.handle_upload),
            ("POST", "/project/{project_id}/{entity_type}/{entity_id}/rename", self.handle_rename),
            ("POST", "/project/{project_id}/{entity_type}/{entity_id}/move", self.handle_move),
            ("DELETE", "/project/{project_id}/{entity_type}/{entity_id}", self.handle_delete),
            ("GET", "/project/{project_id}/doc/{doc_id}/download", self.handle_doc_download),
            ("GET", "/project/{project_id}/file/{file_id}", self.handle_file_download),
            ("GET", "/project/{project_id}/threads", self.handle_threads),
            ("POST", "/project/{project_id}/compile", self.handle_compile),
            ("POST", "/project/{project_id}/compile/stop", self.handle_compile_stop),
            ("GET", "/project/{project_id}/user/{user_id}/build/{build_id}/output/{file_name}", self.handle_output_file),
            ("GET", "/project/{project_id}/build/{build_id}/output/{file_name}", self.handle_output_file),
            ("GET", OUTPUT_URL_PREFIX + "/project/{project_id}/user/{user_id}/build/{build_id}/output/{file_name}", self.handle_output_file),
            ("GET", "/socket.io/1/", self.handle_socketio_handshake),
            ("GET", "/socket.io/1/websocket/{sid}", self.handle_socketio_websocket),
        ]
        for method, path, handler in routes:
            app.router.add_route(method, path, handler)
            if path.startswith("/project/"):
                app.router.add_route(method, "/Project/" + path.removeprefix("/project/"), handler)
        return app

    @web.middleware
    async def _auth_middleware(self, request: web.Request, handler):
        """Session cookie and CSRF checks of the web service.

        Expired/missing session: 401 for JSON requests, 302 to /login otherwise
        (AuthenticationController.requireLogin). Non-GET requests need the csurf token in
        a header, `_csrf` query or `_csrf` JSON body field (csurf defaults).
        """
        path = request.path
        public = path == "/login" or path.startswith("/socket.io/") or path.startswith(OUTPUT_URL_PREFIX + "/")
        if public:
            return await handler(request)
        session = self.sessions.get(request.cookies.get(SESSION_COOKIE_NAME, ""))
        if session is None:
            if "application/json" in request.headers.get("Accept", ""):
                raise web.HTTPUnauthorized()
            raise web.HTTPFound("/login")
        if request.method not in ("GET", "HEAD", "OPTIONS") and not await self._csrf_ok(request, session):
            raise web.HTTPForbidden(text="invalid csrf token")
        request[USER_KEY] = self.users[session["user_id"]]
        return await handler(request)

    @staticmethod
    async def _csrf_ok(request: web.Request, session: dict) -> bool:
        token = session["csrf_token"]
        for header in ("X-Csrf-Token", "CSRF-Token", "XSRF-Token", "X-XSRF-Token"):
            if request.headers.get(header) == token:
                return True
        if request.query.get("_csrf") == token:
            return True
        if request.content_type == "application/json":
            body = await request.json()
            return isinstance(body, dict) and body.get("_csrf") == token
        return False

    def _require_project(self, request: web.Request) -> None:
        if request.match_info["project_id"] != self.project_id:
            raise web.HTTPNotFound()

    @staticmethod
    async def _json_body(request: web.Request) -> dict:
        """JSON body without `_csrf` (Csrf.mjs strips it before schema validation)."""
        if not request.body_exists:
            return {}
        body = await request.json()
        body.pop("_csrf", None)
        return body

    # -- HTTP: pages and project list -------------------------------------------

    async def handle_login_page(self, request: web.Request) -> web.Response:
        return web.Response(text="<!DOCTYPE html><html><body><form action=\"/login\"></form></body></html>", content_type="text/html")

    async def handle_project_page(self, request: web.Request) -> web.Response:
        """Dashboard HTML with the meta tags of layout-base.pug (`block meta`)."""
        user = request[USER_KEY]
        session = self.sessions[request.cookies[SESSION_COOKIE_NAME]]
        exposed_settings = {"appName": "Overleaf", "siteUrl": self.base_url, "hasSamlFeature": False}
        prefetched = {"totalSize": len(self.project_summaries), "projects": self.project_summaries}
        meta_tags = [
            ("ol-csrfToken", None, session["csrf_token"]),
            ("ol-baseAssetPath", None, "/"),
            ("ol-mathJaxPath", None, "/js/libs/mathjax/es5/tex-svg-full.js"),
            ("ol-dictionariesRoot", None, "/js/dictionaries/"),
            ("ol-usersEmail", None, user["email"]),
            ("ol-ab", "json", "{}"),
            ("ol-user_id", None, user["_id"]),
            ("ol-i18n", "json", to_json({"currentLangCode": "en"})),
            ("ol-ExposedSettings", "json", to_json(exposed_settings)),
            ("ol-splitTestVariants", "json", "{}"),
            ("ol-splitTestInfo", "json", "{}"),
            ("ol-isManagedAccount", "boolean", ""),
            ("ol-prefetchedProjectsBlob", "json", to_json(prefetched)),
        ]
        lines = ["<!DOCTYPE html>", '<html lang="en">', "<head>", "<title>Your Projects - Overleaf</title>"]
        for name, data_type, content in meta_tags:
            type_attribute = f' data-type="{data_type}"' if data_type else ""
            lines.append(f'<meta name="{name}"{type_attribute} content="{pug_escape(content)}">')
        lines += ["</head>", '<body><main id="main-content"></main></body>', "</html>"]
        response = web.Response(text="\n".join(lines), content_type="text/html")
        if self.pending_session_rotation is not None:
            response.set_cookie(SESSION_COOKIE_NAME, self.pending_session_rotation, path="/", httponly=True)
            self.pending_session_rotation = None
        return response

    async def handle_project_list(self, request: web.Request) -> web.Response:
        """POST /api/project (ProjectListController.getProjectsJson).

        Filters and sort as in _applyFilters/_sortAndPaginate. `page` is accepted but
        ignored: the real _sortAndPaginate says "TODO handle pagination" and returns all.
        """
        body = await self._json_body(request)
        filters = body.get("filters") or {}
        sort = body.get("sort") or {}
        projects = [project for project in self.project_summaries if self._matches_filters(project, filters)]
        sort_by = sort.get("by", "lastUpdated")
        if sort_by not in ("lastUpdated", "title", "owner") or sort.get("order", "desc") not in ("asc", "desc"):
            raise web.HTTPInternalServerError(text="Invalid sorting criteria")
        # lodash orderBy on the formatted project field; "title"/"owner" are not fields,
        # so (as in the real server) those sorts leave the order unchanged.
        if sort_by == "lastUpdated":
            projects.sort(key=lambda project: project["lastUpdated"], reverse=sort.get("order", "desc") == "desc")
        return web.json_response({"totalSize": len(projects), "projects": projects})

    @staticmethod
    def _matches_filters(project: dict, filters: dict) -> bool:
        """ProjectListController._matchesFilters (tags are not modelled)."""
        if filters.get("ownedByUser") and project["accessLevel"] != "owner":
            return False
        if filters.get("sharedWithUser") and project["accessLevel"] == "owner":
            return False
        if filters.get("archived") and not project["archived"]:
            return False
        if filters.get("trashed") and not project["trashed"]:
            return False
        search = filters.get("search")
        if search and search.lower() not in project["name"].lower():
            return False
        return True

    # -- HTTP: file tree ----------------------------------------------------------

    def _walk_folders(self, folder: dict, path: str = ""):
        """Yield (path, folder) for the folder and every folder below it."""
        yield path, folder
        for child in folder["folders"]:
            child_path = f"{path}/{child['name']}" if path else child["name"]
            yield from self._walk_folders(child, child_path)

    def _find_entity(self, entity_id: str) -> tuple[dict, str, dict] | None:
        """Return (parent folder, list key 'docs'|'fileRefs'|'folders', entity) or None."""
        for _, folder in self._walk_folders(self.root_folder):
            for key in ("docs", "fileRefs", "folders"):
                for entity in folder[key]:
                    if entity["_id"] == entity_id:
                        return folder, key, entity
        return None

    def _find_folder(self, folder_id: str | None) -> dict:
        """Folder by id; None means the root folder (ProjectEntityMongoUpdateHandler._confirmFolder)."""
        if folder_id is None or folder_id == self.root_folder["_id"]:
            return self.root_folder
        found = self._find_entity(folder_id)
        if found is None or found[1] != "folders":
            raise web.HTTPNotFound()
        return found[2]

    @staticmethod
    def _name_is_acceptable(name) -> bool:
        return isinstance(name, str) and 0 < len(name) < MAX_ENTITY_NAME_LENGTH

    def _create_doc(self, folder: dict, name: str, units: str) -> dict:
        doc_id = new_object_id()
        doc = {"_id": doc_id, "name": name}
        folder["docs"].append(doc)
        self.docs[doc_id] = DocState(doc_id, units, 0, "sharejs-text-ot")
        return doc

    async def handle_add_doc(self, request: web.Request) -> web.Response:
        """POST /project/:id/doc -> doc JSON; broadcasts reciveNewDoc(folderId, doc, source, userId)."""
        self._require_project(request)
        body = await self._json_body(request)
        if not self._name_is_acceptable(body.get("name")):
            raise web.HTTPBadRequest()
        folder = self._find_folder(body.get("parent_folder_id"))
        doc = self._create_doc(folder, body["name"].strip(), "")
        await self.emit_to_all("reciveNewDoc", folder["_id"], doc, "editor", request[USER_KEY]["_id"])
        return web.json_response(doc)

    async def handle_add_folder(self, request: web.Request) -> web.Response:
        """POST /project/:id/folder -> folder JSON; broadcasts reciveNewFolder(parentId, folder, userId)."""
        self._require_project(request)
        body = await self._json_body(request)
        if not self._name_is_acceptable(body.get("name")):
            raise web.HTTPBadRequest()
        parent = self._find_folder(body.get("parent_folder_id"))
        folder = {"_id": new_object_id(), "name": body["name"].strip(), "folders": [], "fileRefs": [], "docs": []}
        parent["folders"].append(folder)
        await self.emit_to_all("reciveNewFolder", parent["_id"], folder, request[USER_KEY]["_id"])
        return web.json_response(folder)

    async def handle_upload(self, request: web.Request) -> web.Response:
        """POST /Project/:id/upload?folder_id= multipart `qqfile` (+ `name`).

        Text files become docs, others fileRefs (FileTypeManager). An entity with the same
        name is replaced: same-kind doc gets its content set through an OT update, anything
        else is removed (removeEntity) before the new one is announced (EditorController.upsert*).
        """
        self._require_project(request)
        folder = self._find_folder(request.query.get("folder_id"))
        fields = {}
        async for part in await request.multipart():
            fields[part.name] = (part.filename, await part.read())
        file_name, content = fields["qqfile"]
        name = fields["name"][1].decode() if "name" in fields else file_name
        user_id = request[USER_KEY]["_id"]
        is_text = Path(name).suffix.lower() in TEXT_EXTENSIONS
        if is_text:
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                is_text = False

        existing = self._entity_named(folder, name)
        if existing is not None and existing[0] == "docs" and is_text:
            doc_id = existing[1]["_id"]
            await self._replace_doc_content(doc_id, to_units(text), user_id)
            return web.json_response({"success": True, "entity_id": doc_id, "entity_type": "doc"})
        if existing is not None:
            await self._remove_entity(existing[1]["_id"], "upload")

        if is_text:
            doc = self._create_doc(folder, name, to_units(text))
            await self.emit_to_all("reciveNewDoc", folder["_id"], doc, "upload", user_id)
            return web.json_response({"success": True, "entity_id": doc["_id"], "entity_type": "doc"})
        file_ref = {"_id": new_object_id(), "name": name, "linkedFileData": None, "created": iso_now(), "hash": hashlib.sha1(content).hexdigest()}
        folder["fileRefs"].append(file_ref)
        self.file_contents[file_ref["_id"]] = content
        await self.emit_to_all("reciveNewFile", folder["_id"], file_ref, "upload", None, user_id)
        return web.json_response({"success": True, "entity_id": file_ref["_id"], "entity_type": "file"})

    @staticmethod
    def _entity_named(folder: dict, name: str) -> tuple[str, dict] | None:
        for key in ("docs", "fileRefs", "folders"):
            for entity in folder[key]:
                if entity["name"] == name:
                    return key, entity
        return None

    async def _replace_doc_content(self, doc_id: str, units: str, user_id: str) -> None:
        """Set a doc's content as an external update (one delete + one insert op)."""
        old_units = self.docs[doc_id].units
        op = []
        if old_units:
            op.append({"p": 0, "d": old_units})
        if units:
            op.append({"p": 0, "i": units})
        if op:
            update = {"doc": doc_id, "op": op, "v": self.docs[doc_id].version, "meta": {"source": "upload", "user_id": user_id, "type": "external"}}
            await self._apply_update(doc_id, update)

    def _require_entity(self, request: web.Request) -> tuple[dict, str, dict]:
        """Entity from the URL; its type must match :entity_type."""
        self._require_project(request)
        entity_type = request.match_info["entity_type"]
        list_key = {"doc": "docs", "file": "fileRefs", "folder": "folders"}.get(entity_type)
        found = self._find_entity(request.match_info["entity_id"])
        if list_key is None or found is None or found[1] != list_key:
            raise web.HTTPNotFound()
        return found

    async def handle_rename(self, request: web.Request) -> web.Response:
        """POST .../:type/:id/rename {name} -> 204; broadcasts reciveEntityRename(entityId, newName)."""
        _, _, entity = self._require_entity(request)
        body = await self._json_body(request)
        if not self._name_is_acceptable(body.get("name")):
            raise web.HTTPBadRequest()
        entity["name"] = body["name"].strip()
        await self.emit_to_all("reciveEntityRename", entity["_id"], entity["name"])
        return web.Response(status=204)

    async def handle_move(self, request: web.Request) -> web.Response:
        """POST .../:type/:id/move {folder_id} -> 204; broadcasts reciveEntityMove(entityId, folderId)."""
        parent, list_key, entity = self._require_entity(request)
        body = await self._json_body(request)
        target = self._find_folder(body.get("folder_id"))
        if list_key == "folders" and any(folder is target for _, folder in self._walk_folders(entity)):
            raise web.HTTPBadRequest(text="destination folder is a child folder of me")
        parent[list_key].remove(entity)
        target[list_key].append(entity)
        await self.emit_to_all("reciveEntityMove", entity["_id"], target["_id"])
        return web.Response(status=204)

    async def handle_delete(self, request: web.Request) -> web.Response:
        """DELETE /project/:id/:type/:id -> 204; broadcasts removeEntity(entityId, source)."""
        _, _, entity = self._require_entity(request)
        await self._remove_entity(entity["_id"], "editor")
        return web.Response(status=204)

    async def _remove_entity(self, entity_id: str, source: str) -> None:
        """Remove an entity (and a folder's whole subtree) and tell every client."""
        parent, list_key, entity = self._find_entity(entity_id)
        parent[list_key].remove(entity)
        removed_folders = list(self._walk_folders(entity)) if list_key == "folders" else []
        for _, folder in removed_folders:
            for doc in folder["docs"]:
                del self.docs[doc["_id"]]
            for file_ref in folder["fileRefs"]:
                del self.file_contents[file_ref["_id"]]
        if list_key == "docs":
            del self.docs[entity_id]
        if list_key == "fileRefs":
            del self.file_contents[entity_id]
        await self.emit_to_all("removeEntity", entity_id, source)

    async def handle_doc_download(self, request: web.Request) -> web.Response:
        """GET /Project/:id/doc/:docId/download: lines joined with \\n, as an attachment."""
        self._require_project(request)
        doc = self.docs.get(request.match_info["doc_id"])
        if doc is None:
            raise web.HTTPNotFound()
        found = self._find_entity(doc.doc_id)
        text = "\n".join(from_units(line) for line in split_lines(doc.units))
        headers = {"Content-Disposition": f'attachment; filename="{found[2]["name"]}"'}
        return web.Response(text=text, content_type="text/plain", headers=headers)

    async def handle_file_download(self, request: web.Request) -> web.Response:
        """GET /Project/:id/file/:fileId: raw bytes."""
        self._require_project(request)
        content = self.file_contents.get(request.match_info["file_id"])
        if content is None:
            raise web.HTTPNotFound()
        return web.Response(body=content, content_type="application/octet-stream", headers={"Cache-Control": "private, max-age=3600"})

    async def handle_threads(self, request: web.Request) -> web.Response:
        """GET /project/:id/threads -> {threadId: {messages: [...]}} (review-panel types)."""
        self._require_project(request)
        return web.json_response(self.threads)

    # -- HTTP: compile --------------------------------------------------------------

    async def handle_compile(self, request: web.Request) -> web.Response:
        """POST /project/:id/compile -> CompileResponseData (services/web/types/compile.ts).

        Always the same canned result: output.pdf + output.log from COMPILE_LOG.
        """
        self._require_project(request)
        await self._json_body(request)  # body schema is logOnly in CompileController
        build_id = f"{now_ms():x}-{secrets.token_hex(8)}"
        self.builds[build_id] = {"output.pdf": PDF_BYTES, "output.log": COMPILE_LOG.encode("utf-8")}
        user_id = request[USER_KEY]["_id"]
        url_base = f"/project/{self.project_id}/user/{user_id}/build/{build_id}/output"
        pdf_file = {
            "path": "output.pdf",
            "url": f"{url_base}/output.pdf",
            "type": "pdf",
            "build": build_id,
            "contentId": secrets.token_hex(8),
            "ranges": [],
            "size": len(PDF_BYTES),
            "createdAt": iso_now(),
        }
        log_file = {"path": "output.log", "url": f"{url_base}/output.log", "type": "log", "build": build_id}
        response = {
            "status": "success",
            "outputFiles": [pdf_file, log_file],
            "outputFilesArchive": {"path": "output.zip", "url": f"{url_base}/output.zip", "type": "zip"},
            "compileGroup": COMPILE_GROUP,
            "clsiServerId": CLSI_SERVER_ID,
            "clsiCacheShard": "cache-1",
            "validationProblems": None,
            "stats": {"latexmk-errors": 1, "pdf-size": len(PDF_BYTES)},
            "timings": {"compile": 812, "output": 3, "compileE2E": 905},
            "outputUrlPrefix": OUTPUT_URL_PREFIX,
            "pdfDownloadDomain": self.base_url + OUTPUT_URL_PREFIX,
            "pdfCachingMinChunkSize": 1048576,
        }
        return web.json_response(response)

    async def handle_compile_stop(self, request: web.Request) -> web.Response:
        self._require_project(request)
        return web.Response(status=200)

    async def handle_output_file(self, request: web.Request) -> web.Response:
        """Output files, via the web origin (cookie) or pdfDownloadDomain (build id only)."""
        self._require_project(request)
        files = self.builds.get(request.match_info["build_id"], {})
        content = files.get(request.match_info["file_name"])
        if content is None:
            raise web.HTTPNotFound()
        content_type = "application/pdf" if request.match_info["file_name"].endswith(".pdf") else "text/plain"
        return web.Response(body=content, content_type=content_type)

    # -- socket.io 0.9 ----------------------------------------------------------------

    async def handle_socketio_handshake(self, request: web.Request) -> web.Response:
        """GET /socket.io/1/?projectId=..&t=.. -> "sid:heartbeat:close:transports".

        The session is only checked after the websocket connects (SessionSockets), like the
        real service; the handshake itself always succeeds.
        """
        session = self.sessions.get(request.cookies.get(SESSION_COOKIE_NAME, ""))
        user = None if session is None else self.users[session["user_id"]]
        sid = new_base64_id()
        affinity_cookie = secrets.token_hex(8)
        self.handshakes[sid] = Handshake(user, request.query.get("projectId"), affinity_cookie)
        heartbeat_timeout = max(1, round(self.heartbeat_timeout_s))
        response = web.Response(text=f"{sid}:{heartbeat_timeout}:{CLOSE_TIMEOUT_S}:websocket,xhr-polling", content_type="text/plain")
        response.set_cookie(AFFINITY_COOKIE_NAME, affinity_cookie, path="/", httponly=True)
        return response

    async def handle_socketio_websocket(self, request: web.Request) -> web.WebSocketResponse:
        """The websocket transport for one handshaken sid."""
        websocket = web.WebSocketResponse(autoping=True)
        await websocket.prepare(request)
        sid = request.match_info["sid"]
        handshake = self.handshakes.pop(sid, None)
        # A sid from another instance (or missing affinity cookie) is unknown here:
        # socket.io answers error "client not handshaken" with advice "reconnect".
        if handshake is None or request.cookies.get(AFFINITY_COOKIE_NAME) != handshake.affinity_cookie:
            await websocket.send_str("7:::1+0")
            await websocket.close()
            return websocket

        await websocket.send_str("1::")
        rejection = self._connection_rejection(handshake)
        if rejection is not None:
            await websocket.send_str("5:::" + to_json({"name": "connectionRejected", "args": [{"message": rejection}]}))
            await websocket.send_str("0::")
            await websocket.close()
            return websocket

        connection = Connection(sid, "P." + new_base64_id(), handshake.user, websocket, time.monotonic(), last_updated_at_ms=now_ms())
        self.connections[connection.public_id] = connection
        heartbeat_task = asyncio.get_running_loop().create_task(self._heartbeat_loop(connection))
        try:
            await self._emit(connection, "joinProjectResponse", {
                "publicId": connection.public_id,
                "project": self._project_view(),
                "permissionsLevel": "owner" if connection.user["_id"] == self.user_id else "readAndWrite",
                "protocolVersion": PROTOCOL_VERSION,
            })
            async for message in websocket:
                if message.type.name != "TEXT":
                    continue
                await self._handle_packet(connection, message.data)
        finally:
            heartbeat_task.cancel()
            await self._forget_connection(connection)
        return websocket

    def _connection_rejection(self, handshake: Handshake) -> str | None:
        """connectionRejected message of Router.js, or None to accept."""
        if self.reject_connections_with is not None:
            return self.reject_connections_with
        if handshake.user is None:
            return "invalid session"
        if not is_object_id(handshake.project_id):
            return "missing/bad ?projectId=... query flag on handshake"
        if handshake.project_id != self.project_id:
            return "project not found"
        return None

    def _project_view(self) -> dict:
        """joinProjectResponse.project (ProjectEditorHandler.buildProjectModelView)."""
        owner = dict(MAIN_USER, privileges="owner")
        member = dict(OTHER_USER, privileges="readAndWrite")
        return {
            "_id": self.project_id,
            "name": self.project_name,
            "rootDoc_id": self.root_doc_id,
            "mainBibliographyDoc_id": None,
            "rootFolder": [copy.deepcopy(self.root_folder)],
            "publicAccesLevel": "private",
            "dropboxEnabled": False,
            "compiler": "pdflatex",
            "description": "",
            "spellCheckLanguage": "en",
            "referenceFormat": None,
            "png2pdf": False,
            "deletedByExternalDataSource": False,
            "imageName": "texlive-full:2025.1",
            "owner": owner,
            "members": [member],
            "invites": [],
            "features": {
                "collaborators": -1,
                "versioning": True,
                "dropbox": False,
                "compileTimeout": 240,
                "compileGroup": COMPILE_GROUP,
                "templates": True,
                "references": True,
                "referencesSearch": True,
                "mendeley": False,
                "trackChanges": True,
                "trackChangesVisible": True,
                "symbolPalette": True,
            },
            "trackChangesState": False,
        }

    async def _heartbeat_loop(self, connection: Connection) -> None:
        """Send `2::` every interval; drop the transport if the client does not answer in time."""
        while True:
            await asyncio.sleep(self.heartbeat_interval_s)
            connection.heartbeat_received.clear()
            await self._send(connection, "2::")
            try:
                await asyncio.wait_for(connection.heartbeat_received.wait(), self.heartbeat_timeout_s)
            except TimeoutError:
                connection.closed = True
                await connection.websocket.close()
                return

    async def _forget_connection(self, connection: Connection) -> None:
        """leaveProject: tell the others this client is gone."""
        connection.closed = True
        if self.connections.pop(connection.public_id, None) is None:
            return
        await self.emit_to_all("clientTracking.clientDisconnected", connection.public_id)

    async def _send(self, connection: Connection, packet: str) -> None:
        if connection.closed or connection.websocket.closed:
            return
        await connection.websocket.send_str(packet)

    async def _emit(self, connection: Connection, name: str, *args) -> None:
        await self._send(connection, "5:::" + to_json({"name": name, "args": list(args)}))

    async def _disconnect(self, connection: Connection) -> None:
        """client.disconnect() for the root namespace: `0::`, then end the transport."""
        await self._send(connection, "0::")
        connection.closed = True
        await connection.websocket.close()

    def _disconnect_soon(self, connection: Connection) -> None:
        """Router._handleError: disconnect 100 ms after replying so the client sees the error."""

        async def disconnect_later():
            await asyncio.sleep(DISCONNECT_AFTER_ERROR_S)
            await self._disconnect(connection)

        self._spawn(disconnect_later())

    async def _handle_packet(self, connection: Connection, packet: str) -> None:
        """Decode one socket.io frame (socket.io lib/parser.js) and dispatch it."""
        match = SOCKET_IO_PACKET_PATTERN.match(packet)
        if match is None:
            return
        packet_type, packet_id, data_ack, _, data = match.groups()
        if packet_type == "0":
            connection.closed = True
            await connection.websocket.close()
            return
        if packet_type == "2":
            connection.heartbeat_received.set()
            return
        if packet_type != "5":
            return
        event = json.loads(data)
        args = event.get("args", [])
        callback = None
        if packet_id is not None and data_ack:
            callback = self._make_callback(connection, packet_id)
        elif packet_id is not None:
            # An id without '+': socket.io acks at once and the handler gets no callback.
            await self._send(connection, f"6:::{packet_id}")
        handlers = {
            "joinDoc": self._on_join_doc,
            "leaveDoc": self._on_leave_doc,
            "applyOtUpdate": self._on_apply_ot_update,
            "clientTracking.updatePosition": self._on_update_position,
            "clientTracking.getConnectedUsers": self._on_get_connected_users,
        }
        handler = handlers.get(event.get("name"))
        if handler is not None:
            await handler(connection, args, callback)

    def _make_callback(self, connection: Connection, packet_id: str):
        """Ack function: `6:::id` without args, `6:::id+[args]` with args."""

        async def callback(*args):
            if args:
                await self._send(connection, f"6:::{packet_id}+{to_json(list(args))}")
            else:
                await self._send(connection, f"6:::{packet_id}")

        return callback

    @staticmethod
    async def _invalid_arguments(callback) -> None:
        """Router._handleInvalidArguments: error to the callback if any, no disconnect."""
        if callback is not None:
            await callback({"message": "unexpected arguments"})

    async def _validation_error(self, connection: Connection, callback, message: str) -> None:
        await callback({"message": message})
        self._disconnect_soon(connection)

    # -- real-time event handlers ---------------------------------------------------------

    async def _on_join_doc(self, connection: Connection, args: list, callback) -> None:
        """joinDoc(docId[, fromVersion][, options], cb) -> cb(null, lines, v, ops, ranges, type, {canSkipLeaveDoc})."""
        if callback is None:
            return await self._invalid_arguments(callback)
        doc_id = args[0] if args else None
        if len(args) == 1:
            from_version, options = -1, {}
        elif len(args) == 2 and is_number(args[1]):
            from_version, options = args[1], {}
        elif len(args) == 2 and is_js_object(args[1]):
            from_version, options = -1, args[1]
        elif len(args) == 3 and is_number(args[1]) and is_js_object(args[2]):
            from_version, options = args[1], args[2]
        else:
            return await self._invalid_arguments(callback)
        message = validate_join_doc(doc_id, from_version, options)
        if message:
            return await self._validation_error(connection, callback, message)

        doc = self.docs.get(doc_id)
        if doc is None:
            return await callback({"message": GENERIC_REALTIME_ERROR})
        catch_up_ops = []
        if from_version != -1:
            first_kept_version = doc.ops[0]["v"] if doc.ops else doc.version
            if from_version < first_kept_version or from_version > doc.version:
                return await callback({"message": "doc updater could not load requested ops"})
            catch_up_ops = [copy.deepcopy(update) for update in doc.ops if update["v"] >= from_version]

        if doc.doc_type == "history-ot":
            if not options.get("supportsHistoryOT"):
                return await callback({"message": "client does not support history-ot"})
            lines = {"content": from_units(doc.units)}
        else:
            lines = [encode_for_websockets(line) for line in split_lines(doc.units)]
        ranges = copy.deepcopy(doc.ranges)
        if options.get("encodeRanges"):
            for comment in ranges.get("comments", []):
                comment["op"]["c"] = encode_for_websockets(comment["op"]["c"])
            for change in ranges.get("changes", []):
                for key in ("i", "d"):
                    if key in change["op"]:
                        change["op"][key] = encode_for_websockets(change["op"][key])
        connection.joined_doc_ids.add(doc_id)
        await callback(None, lines, doc.version, catch_up_ops, ranges, doc.doc_type, {"canSkipLeaveDoc": True})

    async def _on_leave_doc(self, connection: Connection, args: list, callback) -> None:
        """leaveDoc is a no-op that only acks (WebsocketController.leaveDoc)."""
        if callback is None:
            return await self._invalid_arguments(callback)
        if not args or not is_object_id(args[0]):
            return await self._validation_error(connection, callback, "Invalid ObjectId")
        await callback()

    async def _on_apply_ot_update(self, connection: Connection, args: list, callback) -> None:
        """applyOtUpdate(docId, update, cb): validate, ack (queued), then apply and broadcast."""
        if callback is None:
            return await self._invalid_arguments(callback)
        doc_id = args[0] if len(args) > 0 else None
        update = args[1] if len(args) > 1 else None
        message = validate_apply_ot_update(doc_id, update)
        if message:
            return await self._validation_error(connection, callback, message)
        if update.get("doc", doc_id) != doc_id:
            return await callback({"message": "update.doc must be identical to docId parameter in applyOtUpdate(docId, update)"})
        if doc_id not in connection.joined_doc_ids:
            # AuthorizationManager.assertClientCan*ProjectAndDoc: doc access comes from joinDoc.
            await callback({"message": "not authorized"})
            self._disconnect_soon(connection)
            return
        if any("\x00" in component.get(key, "") for component in update["op"] for key in ("i", "d", "c")):
            # DocumentUpdaterManager.queueChange rejects NUL characters; real-time disconnects.
            await callback({"message": GENERIC_REALTIME_ERROR})
            await self._disconnect(connection)
            return

        update["doc"] = doc_id
        update["op"] = units_in_op(update["op"])
        update.setdefault("meta", {})
        update["meta"]["source"] = connection.public_id
        update["meta"]["user_id"] = connection.user["_id"]
        await callback()
        try:
            await self._apply_update(doc_id, update)
        except UpdateError as error:
            await self.emit_ot_update_error(doc_id, str(error))

    async def _on_update_position(self, connection: Connection, args: list, callback) -> None:
        """clientTracking.updatePosition: store and broadcast clientUpdated to everyone (sender included)."""
        cursor_data = args[0] if args else None
        message = validate_cursor_data(cursor_data)
        if message:
            if callback is not None:
                await callback({"message": message})
            self._disconnect_soon(connection)
            return
        if cursor_data.get("doc_id") not in connection.joined_doc_ids:
            # assertClientCanViewProjectAndDoc fails -> silently ignored.
            if callback is not None:
                await callback()
            return
        user = connection.user
        connection.cursor = {"row": cursor_data.get("row"), "column": cursor_data.get("column"), "doc_id": cursor_data.get("doc_id")}
        connection.last_updated_at_ms = now_ms()
        broadcast = dict(cursor_data, id=connection.public_id, user_id=user["_id"], email=user["email"], name=display_name(user))
        if callback is not None:
            await callback()
        await self.emit_to_all("clientTracking.clientUpdated", broadcast)

    async def _on_get_connected_users(self, connection: Connection, args: list, callback) -> None:
        """clientTracking.getConnectedUsers: refresh broadcast, then the list after a delay."""
        if callback is None:
            return await self._invalid_arguments(callback)
        await self.emit_to_all("clientTracking.refresh")

        async def answer_later():
            await asyncio.sleep(self.client_refresh_delay_s)
            await callback(None, self._connected_users())

        self._spawn(answer_later())

    def _connected_users(self) -> list[dict]:
        """ConnectedUsersManager.getConnectedUsers entries (self included; the web filters it)."""
        users = []
        for connection in self.connections.values():
            user = connection.user
            entry = {
                "client_id": connection.public_id,
                "user_id": user["_id"],
                "first_name": user["first_name"],
                "last_name": user["last_name"],
                "email": user["email"],
                "last_updated_at": connection.last_updated_at_ms,
                "connected": True,
                "client_age": round(time.monotonic() - connection.connected_at_s),
            }
            if connection.cursor is not None:
                entry["cursorData"] = connection.cursor
            users.append(entry)
        return users

    # -- document-updater -------------------------------------------------------------------

    async def _apply_update(self, doc_id: str, update: dict) -> int:
        """Transform, apply and broadcast one update; return the version it was applied at.

        Follows UpdateManager.applyUpdate + sharejs server model.js + ShareJsUpdateManager:
        surrogates in inserts -> U+FFFD, 'Op at future version' / 'Op too old', transform
        against every op since update.v with side 'left', dupIfSource dedupe, hash check,
        ranges update, then otUpdateApplied ({v, doc} to the sender, full update to others).
        """
        doc = self.docs.get(doc_id)
        if doc is None:
            raise UpdateError(f"document not found: {doc_id}")
        if doc.doc_type != "sharejs-text-ot":
            raise UpdateError(f"OT type mismatch: doc is {doc.doc_type}, update is sharejs-text-ot")
        for component in update["op"]:
            if "i" in component:
                component["i"] = re.sub("[\ud800-\udfff]", "\ufffd", component["i"])

        incoming_version = update["v"]
        if incoming_version > doc.version:
            raise UpdateError("Op at future version")
        if incoming_version + MAX_OP_AGE < doc.version:
            raise UpdateError("Op too old")
        update["meta"]["ts"] = now_ms()

        concurrent_updates = [old for old in doc.ops if old["v"] >= incoming_version]
        if len(concurrent_updates) != doc.version - incoming_version:
            raise UpdateError("Internal error")
        for old_update in concurrent_updates:
            if old_update["meta"].get("source") in update.get("dupIfSource", []):
                # 'Op already submitted': ack the sender only, at the version it was applied.
                update["v"] = old_update["v"]
                update["dup"] = True
                await self._broadcast_update(update)
                return old_update["v"]
            try:
                update["op"] = ot.transform(update["op"], old_update["op"], "left")
            except ot.OtError as error:
                raise UpdateError(str(error)) from error
            update["v"] += 1

        try:
            new_units = ot.apply(doc.units, update["op"])
        except ot.OtError as error:
            message = str(error)
            raise UpdateError("Delete component does not match" if message.startswith("Delete component") else message) from error
        if len(new_units) > MAX_DOC_LENGTH_UNITS:
            raise UpdateError("Update takes doc over max doc size")
        if "hash" in update and incoming_version == doc.version and update["hash"] != self._share_js_hash(new_units):
            raise UpdateError("Invalid hash")

        doc.ranges = self._updated_ranges(doc.ranges, update, new_units)
        doc.units = new_units
        doc.version = update["v"] + 1
        doc.ops.append(copy.deepcopy(update))
        del doc.ops[:-MAX_KEPT_OPS]
        await self._broadcast_update(update)
        return update["v"]

    @staticmethod
    def _share_js_hash(units: str) -> str:
        """sha1('blob ' + UTF-16 length + '\\0' + UTF-8 content) (ShareJsUpdateManager._computeHash)."""
        digest = hashlib.sha1()
        digest.update(f"blob {len(units)}\x00".encode())
        digest.update(from_units(units).encode("utf-8"))
        return digest.hexdigest()

    @staticmethod
    def _updated_ranges(ranges: dict, update: dict, new_units: str) -> dict:
        """RangesManager.applyUpdate: run every component through the tracker, then validate."""
        tracker = RangesTracker(copy.deepcopy(ranges.get("changes", [])), copy.deepcopy(ranges.get("comments", [])))
        metadata = {"user_id": update["meta"]["user_id"]}  # the tracker stamps ts itself
        if "tc" in update["meta"]:
            metadata["tc"] = update["meta"]["tc"]
        try:
            for component in update["op"]:
                tracker.apply_op(dict(component), metadata)
            tracker.validate(new_units)
        except RangesError as error:
            raise UpdateError(str(error)) from error
        # RangesManager._getRanges keeps only non-empty lists.
        new_ranges = {}
        if tracker.changes:
            new_ranges["changes"] = tracker.changes
        if tracker.comments:
            new_ranges["comments"] = tracker.comments
        return new_ranges

    async def _broadcast_update(self, update: dict) -> None:
        """DocumentUpdaterController._applyUpdateFromDocumentUpdater."""
        source = update["meta"].get("source")
        for connection in list(self.connections.values()):
            if connection.public_id == source:
                if not self.hold_acks:
                    await self._emit(connection, "otUpdateApplied", {"v": update["v"], "doc": update["doc"]})
            elif not update.get("dup"):
                await self._emit(connection, "otUpdateApplied", update)


async def serve_forever(port: int) -> None:
    """Standalone mode for manual TUI testing."""
    cookie_dir = Path(tempfile.mkdtemp(prefix="fake-overleaf-"))
    server = FakeOverleaf(cookie_dir)
    await server.start(port=port)
    print(f"base URL:    {server.base_url}")
    print(f"project id:  {server.project_id}")
    print(f"cookie file: {server.cookie_file}")
    print(f"run:         overleaf-tui --server {server.base_url} --cookie-file {server.cookie_file} {server.project_id}")
    await asyncio.Event().wait()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the fake overleaf.com server.")
    parser.add_argument("--port", type=int, default=8765)
    arguments = parser.parse_args()
    try:
        asyncio.run(serve_forever(arguments.port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
