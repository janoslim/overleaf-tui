"""Tests for overleaf_tui.http_api against small in-process aiohttp servers that mimic overleaf.com routes.

The servers check what the real web server checks (session cookie, X-Csrf-Token on non-GET, Accept-based
401 vs /login redirect) and record requests so the client's wire format can be asserted.
Run: .venv/bin/python -m pytest tests/test_http_api.py -q
"""

import json
import stat
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from yarl import URL

from overleaf_tui.compile_log import parse_latex_log
from overleaf_tui.http_api import OverleafHttp, SessionExpired, parse_meta_tags

# A session value with characters http.cookies would quote; it must reach the server verbatim.
VALID_SESSION = "s%3Aabc.def/ghi=jk"
ROTATED_SESSION = "s%3Arotated.value"
CSRF_TOKEN = "tok&en\"1"
USER_ID = "5f0c0ffee0c0ffee0c0ffee0"
PROJECT_ID = "6a0000000000000000000001"
BUILD_ID = "18c0a0b0c0d-1234567890abcdef"
PROJECT_PAGE_HTML = f"""<!DOCTYPE html><html><head>
<meta name="ol-csrfToken" content="tok&amp;en&quot;1">
<meta name="ol-usersEmail" content="me@example.com">
<meta name="ol-ab" data-type="json" content="{{}}">
<meta name="ol-user_id" content="{USER_ID}">
<meta name="ol-ExposedSettings" data-type="json" content="{{&quot;siteUrl&quot;:&quot;https://www.overleaf.com&quot;}}">
<meta name="ol-isManagedAccount" data-type="boolean">
</head><body></body></html>"""


class OverleafStub:
    """Minimal overleaf.com stand-in; set ``rotate_session`` to make /project rotate the session cookie."""

    def __init__(self):
        self.requests: list[dict] = []
        self.session_value = VALID_SESSION
        self.rotate_session = False
        self.pdf_download_domain: str | None = None
        self.rename_status = 204

    def build_app(self) -> web.Application:
        app = web.Application(middlewares=[self.auth_middleware])
        app.router.add_get("/project", self.project_page)
        app.router.add_post("/project/{project_id}/compile", self.compile)
        app.router.add_post("/project/{project_id}/compile/stop", self.no_content)
        app.router.add_get("/project/{project_id}/user/{user_id}/build/{build_id}/output/{name}", self.output)
        app.router.add_post("/project/{project_id}/doc", self.add_entity)
        app.router.add_post("/project/{project_id}/folder", self.add_entity)
        app.router.add_post("/project/{project_id}/upload", self.upload)
        app.router.add_post("/project/{project_id}/{entity_type}/{entity_id}/rename", self.rename)
        app.router.add_post("/project/{project_id}/{entity_type}/{entity_id}/move", self.no_content)
        app.router.add_delete("/project/{project_id}/{entity_type}/{entity_id}", self.no_content)
        app.router.add_get("/Project/{project_id}/doc/{doc_id}/download", self.download_doc)
        app.router.add_get("/Project/{project_id}/file/{file_id}", self.download_file)
        app.router.add_get("/project/{project_id}/threads", self.threads)
        return app

    @web.middleware
    async def auth_middleware(self, request: web.Request, handler):
        """Record the request, then apply requireLogin and csurf the way the web server does."""
        # Multipart bodies are left unread so the upload handler can parse them.
        body = b"" if request.content_type == "multipart/form-data" else await request.read()
        self.requests.append(
            {
                "method": request.method,
                "path": request.path,
                "query": dict(request.query),
                "headers": dict(request.headers),
                "body": body,
            }
        )
        if f"overleaf_session2={self.session_value}" not in request.headers.get("Cookie", ""):
            if request.headers.get("Accept") == "application/json":
                raise web.HTTPUnauthorized()
            raise web.HTTPFound("/login?")
        if request.method != "GET" and request.headers.get("X-Csrf-Token") != CSRF_TOKEN:
            raise web.HTTPForbidden()
        return await handler(request)

    async def project_page(self, request: web.Request) -> web.Response:
        response = web.Response(text=PROJECT_PAGE_HTML, content_type="text/html")
        if self.rotate_session:
            self.session_value = ROTATED_SESSION
            response.headers.add("Set-Cookie", f"overleaf_session2={ROTATED_SESSION}; Path=/; HttpOnly")
        return response

    async def compile(self, request: web.Request) -> web.Response:
        project_id = request.match_info["project_id"]
        output_files = [
            {
                "path": name,
                "url": f"/project/{project_id}/user/{USER_ID}/build/{BUILD_ID}/output/{name}",
                "type": name.split(".")[-1],
                "build": BUILD_ID,
            }
            for name in ("output.pdf", "output.log")
        ]
        response = {
            "status": "success",
            "outputFiles": output_files,
            "compileGroup": "standard",
            "clsiServerId": "clsi-42",
        }
        if self.pdf_download_domain:
            response["pdfDownloadDomain"] = self.pdf_download_domain
        return web.json_response(response)

    async def output(self, request: web.Request) -> web.Response:
        return web.Response(body=f"web:{request.match_info['name']}".encode())

    async def add_entity(self, request: web.Request) -> web.Response:
        body = json.loads(self.requests[-1]["body"])
        return web.json_response({"_id": "new-entity-id", "name": body["name"]})

    async def upload(self, request: web.Request) -> web.Response:
        form = await request.post()
        uploaded = form["qqfile"]
        self.requests[-1]["fields"] = {"name": form["name"], "qqfile": (uploaded.filename, uploaded.file.read())}
        return web.json_response({"success": True, "entity_id": "uploaded-id", "entity_type": "file"})

    async def rename(self, request: web.Request) -> web.Response:
        return web.Response(status=self.rename_status)

    async def no_content(self, request: web.Request) -> web.Response:
        return web.Response(status=204)

    async def download_doc(self, request: web.Request) -> web.Response:
        return web.Response(text="\\section{소개}\nHello 😀\n", content_type="text/plain")

    async def download_file(self, request: web.Request) -> web.Response:
        return web.Response(body=b"\x89PNG\r\n\x1a\n")

    async def threads(self, request: web.Request) -> web.Response:
        return web.json_response({"thread-1": {"messages": [{"id": "m1", "content": "hi"}]}})


class CompilesDomainStub:
    """Stand-in for the pdfDownloadDomain host; records whether cookies were sent."""

    def __init__(self):
        self.requests: list[dict] = []

    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/zone/project/{project_id}/user/{user_id}/build/{build_id}/output/{name}", self.output)
        return app

    async def output(self, request: web.Request) -> web.Response:
        self.requests.append({"path": request.path, "query": dict(request.query), "headers": dict(request.headers)})
        return web.Response(body=f"cdn:{request.match_info['name']}".encode())


@pytest.fixture
async def overleaf_stub():
    stub = OverleafStub()
    server = TestServer(stub.build_app(), host="127.0.0.1")
    await server.start_server()
    stub.base_url = str(server.make_url("")).rstrip("/")
    yield stub
    await server.close()


@pytest.fixture
def cookie_file(tmp_path: Path) -> Path:
    path = tmp_path / "cookie"
    path.write_text(f"Cookie: overleaf_session2={VALID_SESSION}; GCLB=CPabc\n")
    return path


@pytest.fixture
async def http(overleaf_stub, cookie_file):
    client = await OverleafHttp.open(overleaf_stub.base_url, cookie_file)
    yield client
    await client.close()


def test_parse_meta_tags_reads_plain_identity_metas():
    meta = parse_meta_tags(PROJECT_PAGE_HTML)
    assert meta["ol-csrfToken"] == CSRF_TOKEN
    assert meta["ol-user_id"] == USER_ID
    assert meta["ol-usersEmail"] == "me@example.com"


async def test_open_reads_identity_and_sends_cookie_verbatim(overleaf_stub, http):
    assert (http.user_id, http.email, http.csrf_token) == (USER_ID, "me@example.com", CSRF_TOKEN)
    cookie_header = overleaf_stub.requests[0]["headers"]["Cookie"]
    assert f"overleaf_session2={VALID_SESSION}" in cookie_header
    assert "GCLB=CPabc" in cookie_header


async def test_expired_cookie_raises_session_expired_with_instructions(overleaf_stub, cookie_file):
    overleaf_stub.session_value = "a-newer-session"
    with pytest.raises(SessionExpired, match=str(cookie_file)):
        await OverleafHttp.open(overleaf_stub.base_url, cookie_file)


async def test_expiry_on_json_route_is_session_expired(overleaf_stub, http):
    overleaf_stub.session_value = "a-newer-session"
    with pytest.raises(SessionExpired):
        await http.get_threads(PROJECT_ID)


async def test_expiry_on_download_route_follows_no_redirect(overleaf_stub, http):
    overleaf_stub.session_value = "a-newer-session"
    with pytest.raises(SessionExpired, match="/login"):
        await http.download_doc(PROJECT_ID, "doc-1")


async def test_forbidden_on_project_route_is_plain_http_error(overleaf_stub, http):
    overleaf_stub.rename_status = 403
    with pytest.raises(aiohttp.ClientResponseError) as error:
        await http.rename_entity(PROJECT_ID, "doc", "doc-1", "b.tex")
    assert error.value.status == 403


async def test_rotated_session_cookie_is_written_back_and_used(overleaf_stub, http, cookie_file):
    overleaf_stub.rotate_session = True
    await http._read_identity()
    saved_header = cookie_file.read_text().strip()
    assert f"overleaf_session2={ROTATED_SESSION}" in saved_header
    assert "GCLB=CPabc" in saved_header
    assert stat.S_IMODE(cookie_file.stat().st_mode) == 0o600
    # The next request authenticates with the rotated value, and a new client can start from the file.
    await http.get_threads(PROJECT_ID)
    second_client = await OverleafHttp.open(overleaf_stub.base_url, cookie_file)
    await second_client.close()


async def test_compile_sends_web_body_and_fetches_through_web_origin(overleaf_stub, http):
    result = await http.compile(PROJECT_ID, "root-doc-id")
    compile_request = overleaf_stub.requests[-1]
    assert json.loads(compile_request["body"]) == {
        "rootDoc_id": "root-doc-id",
        "draft": False,
        "check": "silent",
        "incrementalCompilesEnabled": True,
        "stopOnFirstError": False,
    }
    assert (result.status, result.clsi_server_id, result.compile_group) == ("success", "clsi-42", "standard")

    log_bytes = await http.fetch_output(PROJECT_ID, result, "output.log")
    assert log_bytes == b"web:output.log"
    output_request = overleaf_stub.requests[-1]
    assert output_request["query"] == {"compileGroup": "standard", "clsiserverid": "clsi-42"}
    assert f"overleaf_session2={VALID_SESSION}" in output_request["headers"]["Cookie"]

    await http.stop_compile(PROJECT_ID, result)
    assert overleaf_stub.requests[-1]["query"] == {"clsiserverid": "clsi-42"}


async def test_pdf_download_domain_is_fetched_without_cookies(overleaf_stub, http):
    compiles_domain = CompilesDomainStub()
    server = TestServer(compiles_domain.build_app(), host="127.0.0.1")
    await server.start_server()
    try:
        # Same IP as the web stub, so only the explicit cookieless session keeps the cookie off.
        overleaf_stub.pdf_download_domain = str(server.make_url("/zone"))
        result = await http.compile(PROJECT_ID, None)
        pdf_bytes = await http.fetch_output(PROJECT_ID, result, "output.pdf")
    finally:
        await server.close()
    assert pdf_bytes == b"cdn:output.pdf"
    request = compiles_domain.requests[0]
    assert request["path"] == f"/zone/project/{PROJECT_ID}/user/{USER_ID}/build/{BUILD_ID}/output/output.pdf"
    assert request["query"] == {"compileGroup": "standard", "clsiserverid": "clsi-42"}
    assert "Cookie" not in request["headers"]


async def test_file_operations_wire_format(overleaf_stub, http, tmp_path):
    created_doc = await http.create_doc(PROJECT_ID, "folder-1", "new.tex")
    assert created_doc["_id"] == "new-entity-id"
    assert json.loads(overleaf_stub.requests[-1]["body"]) == {"name": "new.tex", "parent_folder_id": "folder-1"}

    await http.create_folder(PROJECT_ID, "folder-1", "figures")
    assert overleaf_stub.requests[-1]["path"] == f"/project/{PROJECT_ID}/folder"

    await http.rename_entity(PROJECT_ID, "file", "file-1", "b.png")
    assert overleaf_stub.requests[-1]["path"] == f"/project/{PROJECT_ID}/file/file-1/rename"
    assert json.loads(overleaf_stub.requests[-1]["body"]) == {"name": "b.png"}

    await http.move_entity(PROJECT_ID, "folder", "folder-2", "folder-1")
    assert json.loads(overleaf_stub.requests[-1]["body"]) == {"folder_id": "folder-1"}

    await http.delete_entity(PROJECT_ID, "doc", "doc-9")
    deleted = overleaf_stub.requests[-1]
    assert (deleted["method"], deleted["path"]) == ("DELETE", f"/project/{PROJECT_ID}/doc/doc-9")
    assert deleted["headers"]["X-Csrf-Token"] == CSRF_TOKEN

    local_file = tmp_path / "plot.png"
    local_file.write_bytes(b"\x89PNG data")
    reply = await http.upload_file(PROJECT_ID, "folder-1", local_file)
    assert reply["entity_id"] == "uploaded-id"
    upload_request = overleaf_stub.requests[-1]
    assert upload_request["query"] == {"folder_id": "folder-1"}
    assert upload_request["fields"]["name"] == "plot.png"
    assert upload_request["fields"]["qqfile"] == ("plot.png", b"\x89PNG data")


async def test_downloads_and_threads(http):
    assert await http.download_doc(PROJECT_ID, "doc-1") == "\\section{소개}\nHello 😀\n"
    assert await http.download_file(PROJECT_ID, "file-1") == b"\x89PNG\r\n\x1a\n"
    assert await http.get_threads(PROJECT_ID) == {"thread-1": {"messages": [{"id": "m1", "content": "hi"}]}}


async def test_domain_scoped_session_cookie_replaces_host_only_copy(cookie_file):
    """overleaf.com may set the session with Domain=.overleaf.com; the stale host-only copy must not win."""
    client = OverleafHttp("https://www.overleaf.com", cookie_file)
    try:
        client._load_cookies({"overleaf_session2": VALID_SESSION, "GCLB": "CPabc"})
        response_url = URL("https://www.overleaf.com/project")
        set_cookie_header = f"overleaf_session2={ROTATED_SESSION}; Domain=.overleaf.com; Path=/; Secure; HttpOnly"
        # aiohttp stores the response's cookies before trace callbacks run; replay both steps offline.
        client.session.cookie_jar.update_cookies_from_headers([set_cookie_header], response_url)
        fake_response = SimpleNamespace(url=response_url, cookies=SimpleCookie(set_cookie_header))
        await client._on_request_end(client.session, None, SimpleNamespace(response=fake_response))
        sent_cookies = client.session.cookie_jar.filter_cookies(response_url)
        assert sent_cookies["overleaf_session2"].value == ROTATED_SESSION
        assert f"overleaf_session2={ROTATED_SESSION}" in cookie_file.read_text()
    finally:
        await client.close()


async def test_end_to_end_against_fake_overleaf(fake_overleaf, tmp_path):
    """Whole HTTP flow against the shared fake server (tests/fake_overleaf.py)."""
    client = await OverleafHttp.open(fake_overleaf.base_url, fake_overleaf.cookie_file)
    try:
        assert client.user_id == fake_overleaf.user_id

        # Project list and session rotation write-back.
        new_session = fake_overleaf.rotate_session()
        await client._read_identity()
        assert f"overleaf_session2={new_session}" in fake_overleaf.cookie_file.read_text()
        projects = await client.list_projects()
        assert fake_overleaf.project_id in [project.id for project in projects]

        # Compile, fetch the log from pdfDownloadDomain and locate the error in the intro file.
        project_id = fake_overleaf.project_id
        result = await client.compile(project_id, fake_overleaf.doc_ids["main.tex"])
        log_text = (await client.fetch_output(project_id, result, "output.log")).decode("utf-8")
        errors = [entry for entry in parse_latex_log(log_text) if entry.level == "error"]
        assert (errors[0].file, errors[0].line) == ("sections/intro.tex", 3)
        assert (await client.fetch_output(project_id, result, "output.pdf")).startswith(b"%PDF")

        # File operations and downloads.
        root_folder_id = fake_overleaf.folder_ids[""]
        created_doc = await client.create_doc(project_id, root_folder_id, "notes.tex")
        await client.rename_entity(project_id, "doc", created_doc["_id"], "notes2.tex")
        await client.move_entity(project_id, "doc", created_doc["_id"], fake_overleaf.folder_ids["sections"])
        assert await client.download_doc(project_id, created_doc["_id"]) == ""
        await client.delete_entity(project_id, "doc", created_doc["_id"])
        local_file = tmp_path / "plot.png"
        local_file.write_bytes(b"\x89PNG upload")
        uploaded = await client.upload_file(project_id, root_folder_id, local_file)
        assert await client.download_file(project_id, uploaded["entity_id"]) == b"\x89PNG upload"
        assert fake_overleaf.thread_id in await client.get_threads(project_id)
    finally:
        await client.close()
