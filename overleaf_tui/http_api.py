"""HTTP side of the Overleaf web editor: session cookie, CSRF token, project list, compile, file operations.

Inputs : a server base URL (``https://www.overleaf.com``) and a cookie file holding the browser's Cookie
         header value for that site (``overleaf_session2=...; GCLB=...``, optionally prefixed "Cookie:").
Outputs: ``OverleafHttp`` whose ``session`` is shared with the socket.io transport.
Run    : ``http = await OverleafHttp.open(base_url, cookie_file)``; ``await http.close()`` when done.

Requests mirror what the web frontend sends (overleaf/overleaf main, cited per method). Every request
uses ``allow_redirects=False`` because a redirect to ``/login`` is how the server reports an expired
session for HTML and download routes; JSON routes answer 401 instead
(AuthenticationController.mjs ``requireLogin``: ``acceptsJson(req) ? 401 : redirect('/login')``).
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from html.parser import HTMLParser
from http.cookies import Morsel
from pathlib import Path

import aiohttp
from yarl import URL

SESSION_COOKIE_NAME = "overleaf_session2"
# Paths the web redirects logged-out users to (AuthenticationController._redirectToLoginOrRegisterPage).
LOGIN_PATHS = ("/login", "/register")
JSON_ACCEPT = "application/json"
HTML_ACCEPT = "text/html"
ANY_ACCEPT = "*/*"
# The web dashboard sorts by last update, newest first (ProjectListController.mjs _getProjects default).
PROJECT_LIST_SORT = {"by": "lastUpdated", "order": "desc"}
# Longest error body text kept in exception messages.
ERROR_BODY_PREVIEW_CHARS = 300


class SessionExpired(Exception):
    """The cookie no longer authenticates: login redirect, 401, or 403 on the dashboard."""


@dataclass
class ProjectSummary:
    """One row of the project dashboard (POST /api/project)."""

    id: str
    name: str
    owner_name: str
    last_updated: str  # ISO 8601, as the server sends it
    access_level: str  # owner | readWrite | review | readOnly | readAndWrite (token)
    archived: bool
    trashed: bool


@dataclass
class CompileResult:
    """Fields of the compile response needed to download outputs (types/compile.ts CompileResponseData)."""

    status: str
    output_files: list[dict]
    clsi_server_id: str | None
    compile_group: str | None
    pdf_download_domain: str | None
    raw: dict


class _MetaTagCollector(HTMLParser):
    """Collect the ``content`` of every ``<meta name="ol-*">`` tag as a plain string."""

    def __init__(self):
        super().__init__()
        self.values: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        attributes = dict(attrs)
        name = attributes.get("name")
        # The frontend's getMeta uses querySelector, so the first tag with a name wins.
        if name is None or not name.startswith("ol-") or name in self.values:
            return
        # HTMLParser already unescapes the pug-escaped attribute (&quot; &amp; ...).
        self.values[name] = attributes.get("content") or ""


def parse_meta_tags(page_html: str) -> dict[str, str]:
    """Return {meta name: raw content} for every ``ol-*`` meta tag; the identity metas are plain strings."""
    collector = _MetaTagCollector()
    collector.feed(page_html)
    collector.close()
    return collector.values


def read_cookie_file(cookie_file: Path) -> dict[str, str]:
    """Parse the Cookie header value stored in cookie_file into {name: value}, values kept verbatim."""
    text = cookie_file.read_text().strip()
    # Users often copy the whole DevTools header line, name included.
    if text.lower().startswith("cookie:"):
        text = text[len("cookie:") :].strip()
    cookies = {}
    for pair in text.split(";"):
        pair = pair.strip()
        if not pair:
            continue
        name, separator, value = pair.partition("=")
        if not separator:
            raise ValueError(f"{cookie_file}: '{pair}' is not name=value; expected a browser Cookie header")
        cookies[name.strip()] = value.strip()
    if not cookies:
        raise ValueError(f"{cookie_file} is empty; paste the Cookie header of an overleaf.com request into it")
    return cookies


def write_cookie_file(cookie_file: Path, cookie_header: str) -> None:
    """Atomically replace cookie_file with cookie_header, readable by the owner only (mode 600)."""
    # mkstemp creates the file with mode 600 in the same directory, so os.replace is atomic.
    descriptor, temporary_path = tempfile.mkstemp(dir=cookie_file.parent, prefix=".cookie-")
    with os.fdopen(descriptor, "w") as temporary_file:
        temporary_file.write(cookie_header + "\n")
        # Flush to disk before the rename so a crash cannot leave an empty cookie file behind.
        temporary_file.flush()
        os.fsync(temporary_file.fileno())
    os.replace(temporary_path, cookie_file)


def _verbatim_morsel(name: str, value: str) -> Morsel:
    """Build a cookie whose value is sent exactly as given (no http.cookies quoting)."""
    morsel = Morsel()
    morsel.set(name, value, value)
    morsel["path"] = "/"
    return morsel


def _expired_message(cookie_file: Path, reason: str) -> str:
    """Explain how to recover from an expired session."""
    return (
        f"Overleaf session is not valid ({reason}). Log in to Overleaf in a browser, copy the Cookie "
        f"request header of the /project page from DevTools, and save it to {cookie_file}."
    )


def _raise_for_failure(response: aiohttp.ClientResponse, body: bytes, cookie_file: Path, forbidden_means_expired: bool) -> None:
    """Raise SessionExpired for login redirects and 401, ClientResponseError for other failures.

    403 means expiry only on the dashboard: on project routes it is also the answer to missing
    permissions and to a bad CSRF token (ErrorController.mjs EBADCSRFTOKEN), so it stays an HTTP error.
    """
    if 300 <= response.status < 400:
        location = response.headers.get("Location", "")
        if URL(location).path in LOGIN_PATHS:
            raise SessionExpired(_expired_message(cookie_file, f"redirected to {location}"))
        raise aiohttp.ClientResponseError(
            response.request_info,
            response.history,
            status=response.status,
            message=f"unexpected redirect to {location}",
            headers=response.headers,
        )
    if response.status == 401 or (response.status == 403 and forbidden_means_expired):
        raise SessionExpired(_expired_message(cookie_file, f"HTTP {response.status}"))
    if response.status >= 400:
        body_preview = body[:ERROR_BODY_PREVIEW_CHARS].decode("utf-8", "replace")
        raise aiohttp.ClientResponseError(
            response.request_info,
            response.history,
            status=response.status,
            message=f"{response.reason}: {body_preview}",
            headers=response.headers,
        )


def _owner_name(project: dict) -> str:
    """Display name of the project owner; read-only token projects have no owner field."""
    owner = project.get("owner")
    if owner is None:
        return ""
    full_name = f"{owner.get('firstName') or ''} {owner.get('lastName') or ''}".strip()
    return full_name or owner.get("email", "")


def _output_query(result: CompileResult) -> dict[str, str]:
    """Query that routes output downloads to the CLSI server that ran the compile (output-files.ts L37-L48)."""
    query = {}
    if result.compile_group:
        query["compileGroup"] = result.compile_group
    if result.clsi_server_id:
        query["clsiserverid"] = result.clsi_server_id
    return query


class OverleafHttp:
    """Authenticated HTTP client for one Overleaf account; create with ``await OverleafHttp.open(...)``."""

    def __init__(self, base_url: str, cookie_file: Path):
        self.base_url = base_url.rstrip("/")
        self.cookie_file = cookie_file
        self.user_id = ""
        self.email = ""
        self.csrf_token = ""
        self._base_host = URL(self.base_url).raw_host
        self._saved_session_value: str | None = None
        # unsafe=True lets the jar keep cookies for IP hosts such as the 127.0.0.1 test server;
        # quote_cookie=False sends values verbatim like a browser (aiohttp would wrap "s%3A..=" in quotes).
        trace_config = aiohttp.TraceConfig()
        trace_config.on_request_end.append(self._on_request_end)
        self.session = aiohttp.ClientSession(
            cookie_jar=aiohttp.CookieJar(unsafe=True, quote_cookie=False), trace_configs=[trace_config]
        )
        # pdfDownloadDomain downloads must not carry the session cookie (the build id is the credential).
        self._cookieless_session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())

    @classmethod
    async def open(cls, base_url: str, cookie_file: Path) -> "OverleafHttp":
        """Load the cookie file, then read user id, email and CSRF token from the /project page."""
        cookies = read_cookie_file(cookie_file)
        http = cls(base_url, cookie_file)
        try:
            http._load_cookies(cookies)
            await http._read_identity()
        except BaseException:
            await http.close()
            raise
        return http

    def _load_cookies(self, cookies: dict[str, str]) -> None:
        """Put the file's cookies into the jar as host-only cookies of the base URL."""
        morsels = {name: _verbatim_morsel(name, value) for name, value in cookies.items()}
        self.session.cookie_jar.update_cookies(morsels, response_url=URL(self.base_url))
        self._saved_session_value = cookies.get(SESSION_COOKIE_NAME)

    async def _read_identity(self) -> None:
        """GET /project and read ol-user_id, ol-usersEmail, ol-csrfToken (layout-base.pug ``block meta``)."""
        async with self.session.get(
            self.base_url + "/project", headers={"Accept": HTML_ACCEPT}, allow_redirects=False
        ) as response:
            body = await response.read()
            _raise_for_failure(response, body, self.cookie_file, forbidden_means_expired=True)
        meta = parse_meta_tags(body.decode("utf-8"))
        user_id = meta.get("ol-user_id")
        if not user_id:
            raise SessionExpired(_expired_message(self.cookie_file, "/project page has no logged-in user"))
        self.user_id = user_id
        self.email = meta.get("ol-usersEmail", "")
        self.csrf_token = meta["ol-csrfToken"]

    async def _on_request_end(self, session, context, params: aiohttp.TraceRequestEndParams) -> None:
        """After any response from the base host, keep Set-Cookie updates and save a rotated session cookie.

        Overleaf may set the session cookie with ``Domain=.overleaf.com`` while the file's copy is
        host-only; the jar would then keep sending the stale host-only copy, so every cookie the base
        host sets is also stored host-only. This runs for the socket.io transport too (shared session).
        """
        if params.response.url.raw_host != self._base_host:
            return
        set_cookies = params.response.cookies
        if not set_cookies:
            return
        for name, morsel in set_cookies.items():
            host_only_morsel = morsel.copy()
            host_only_morsel["domain"] = ""
            self.session.cookie_jar.update_cookies({name: host_only_morsel}, response_url=params.response.url)
        self._save_cookies_if_session_rotated()

    def _save_cookies_if_session_rotated(self) -> None:
        """Write the jar's cookies back to the cookie file when overleaf_session2 changed."""
        jar_cookies = self.session.cookie_jar.filter_cookies(URL(self.base_url))
        session_morsel = jar_cookies.get(SESSION_COOKIE_NAME)
        if session_morsel is None or session_morsel.coded_value == self._saved_session_value:
            return
        cookie_header = "; ".join(f"{name}={morsel.coded_value}" for name, morsel in jar_cookies.items())
        write_cookie_file(self.cookie_file, cookie_header)
        self._saved_session_value = session_morsel.coded_value

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict | None = None,
        form: aiohttp.FormData | None = None,
        accept: str = JSON_ACCEPT,
    ) -> bytes:
        """Send one request to the web origin and return the body; raises on expiry or HTTP errors.

        Non-GET requests carry X-Csrf-Token like the web's fetch-json.ts; csurf checks every method but
        GET/HEAD/OPTIONS.
        """
        headers = {"Accept": accept}
        if method != "GET":
            headers["X-Csrf-Token"] = self.csrf_token
        async with self.session.request(
            method,
            self.base_url + path,
            params=params,
            json=json_body,
            data=form,
            headers=headers,
            allow_redirects=False,
        ) as response:
            body = await response.read()
            _raise_for_failure(response, body, self.cookie_file, forbidden_means_expired=False)
            return body

    async def list_projects(self) -> list[ProjectSummary]:
        """Return every project of the user, newest first, archived and trashed ones included (flagged).

        Sends what the web sends (``{sort}``, project-list/util/api.ts getProjects); the server returns all
        projects in one response ("TODO handle pagination", ProjectListController.mjs _sortAndPaginate).
        """
        page = json.loads(await self._send("POST", "/api/project", json_body={"sort": PROJECT_LIST_SORT}))
        projects = page["projects"]
        # Fail loudly if the server ever starts paginating instead of silently truncating the list.
        assert len(projects) == page["totalSize"], f"/api/project sent {len(projects)} of {page['totalSize']} projects"
        return [
            ProjectSummary(
                id=project["id"],
                name=project["name"],
                owner_name=_owner_name(project),
                last_updated=project["lastUpdated"],
                access_level=project["accessLevel"],
                archived=project["archived"],
                trashed=project["trashed"],
            )
            for project in projects
        ]

    async def compile(self, project_id: str, root_doc_id: str | None) -> CompileResult:
        """Run a compile with the body the web editor sends (pdf-preview/util/compiler.ts ``compile``)."""
        request_body = {
            "rootDoc_id": root_doc_id,
            "draft": False,
            "check": "silent",
            "incrementalCompilesEnabled": True,
            "stopOnFirstError": False,
        }
        data = json.loads(await self._send("POST", f"/project/{project_id}/compile", json_body=request_body))
        # Statuses such as "too-recently-compiled" come without output files.
        return CompileResult(
            status=data["status"],
            output_files=data.get("outputFiles", []),
            clsi_server_id=data.get("clsiServerId"),
            compile_group=data.get("compileGroup"),
            pdf_download_domain=data.get("pdfDownloadDomain"),
            raw=data,
        )

    async def fetch_output(self, project_id: str, result: CompileResult, file_path: str) -> bytes:
        """Download one compile output file ("output.pdf", "output.log") following the web's buildURL.

        With a build id and pdfDownloadDomain the file comes from the compiles domain without cookies
        (output-files.ts buildURL: "The build id is used implicitly for access control"); otherwise it
        goes through the web origin with the session cookie. Both carry compileGroup/clsiserverid so the
        request reaches the CLSI server that holds the build (Overleaf-Workshop base.ts L757-L803).
        """
        output_file = None
        for candidate in result.output_files:
            if candidate["path"] == file_path:
                output_file = candidate
                break
        if output_file is None:
            raise KeyError(f"compile of project {project_id} produced no {file_path}")
        query = _output_query(result)
        if output_file.get("build") and result.pdf_download_domain:
            url = result.pdf_download_domain + output_file["url"]
            async with self._cookieless_session.get(url, params=query) as response:
                response.raise_for_status()
                return await response.read()
        return await self._send("GET", output_file["url"], params=query, accept=ANY_ACCEPT)

    async def stop_compile(self, project_id: str, result: CompileResult | None) -> None:
        """Stop the running compile on the CLSI server of the last compile (compiler.ts stopCompile)."""
        query = {}
        if result is not None and result.clsi_server_id:
            query["clsiserverid"] = result.clsi_server_id
        await self._send("POST", f"/project/{project_id}/compile/stop", params=query)

    async def create_doc(self, project_id: str, parent_folder_id: str, name: str) -> dict:
        """Create an empty document; returns the doc entity (EditorHttpController.mjs addDoc)."""
        body = {"name": name, "parent_folder_id": parent_folder_id}
        return json.loads(await self._send("POST", f"/project/{project_id}/doc", json_body=body))

    async def create_folder(self, project_id: str, parent_folder_id: str, name: str) -> dict:
        """Create a folder; returns the folder entity (EditorHttpController.mjs addFolder)."""
        body = {"name": name, "parent_folder_id": parent_folder_id}
        return json.loads(await self._send("POST", f"/project/{project_id}/folder", json_body=body))

    async def upload_file(self, project_id: str, folder_id: str, local_path: Path) -> dict:
        """Upload a local file into folder_id, replacing a same-named entity; returns the JSON reply.

        Matches the web uploader: field ``qqfile`` plus ``name`` (file-tree-upload-doc.tsx XHRUpload,
        ProjectUploadController.mjs uploadFile, which calls addEntity with replace=true).
        """
        form = aiohttp.FormData()
        form.add_field("name", local_path.name)
        form.add_field("qqfile", local_path.read_bytes(), filename=local_path.name)
        reply = json.loads(
            await self._send("POST", f"/project/{project_id}/upload", params={"folder_id": folder_id}, form=form)
        )
        if not reply.get("success"):
            raise RuntimeError(f"upload of {local_path.name} failed: {reply.get('error')}")
        return reply

    async def rename_entity(self, project_id: str, entity_type: str, entity_id: str, new_name: str) -> None:
        """Rename a doc, file or folder (EditorRouter.mjs ``/:entity_type/:entity_id/rename``, 204)."""
        path = f"/project/{project_id}/{entity_type}/{entity_id}/rename"
        await self._send("POST", path, json_body={"name": new_name})

    async def move_entity(self, project_id: str, entity_type: str, entity_id: str, folder_id: str) -> None:
        """Move a doc, file or folder into folder_id (EditorRouter.mjs ``.../move``, 204)."""
        path = f"/project/{project_id}/{entity_type}/{entity_id}/move"
        await self._send("POST", path, json_body={"folder_id": folder_id})

    async def delete_entity(self, project_id: str, entity_type: str, entity_id: str) -> None:
        """Delete a doc, file or folder (EditorRouter.mjs DELETE ``/project/:id/<type>/:entity_id``, 204)."""
        await self._send("DELETE", f"/project/{project_id}/{entity_type}/{entity_id}")

    async def download_doc(self, project_id: str, doc_id: str) -> str:
        """Return the document's current text (document-updater lines joined by newlines)."""
        body = await self._send("GET", f"/Project/{project_id}/doc/{doc_id}/download", accept=ANY_ACCEPT)
        return body.decode("utf-8")

    async def download_file(self, project_id: str, file_id: str) -> bytes:
        """Return the bytes of a binary project file (FileStoreController.mjs getFile)."""
        return await self._send("GET", f"/Project/{project_id}/file/{file_id}", accept=ANY_ACCEPT)

    async def get_threads(self, project_id: str) -> dict:
        """Return the comment threads of the project, {thread_id: thread} (review-panel threads-context.tsx)."""
        return json.loads(await self._send("GET", f"/project/{project_id}/threads"))

    async def close(self) -> None:
        """Close both HTTP sessions."""
        await self.session.close()
        await self._cookieless_session.close()
