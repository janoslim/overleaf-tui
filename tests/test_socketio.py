"""Tests for overleaf_tui.socketio: socket.io 0.9 frame codec, plus the client against a scripted server.

Run: .venv/bin/python -m pytest tests/test_socketio.py -q
"""

import asyncio
import json

import aiohttp
import pytest
from aiohttp import web
from yarl import URL

from overleaf_tui.socketio import (
    DISCONNECT_EVENT,
    PACKET_ACK,
    PACKET_DISCONNECT,
    PACKET_EVENT,
    PACKET_HEARTBEAT,
    SocketIoClient,
    decode_ack,
    decode_event,
    decode_frame,
    describe_error,
    encode_event,
    encode_frame,
    to_json,
    websocket_url,
)

SESSION_ID = "test-sid"
AFFINITY_COOKIE = "affinity"
WAIT_S = 3.0  # upper bound for every await in the client tests


# ── Frame codec ───────────────────────────────────────────────────────────


def test_event_asking_for_an_ack_is_framed_like_socket_io_0_9():
    frame = encode_event("joinDoc", ["0123456789abcdef01234567", {"encodeRanges": True}], message_id="3")
    assert frame == '5:3+::{"name":"joinDoc","args":["0123456789abcdef01234567",{"encodeRanges":true}]}'


def test_event_without_arguments_omits_args():
    assert encode_event("clientTracking.getConnectedUsers", [], message_id="1") == '5:1+::{"name":"clientTracking.getConnectedUsers"}'
    assert encode_event("bye", []) == '5:::{"name":"bye"}'


def test_control_frames():
    assert encode_frame(PACKET_HEARTBEAT) == "2::"
    assert encode_frame(PACKET_DISCONNECT) == "0::"
    connect = decode_frame("1::")
    assert (connect.packet_type, connect.message_id, connect.data_ack, connect.endpoint, connect.data) == (1, "", False, "", "")


def test_event_data_may_contain_colons_and_newline_escapes():
    frame = decode_frame('5:::{"name":"otUpdateApplied","args":[{"op":[{"p":0,"i":"a:b\\nc"}],"v":1}]}')
    assert frame.packet_type == PACKET_EVENT
    name, args = decode_event(frame.data)
    assert name == "otUpdateApplied"
    assert args == [{"op": [{"p": 0, "i": "a:b\nc"}], "v": 1}]


def test_server_event_asking_for_a_data_ack():
    frame = decode_frame('5:4+::{"name":"ping"}')
    assert (frame.message_id, frame.data_ack) == ("4", True)
    assert decode_event(frame.data) == ("ping", [])


def test_acks_with_and_without_arguments():
    frame = decode_frame('6:::12+[null,["caf\u00c3\u00a9"],42,[],{},"sharejs-text-ot"]')
    assert frame.packet_type == PACKET_ACK
    assert decode_ack(frame.data) == (12, [None, ["caf\u00c3\u00a9"], 42, [], {}, "sharejs-text-ot"])
    assert decode_ack(decode_frame("6:::7").data) == (7, [])


def test_error_frame_description():
    assert describe_error(decode_frame("7:::1+0").data) == "client not handshaken+reconnect"
    assert describe_error(decode_frame("7:::2").data) == "unauthorized"


def test_unit_strings_go_out_as_utf16_escapes():
    """A non-BMP character held as two surrogate chars must be sent exactly as JSON.stringify would."""
    payload = to_json({"op": [{"p": 3, "i": "\ud835\udd38"}]})
    assert payload == '{"op":[{"p":3,"i":"\\ud835\\udd38"}]}'
    assert json.loads(payload)["op"][0]["i"] == "\U0001d538"  # what the server's JSON.parse yields


def test_websocket_url_uses_the_origin_and_keeps_the_query():
    secure = websocket_url("https://www.overleaf.com", "abc", {"projectId": "0123456789abcdef01234567"})
    assert secure == URL("wss://www.overleaf.com/socket.io/1/websocket/abc?projectId=0123456789abcdef01234567")
    local = websocket_url("http://127.0.0.1:8765/", "abc", {"projectId": "p"})
    assert local == URL("ws://127.0.0.1:8765/socket.io/1/websocket/abc?projectId=p")


def test_garbage_is_not_a_frame():
    with pytest.raises(ValueError):
        decode_frame("hello")


# ── Client against a scripted server ──────────────────────────────────────


async def start_scripted_server(websocket_script):
    """Serve the socket.io handshake plus a websocket driven by `websocket_script(websocket, seen)`.

    The handshake sets an affinity cookie that the websocket requires, like a sticky load balancer.
    Returns (runner, base_url, seen) where `seen` collects what the server observed.
    """
    seen: dict = {}

    async def handshake(request: web.Request) -> web.Response:
        seen["handshake_query"] = dict(request.query)
        response = web.Response(text=f"{SESSION_ID}:5:60:websocket,xhr-polling")
        response.set_cookie("lb", AFFINITY_COOKIE)
        return response

    async def websocket_handler(request: web.Request) -> web.WebSocketResponse:
        seen["websocket_query"] = dict(request.query)
        seen["origin"] = request.headers.get("Origin")
        seen["affinity_cookie"] = request.cookies.get("lb")
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        await websocket_script(websocket, seen)
        await websocket.close()
        return websocket

    app = web.Application()
    app.router.add_get("/socket.io/1/", handshake)
    app.router.add_get(f"/socket.io/1/websocket/{SESSION_ID}", websocket_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    host, port = runner.addresses[0][:2]
    return runner, f"http://{host}:{port}", seen


async def next_text(websocket: web.WebSocketResponse) -> str:
    """Next text frame the client sent."""
    message = await asyncio.wait_for(websocket.receive(), WAIT_S)
    assert message.type == aiohttp.WSMsgType.TEXT, message
    return message.data


async def test_client_answers_heartbeats_matches_acks_and_ends_with_the_sentinel():
    async def script(websocket, seen):
        await websocket.send_str("1::")
        await websocket.send_str("2::")
        # The heartbeat answer and the client's first emit cross on the wire: accept either order.
        seen["first_frames"] = {await next_text(websocket), await next_text(websocket)}
        await websocket.send_str('6:::1+["pong",1]')
        await websocket.send_str('5:::{"name":"hello","args":["world"]}')
        seen["no_ack_frame"] = await next_text(websocket)
        await websocket.send_str("0::")

    runner, base_url, seen = await start_scripted_server(script)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        client = SocketIoClient()
        await client.connect(session, base_url, {"projectId": "p1"})
        assert await client.emit("echo", 1, timeout_s=WAIT_S) == ["pong", 1]
        assert await asyncio.wait_for(client.events.get(), WAIT_S) == ("hello", ["world"])
        await client.emit_no_ack("bye")
        assert await asyncio.wait_for(client.events.get(), WAIT_S) == (DISCONNECT_EVENT, ["server disconnect"])
        with pytest.raises(ConnectionError):
            await client.emit("too-late")
        await client.close()
    await runner.cleanup()

    assert seen["handshake_query"]["projectId"] == "p1" and seen["handshake_query"]["t"].isdigit()
    assert seen["websocket_query"] == {"projectId": "p1"}
    assert seen["origin"] == base_url
    assert seen["affinity_cookie"] == AFFINITY_COOKIE
    assert seen["first_frames"] == {"2::", '5:1+::{"name":"echo","args":[1]}'}
    assert seen["no_ack_frame"] == '5:::{"name":"bye"}'


async def test_waiting_emit_fails_when_the_transport_drops():
    async def script(websocket, seen):
        await websocket.send_str("1::")
        seen["emit_frame"] = await next_text(websocket)
        # Close without answering the ack.

    runner, base_url, _seen = await start_scripted_server(script)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        client = SocketIoClient()
        await client.connect(session, base_url, {"projectId": "p1"})
        with pytest.raises(ConnectionError):
            await client.emit("joinDoc", "d1", timeout_s=WAIT_S)
        name, args = await asyncio.wait_for(client.events.get(), WAIT_S)
        assert name == DISCONNECT_EVENT and args[0].startswith("websocket")
        await client.close()
    await runner.cleanup()


async def test_refused_websocket_raises_on_connect():
    async def script(websocket, seen):
        await websocket.send_str("7:::1+0")

    runner, base_url, _seen = await start_scripted_server(script)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        with pytest.raises(ConnectionError, match="client not handshaken"):
            await SocketIoClient().connect(session, base_url, {"projectId": "p1"})
    await runner.cleanup()


async def test_client_closes_with_a_disconnect_packet():
    async def script(websocket, seen):
        await websocket.send_str("1::")
        seen["goodbye"] = await next_text(websocket)

    runner, base_url, seen = await start_scripted_server(script)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        client = SocketIoClient()
        await client.connect(session, base_url, {"projectId": "p1"})
        await client.close()
        assert await asyncio.wait_for(client.events.get(), WAIT_S) == (DISCONNECT_EVENT, ["client closed"])
    await runner.cleanup()
    assert seen["goodbye"] == "0::"
