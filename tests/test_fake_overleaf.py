"""Raw-protocol tests of the fake overleaf.com server (tests/fake_overleaf.py).

They speak socket.io 0.9 frames and HTTP directly (no overleaf_tui client code) so the fake
can be trusted when the real clients are tested against it.
Run: .venv/bin/python -m pytest tests/test_fake_overleaf.py -q
"""

import asyncio
import json
import re

import aiohttp
from yarl import URL

from tests.fake_overleaf import MAIN_TEX, SESSION_COOKIE_NAME

RECEIVE_TIMEOUT_S = 5.0
MAIN_TEX_VERSION = 42  # seeded version of main.tex


def unpack_latin1(packed: str) -> str:
    """Undo joinDoc's `unescape(encodeURIComponent(line))` packing."""
    return packed.encode("latin-1").decode("utf-8")


def new_session(base_url: str, cookie_value: str) -> aiohttp.ClientSession:
    """Client session whose cookie jar holds the session cookie (and later GCLB)."""
    jar = aiohttp.CookieJar(unsafe=True)
    jar.update_cookies({SESSION_COOKIE_NAME: cookie_value}, URL(base_url))
    return aiohttp.ClientSession(cookie_jar=jar)


class RawSocketIoClient:
    """Minimal socket.io 0.9 client: frames in, frames out, heartbeats answered."""

    def __init__(self, websocket: aiohttp.ClientWebSocketResponse, handshake_text: str):
        self.websocket = websocket
        self.handshake_text = handshake_text
        self.unread_packets: list[str] = []
        self.last_packet_id = 0
        self.closed = False

    @classmethod
    async def connect(cls, session: aiohttp.ClientSession, base_url: str, project_id: str | None) -> "RawSocketIoClient":
        """Handshake GET, then the websocket transport for the returned sid."""
        query = {"t": "1764720000000"}
        if project_id is not None:
            query["projectId"] = project_id
        async with session.get(f"{base_url}/socket.io/1/", params=query) as response:
            handshake_text = await response.text()
        sid = handshake_text.split(":")[0]
        websocket_url = base_url.replace("http://", "ws://") + f"/socket.io/1/websocket/{sid}"
        websocket = await session.ws_connect(websocket_url, params=query)
        return cls(websocket, handshake_text)

    async def _read_packet(self) -> str | None:
        """Next non-heartbeat frame; None once the transport closed."""
        while True:
            message = await asyncio.wait_for(self.websocket.receive(), RECEIVE_TIMEOUT_S)
            if message.type != aiohttp.WSMsgType.TEXT:
                self.closed = True
                return None
            if message.data == "2::":
                await self.websocket.send_str("2::")
                continue
            return message.data

    async def next_packet(self, predicate) -> str | None:
        """First packet (unread ones first) matching `predicate`; others stay unread."""
        for packet in self.unread_packets:
            if predicate(packet):
                self.unread_packets.remove(packet)
                return packet
        while True:
            packet = await self._read_packet()
            if packet is None or predicate(packet):
                return packet
            self.unread_packets.append(packet)

    async def next_event(self, name: str) -> list:
        """Arguments of the next server event called `name`."""

        def is_wanted_event(packet: str) -> bool:
            return packet.startswith("5:::") and json.loads(packet[4:])["name"] == name

        packet = await self.next_packet(is_wanted_event)
        assert packet is not None, f"connection closed while waiting for {name}"
        return json.loads(packet[4:])["args"]

    async def emit(self, name: str, *args) -> str:
        """Send an event that expects a data ack; return the packet id."""
        self.last_packet_id += 1
        packet_id = str(self.last_packet_id)
        await self.websocket.send_str(f"5:{packet_id}+::" + json.dumps({"name": name, "args": list(args)}))
        return packet_id

    async def call(self, name: str, *args) -> list:
        """Emit and return the ack arguments ([] for a bare ack)."""
        packet_id = await self.emit(name, *args)
        packet = await self.next_packet(lambda candidate: re.match(rf"^6:::{packet_id}(\+|$)", candidate) is not None)
        assert packet is not None, f"connection closed while waiting for ack of {name}"
        _, _, data = packet.partition("+")
        return json.loads(data) if data else []

    async def wait_closed(self) -> list[str]:
        """Read until the transport closes; return the packets received on the way."""
        packets = list(self.unread_packets)
        while True:
            packet = await self._read_packet()
            if packet is None:
                return packets
            packets.append(packet)


async def connect_joined(session, fake) -> tuple[RawSocketIoClient, dict]:
    """Connect to the seeded project; return the client and joinProjectResponse."""
    client = await RawSocketIoClient.connect(session, fake.base_url, fake.project_id)
    assert await client.next_packet(lambda packet: True) == "1::"
    (response,) = await client.next_event("joinProjectResponse")
    return client, response


# ---------------------------------------------------------------------------
# socket.io connection
# ---------------------------------------------------------------------------


async def test_handshake_and_join_project_response(fake_overleaf):
    async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session:
        client, response = await connect_joined(session, fake_overleaf)

        assert re.match(r"^[\w-]+:5:60:websocket,xhr-polling$", client.handshake_text)
        assert response["publicId"].startswith("P.")
        assert response["permissionsLevel"] == "owner"
        assert response["protocolVersion"] == 2
        project = response["project"]
        assert project["_id"] == fake_overleaf.project_id
        assert project["rootDoc_id"] == fake_overleaf.doc_ids["main.tex"]
        (root_folder,) = project["rootFolder"]
        assert sorted(doc["name"] for doc in root_folder["docs"]) == ["legacy-history.tex", "main.tex"]
        assert root_folder["folders"][0]["docs"] == [{"_id": fake_overleaf.doc_ids["sections/intro.tex"], "name": "intro.tex"}]
        assert set(root_folder["fileRefs"][0]) == {"_id", "name", "linkedFileData", "created", "hash"}


async def test_server_sends_heartbeats(fake_overleaf):
    async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session:
        client, _ = await connect_joined(session, fake_overleaf)
        message = await asyncio.wait_for(client.websocket.receive(), RECEIVE_TIMEOUT_S)
        assert message.data == "2::"


async def test_bad_project_id_is_rejected(fake_overleaf):
    async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session:
        client = await RawSocketIoClient.connect(session, fake_overleaf.base_url, "not-an-object-id")
        packets = await client.wait_closed()
    assert packets[0] == "1::"
    assert json.loads(packets[1][4:]) == {
        "name": "connectionRejected",
        "args": [{"message": "missing/bad ?projectId=... query flag on handshake"}],
    }
    assert packets[2] == "0::"


async def test_invalid_session_is_rejected(fake_overleaf):
    async with new_session(fake_overleaf.base_url, "s%3Aexpired.cookie") as session:
        client = await RawSocketIoClient.connect(session, fake_overleaf.base_url, fake_overleaf.project_id)
        packets = await client.wait_closed()
    assert json.loads(packets[1][4:])["args"] == [{"message": "invalid session"}]


async def test_websocket_needs_the_handshake_affinity_cookie(fake_overleaf):
    async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session:
        async with session.get(f"{fake_overleaf.base_url}/socket.io/1/", params={"projectId": fake_overleaf.project_id}) as response:
            sid = (await response.text()).split(":")[0]
        # A second session without the GCLB cookie models hitting another instance.
        async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as other_session:
            websocket = await other_session.ws_connect(fake_overleaf.base_url.replace("http", "ws") + f"/socket.io/1/websocket/{sid}")
            message = await websocket.receive()
            assert message.data == "7:::1+0"
            await websocket.close()


# ---------------------------------------------------------------------------
# joinDoc
# ---------------------------------------------------------------------------


async def test_join_doc_packs_lines_and_ranges_as_latin1(fake_overleaf):
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session:
        client, _ = await connect_joined(session, fake_overleaf)
        error, lines, version, ops, ranges, doc_type, flags = await client.call("joinDoc", main_id, {"encodeRanges": True, "supportsHistoryOT": False})

    assert error is None
    assert [unpack_latin1(line) for line in lines] == MAIN_TEX.split("\n")
    assert all(ord(character) < 256 for line in lines for character in line)
    assert version == MAIN_TEX_VERSION and ops == [] and doc_type == "sharejs-text-ot"
    assert flags == {"canSkipLeaveDoc": True}
    (comment,) = ranges["comments"]
    assert unpack_latin1(comment["op"]["c"]) == "안녕하세요"
    assert comment["op"]["t"] == fake_overleaf.thread_id
    (change,) = ranges["changes"]
    assert change["op"]["i"] == "Overleaf TUI"
    # Positions count UTF-16 units: the non-BMP 𝔸 on line 6 occupies two of them.
    assert change["op"]["p"] == MAIN_TEX.index("Overleaf TUI")


async def test_join_doc_rejects_history_ot_without_support(fake_overleaf):
    async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session:
        client, _ = await connect_joined(session, fake_overleaf)
        result = await client.call("joinDoc", fake_overleaf.doc_ids["legacy-history.tex"], {"encodeRanges": True})
    assert result == [{"message": "client does not support history-ot"}]


async def test_join_doc_unknown_option_disconnects(fake_overleaf):
    async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session:
        client, _ = await connect_joined(session, fake_overleaf)
        result = await client.call("joinDoc", fake_overleaf.doc_ids["main.tex"], {"encodeRanges": True, "bogus": 1})
        packets = await client.wait_closed()
    assert result == [{"message": 'Unrecognized key: "bogus"'}]
    assert "0::" in packets


# ---------------------------------------------------------------------------
# applyOtUpdate
# ---------------------------------------------------------------------------


async def test_concurrent_inserts_are_transformed_left(fake_overleaf):
    """Two clients insert at p=0 on the same version; the later one is transformed 'left'."""
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with (
        new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session_a,
        new_session(fake_overleaf.base_url, fake_overleaf.other_session_cookie) as session_b,
    ):
        client_a, joined_a = await connect_joined(session_a, fake_overleaf)
        client_b, joined_b = await connect_joined(session_b, fake_overleaf)
        await client_a.call("joinDoc", main_id, {"encodeRanges": True})
        await client_b.call("joinDoc", main_id, {"encodeRanges": True})

        # A's op is applied first; B sends without having seen it (same v).
        assert await client_a.call("applyOtUpdate", main_id, {"doc": main_id, "op": [{"p": 0, "i": "A"}], "v": 42}) == []
        assert await client_a.next_event("otUpdateApplied") == [{"v": 42, "doc": main_id}]
        assert await client_b.call("applyOtUpdate", main_id, {"doc": main_id, "op": [{"p": 0, "i": "B"}], "v": 42}) == []

        (seen_by_b,) = await client_b.next_event("otUpdateApplied")
        assert seen_by_b["op"] == [{"p": 0, "i": "A"}] and seen_by_b["v"] == 42
        assert seen_by_b["meta"]["source"] == joined_a["publicId"]
        assert seen_by_b["meta"]["user_id"] == fake_overleaf.user_id
        assert isinstance(seen_by_b["meta"]["ts"], int)
        assert await client_b.next_event("otUpdateApplied") == [{"v": 43, "doc": main_id}]
        (seen_by_a,) = await client_a.next_event("otUpdateApplied")
        assert seen_by_a["op"] == [{"p": 0, "i": "B"}] and seen_by_a["v"] == 43
        assert seen_by_a["meta"]["source"] == joined_b["publicId"]

    assert fake_overleaf.doc_text(main_id) == "BA" + MAIN_TEX
    assert fake_overleaf.doc_version(main_id) == 44


async def test_catch_up_and_dup_if_source(fake_overleaf):
    """joinDoc(fromVersion) returns missed ops; a resend with dupIfSource is only acked."""
    main_id = fake_overleaf.doc_ids["main.tex"]
    update = {"doc": main_id, "op": [{"p": 0, "i": "% hi\n"}], "v": 42}
    async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session:
        fake_overleaf.hold_acks = True
        old_client, old_join = await connect_joined(session, fake_overleaf)
        await old_client.call("joinDoc", main_id, {"encodeRanges": True})
        await old_client.call("applyOtUpdate", main_id, update)
        await fake_overleaf.disconnect_all()
        fake_overleaf.hold_acks = False

        new_client, new_join = await connect_joined(session, fake_overleaf)
        _, _, version, ops, _, _, _ = await new_client.call("joinDoc", main_id, 42, {"encodeRanges": True, "age": 1500})
        assert version == 43
        assert [(op["v"], op["meta"]["source"], op["op"]) for op in ops] == [(42, old_join["publicId"], update["op"])]

        resend = dict(update, dupIfSource=[new_join["publicId"], old_join["publicId"]])
        assert await new_client.call("applyOtUpdate", main_id, resend) == []
        assert await new_client.next_event("otUpdateApplied") == [{"v": 42, "doc": main_id}]
    assert fake_overleaf.doc_text(main_id) == "% hi\n" + MAIN_TEX
    assert fake_overleaf.doc_version(main_id) == 43


async def test_unknown_update_key_disconnects(fake_overleaf):
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session:
        client, _ = await connect_joined(session, fake_overleaf)
        await client.call("joinDoc", main_id, {"encodeRanges": True})
        result = await client.call("applyOtUpdate", main_id, {"op": [{"p": 0, "i": "x"}], "v": 42, "extra": True})
        packets = await client.wait_closed()
    assert result == [{"message": 'Unrecognized key: "extra"'}]
    assert packets[-1] == "0::"
    assert fake_overleaf.doc_version(main_id) == MAIN_TEX_VERSION


async def test_surrogates_in_inserts_become_replacement_characters(fake_overleaf):
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session:
        client, _ = await connect_joined(session, fake_overleaf)
        await client.call("joinDoc", main_id, {"encodeRanges": True})
        await client.call("applyOtUpdate", main_id, {"op": [{"p": 0, "i": "😀"}], "v": 42})
        await client.next_event("otUpdateApplied")
    assert fake_overleaf.doc_text(main_id) == "\ufffd\ufffd" + MAIN_TEX


async def test_op_too_old_sends_ot_update_error(fake_overleaf):
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session:
        client, _ = await connect_joined(session, fake_overleaf)
        await client.call("joinDoc", main_id, {"encodeRanges": True})
        for _ in range(81):
            await fake_overleaf.inject_edit(main_id, [{"p": 0, "i": "x"}])
        await client.call("applyOtUpdate", main_id, {"op": [{"p": 0, "i": "late"}], "v": 42})
        error, details = await client.next_event("otUpdateError")
        packets = await client.wait_closed()
    assert error == "Op too old"
    assert details == {"project_id": fake_overleaf.project_id, "doc_id": main_id, "error": "Op too old"}
    assert "0::" in packets


async def test_tracked_insert_updates_ranges(fake_overleaf):
    intro_id = fake_overleaf.doc_ids["sections/intro.tex"]
    seed = "0123456789abcdef01"
    await fake_overleaf.inject_edit(intro_id, [{"p": 0, "i": "New "}], track_changes_seed=seed)
    (change,) = fake_overleaf.docs[intro_id].ranges["changes"]
    assert change["id"] == seed + "000001"
    assert change["op"] == {"p": 0, "i": "New "}
    assert change["metadata"]["user_id"] == fake_overleaf.other_user_id


# ---------------------------------------------------------------------------
# clientTracking
# ---------------------------------------------------------------------------


async def test_client_tracking(fake_overleaf):
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with (
        new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session_a,
        new_session(fake_overleaf.base_url, fake_overleaf.other_session_cookie) as session_b,
    ):
        client_a, joined_a = await connect_joined(session_a, fake_overleaf)
        client_b, joined_b = await connect_joined(session_b, fake_overleaf)
        await client_b.call("joinDoc", main_id, {"encodeRanges": True})
        await client_b.websocket.send_str("5:::" + json.dumps({"name": "clientTracking.updatePosition", "args": [{"row": 4, "column": 3, "doc_id": main_id}]}))
        (update,) = await client_a.next_event("clientTracking.clientUpdated")
        assert update == {
            "row": 4,
            "column": 3,
            "doc_id": main_id,
            "id": joined_b["publicId"],
            "user_id": fake_overleaf.other_user_id,
            "email": "jiwoo@example.com",
            "name": "Jiwoo Park",
        }
        error, users = await client_a.call("clientTracking.getConnectedUsers")
        assert error is None
        by_client = {user["client_id"]: user for user in users}
        assert set(by_client) == {joined_a["publicId"], joined_b["publicId"]}
        assert by_client[joined_b["publicId"]]["cursorData"] == {"row": 4, "column": 3, "doc_id": main_id}
        await client_b.websocket.close()
        assert await client_a.next_event("clientTracking.clientDisconnected") == [joined_b["publicId"]]


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def csrf_token_from(html: str) -> str:
    return re.search(r'<meta name="ol-csrfToken" content="([^"]*)">', html).group(1)


async def test_project_page_meta_and_login_redirect(fake_overleaf):
    async with new_session(fake_overleaf.base_url, fake_overleaf.session_cookie) as session:
        async with session.get(f"{fake_overleaf.base_url}/project") as response:
            html = await response.text()
    assert f'<meta name="ol-user_id" content="{fake_overleaf.user_id}">' in html
    assert '<meta name="ol-usersEmail" content="chaemin@example.com">' in html
    assert csrf_token_from(html)

    async with aiohttp.ClientSession() as anonymous:
        async with anonymous.get(f"{fake_overleaf.base_url}/project", allow_redirects=False) as response:
            assert response.status == 302 and response.headers["Location"] == "/login"
        async with anonymous.post(f"{fake_overleaf.base_url}/api/project", json={}, headers={"Accept": "application/json"}) as response:
            assert response.status == 401


async def test_project_list_needs_csrf_and_filters(fake_overleaf):
    base_url = fake_overleaf.base_url
    async with new_session(base_url, fake_overleaf.session_cookie) as session:
        async with session.get(f"{base_url}/project") as response:
            token = csrf_token_from(await response.text())
        async with session.post(f"{base_url}/api/project", json={}) as response:
            assert response.status == 403
        body = {"filters": {"ownedByUser": True}, "sort": {"by": "lastUpdated", "order": "desc"}, "page": {"size": 1}}
        async with session.post(f"{base_url}/api/project", json=body, headers={"X-Csrf-Token": token}) as response:
            listing = await response.json()
    # The real server ignores `page` (ProjectListController: "TODO handle pagination").
    assert listing["totalSize"] == 3
    assert [project["name"] for project in listing["projects"]] == ["Fake Overleaf Paper", "Archived Thesis", "Old Draft"]


async def test_new_doc_is_broadcast_and_downloadable(fake_overleaf):
    base_url = fake_overleaf.base_url
    async with new_session(base_url, fake_overleaf.session_cookie) as session:
        client, _ = await connect_joined(session, fake_overleaf)
        async with session.get(f"{base_url}/project") as response:
            token = csrf_token_from(await response.text())
        body = {"name": "notes.tex", "parent_folder_id": fake_overleaf.folder_ids["sections"]}
        async with session.post(f"{base_url}/project/{fake_overleaf.project_id}/doc", json=body, headers={"X-Csrf-Token": token}) as response:
            doc = await response.json()
        folder_id, broadcast_doc, source, user_id = await client.next_event("reciveNewDoc")
        assert (folder_id, broadcast_doc, source, user_id) == (fake_overleaf.folder_ids["sections"], doc, "editor", fake_overleaf.user_id)

        main_id = fake_overleaf.doc_ids["main.tex"]
        async with session.get(f"{base_url}/Project/{fake_overleaf.project_id}/doc/{main_id}/download") as response:
            assert await response.text() == MAIN_TEX


async def test_upload_rename_move_delete_broadcasts(fake_overleaf):
    base_url = fake_overleaf.base_url
    project_url = f"{base_url}/project/{fake_overleaf.project_id}"
    async with new_session(base_url, fake_overleaf.session_cookie) as session:
        client, _ = await connect_joined(session, fake_overleaf)
        async with session.get(f"{base_url}/project") as response:
            headers = {"X-Csrf-Token": csrf_token_from(await response.text())}

        form = aiohttp.FormData()
        form.add_field("qqfile", b"\x89PNG fake bytes", filename="plot.png", content_type="image/png")
        form.add_field("name", "plot.png")
        async with session.post(f"{project_url}/upload", params={"folder_id": fake_overleaf.folder_ids[""]}, data=form, headers=headers) as response:
            uploaded = await response.json()
        assert uploaded["success"] is True and uploaded["entity_type"] == "file"
        folder_id, file_ref, source, linked_file_data, user_id = await client.next_event("reciveNewFile")
        assert (folder_id, file_ref["_id"], source, linked_file_data, user_id) == (fake_overleaf.folder_ids[""], uploaded["entity_id"], "upload", None, fake_overleaf.user_id)
        async with session.get(f"{base_url}/Project/{fake_overleaf.project_id}/file/{uploaded['entity_id']}") as response:
            assert await response.read() == b"\x89PNG fake bytes"

        file_id = uploaded["entity_id"]
        async with session.post(f"{project_url}/file/{file_id}/rename", json={"name": "plot2.png"}, headers=headers) as response:
            assert response.status == 204
        assert await client.next_event("reciveEntityRename") == [file_id, "plot2.png"]
        async with session.post(f"{project_url}/file/{file_id}/move", json={"folder_id": fake_overleaf.folder_ids["sections"]}, headers=headers) as response:
            assert response.status == 204
        assert await client.next_event("reciveEntityMove") == [file_id, fake_overleaf.folder_ids["sections"]]
        async with session.delete(f"{project_url}/file/{file_id}", headers=headers) as response:
            assert response.status == 204
        assert await client.next_event("removeEntity") == [file_id, "editor"]


async def test_compile_outputs_are_served(fake_overleaf):
    base_url = fake_overleaf.base_url
    async with new_session(base_url, fake_overleaf.session_cookie) as session:
        async with session.get(f"{base_url}/project") as response:
            token = csrf_token_from(await response.text())
        body = {"rootDoc_id": fake_overleaf.doc_ids["main.tex"], "draft": False, "check": "silent"}
        async with session.post(f"{base_url}/project/{fake_overleaf.project_id}/compile?auto_compile=true", json=body, headers={"X-Csrf-Token": token}) as response:
            result = await response.json()
        files = {output["path"]: output for output in result["outputFiles"]}
        async with session.get(base_url + files["output.log"]["url"]) as response:
            log_text = await response.text()
    assert result["status"] == "success"
    assert "./sections/intro.tex:3: Undefined control sequence." in log_text

    async with aiohttp.ClientSession() as cookieless:
        async with cookieless.get(result["pdfDownloadDomain"] + files["output.pdf"]["url"], params={"clsiserverid": result["clsiServerId"]}) as response:
            assert (await response.read()).startswith(b"%PDF-1.4")
