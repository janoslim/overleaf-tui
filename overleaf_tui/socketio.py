"""socket.io 0.9 client for Overleaf's real-time service, over an aiohttp websocket.

Input : the shared aiohttp.ClientSession (its cookie jar carries the Overleaf session cookie and the
        load-balancer cookie the handshake sets), the site base URL and the handshake query
        (Overleaf requires `projectId`).
Output: `events`, a queue of ("eventName", args) tuples that always ends with
        ("__disconnect__", [reason]); `emit` (data-ack RPC returning the ack arguments);
        `emit_no_ack`.
Run   : imported by overleaf_tui.realtime; frame codec tests in tests/test_socketio.py.

Protocol (overleaf/socket.io 0.9.19-overleaf-12 = SIO, overleaf/socket.io-client 0.9.17-overleaf-6 = SIOC):
- handshake `GET {origin}/socket.io/1/?<query>&t=<epoch ms>` answers "sid:heartbeat:close:transports"
  (SIOC lib/socket.js L116-L135, L209-L219);
- websocket `ws(s)://{host}/socket.io/1/websocket/<sid>?<query>`, without `t`
  (SIOC lib/transport.js L233-L240, lib/transports/websocket.js L53-L66);
- frames `type:id[+]:endpoint[:data]` (SIO lib/parser.js L55-L111 encode, L140-L223 decode);
- every server heartbeat `2::` is answered with `2::`, and the transport counts as dead when no
  packet arrives within the handshake's heartbeat timeout (SIOC lib/transport.js L83-L101, L189-L191;
  lib/socket.js L276-L284).
"""

import asyncio
import json
import re
import time
from dataclasses import dataclass

import aiohttp
from yarl import URL

# Sentinel event put on `events` once, when the connection ends.
DISCONNECT_EVENT = "__disconnect__"
# The web client gives up on a connection attempt after 30 s ('connect timeout', connection-manager.ts L97).
CONNECT_TIMEOUT_S = 30.0
DEFAULT_ACK_TIMEOUT_S = 30.0
# joinDoc answers carry whole documents: 2 M characters of Latin-1-packed UTF-8, which the websocket
# re-encodes as UTF-8, can exceed aiohttp's 4 MB default frame limit.
MAX_FRAME_BYTES = 64 * 1024 * 1024

# Packet types (SIO lib/parser.js L16-L26); message (3), json (4) and noop (8) are unused by Overleaf.
PACKET_DISCONNECT = 0
PACKET_CONNECT = 1
PACKET_HEARTBEAT = 2
PACKET_EVENT = 5
PACKET_ACK = 6
PACKET_ERROR = 7
# Error packet reason and advice codes (SIO lib/parser.js L33-L47).
ERROR_REASONS = ("transport not supported", "client not handshaken", "unauthorized")
ERROR_ADVICE = ("reconnect",)

# SIO lib/parser.js L140 (re.match anchors at the start like the regex's "^").
FRAME_PATTERN = re.compile(r"([^:]+):([0-9]+)?(\+)?:([^:]+)?:?([\s\S]*)?")
# Ack data "<ackId>[+<json args>]" (SIO lib/parser.js L205).
ACK_DATA_PATTERN = re.compile(r"([0-9]+)(\+)?([\s\S]*)")


@dataclass(frozen=True)
class Frame:
    """One decoded socket.io 0.9 packet."""

    packet_type: int
    message_id: str  # "" when the packet carries no id
    data_ack: bool  # "+" after the id: the sender wants the handler's arguments back
    endpoint: str  # "" = the default namespace, the only one Overleaf uses
    data: str


# ── Frame codec (pure functions) ─────────────────────────────────────────


def to_json(value: object) -> str:
    """Compact JSON like JSON.stringify.

    ensure_ascii (json's default) writes every non-ASCII character as \\uXXXX escapes, so unit strings
    holding surrogate halves go out exactly as JavaScript would send them; raw surrogates could not
    even be UTF-8 encoded into a websocket text frame.
    """
    return json.dumps(value, separators=(",", ":"))


def encode_frame(packet_type: int, data: str | None = None, message_id: str = "", data_ack: bool = False) -> str:
    """Return the text frame `type:id[+]:endpoint[:data]` for the default namespace."""
    ack_marker = "+" if data_ack else ""
    frame = f"{packet_type}:{message_id}{ack_marker}:"
    if data is not None:
        frame += ":" + data
    return frame


def decode_frame(text: str) -> Frame:
    """Split one text frame into its parts; ValueError when it is not a socket.io 0.9 frame."""
    match = FRAME_PATTERN.match(text)
    if match is None:
        raise ValueError(f"not a socket.io 0.9 frame: {text[:80]!r}")
    packet_type, message_id, ack_marker, endpoint, data = match.groups()
    return Frame(int(packet_type), message_id or "", ack_marker is not None, endpoint or "", data or "")


def encode_event(name: str, args: list | tuple, message_id: str = "") -> str:
    """Return an event frame; with `message_id` it asks for a data ack ("5:<id>+::{...}").

    Overleaf's handlers only receive a callback when the frame has "+" (SIO lib/namespace.js), and
    applyOtUpdate/joinDoc/getConnectedUsers reject calls without one (Router.js L525-L551, L601-L608,
    L671-L678). `args` is omitted when empty, like SIO lib/parser.js L68-L76.
    """
    payload: dict = {"name": name}
    if args:
        payload["args"] = list(args)
    return encode_frame(PACKET_EVENT, to_json(payload), message_id, data_ack=bool(message_id))


def decode_event(data: str) -> tuple[str, list]:
    """Return (name, args) of an event frame's data."""
    payload = json.loads(data)
    return payload["name"], payload.get("args", [])


def decode_ack(data: str) -> tuple[int, list]:
    """Return (ack id, ack arguments) of an ack frame's data ("12" or "12+[null,...]")."""
    match = ACK_DATA_PATTERN.match(data)
    if match is None:
        raise ValueError(f"not a socket.io ack: {data[:80]!r}")
    ack_id, _plus, arguments_json = match.groups()
    arguments = json.loads(arguments_json) if arguments_json else []
    return int(ack_id), arguments


def describe_error(data: str) -> str:
    """Readable text of an error frame's "<reason>+<advice>" codes, e.g. "client not handshaken+reconnect"."""
    reason_code, _plus, advice_code = data.partition("+")
    reason = ERROR_REASONS[int(reason_code)] if reason_code else ""
    advice = ERROR_ADVICE[int(advice_code)] if advice_code else ""
    return f"{reason}+{advice}" if advice else reason


# ── URLs ──────────────────────────────────────────────────────────────────


def handshake_url(base_url: str) -> URL:
    """socket.io lives at the site origin's /socket.io (connection-manager.ts L83-L86 falls back to it)."""
    return URL(base_url).origin().with_path("/socket.io/1/")


def websocket_url(base_url: str, session_id: str, query: dict[str, str]) -> URL:
    """Websocket transport URL for a handshaken session id (ws for http, wss for https)."""
    origin = URL(base_url).origin()
    scheme = "wss" if origin.scheme == "https" else "ws"
    return origin.with_scheme(scheme).with_path(f"/socket.io/1/websocket/{session_id}").with_query(query)


# ── Client ────────────────────────────────────────────────────────────────


class SocketIoClient:
    """One socket.io 0.9 connection; create a new client to reconnect."""

    def __init__(self) -> None:
        self.events: asyncio.Queue[tuple[str, list]] = asyncio.Queue()
        self._websocket: aiohttp.ClientWebSocketResponse | None = None
        self._reader_task: asyncio.Task | None = None
        self._pending_acks: dict[int, asyncio.Future] = {}
        self._last_ack_id = 0
        self._heartbeat_timeout_s: float | None = None
        self._closed_reason: str | None = None

    async def connect(self, session: aiohttp.ClientSession, base_url: str, query: dict[str, str]) -> None:
        """Handshake over HTTP, open the websocket and wait for the server's connect packet `1::`.

        Raises aiohttp.ClientError for HTTP failures and ConnectionError when the server refuses the
        websocket (e.g. "client not handshaken" when the load balancer picked another instance).
        """
        # Step 1: HTTP handshake. The session's cookie jar sends the Overleaf session cookie and keeps
        # the load-balancer cookie the answer may set, so the websocket reaches the same instance.
        handshake_query = {**query, "t": str(int(time.time() * 1000))}
        async with session.get(handshake_url(base_url), params=handshake_query) as response:
            response.raise_for_status()
            handshake = await response.text()
        session_id, heartbeat_timeout, _close_timeout, transports = handshake.split(":")
        if "websocket" not in transports.split(","):
            raise ConnectionError(f"socket.io server offers no websocket transport: {transports}")
        # An empty heartbeat timeout means the server has heartbeats disabled.
        self._heartbeat_timeout_s = float(heartbeat_timeout) if heartbeat_timeout else None

        # Step 2: websocket. Browsers always send Origin on websocket upgrades; Overleaf checks it when
        # REAL_TIME_ALLOWED_CORS_ORIGINS is configured (real-time app.js L91-L118).
        self._websocket = await session.ws_connect(
            websocket_url(base_url, session_id, query),
            origin=str(URL(base_url).origin()),
            max_msg_size=MAX_FRAME_BYTES,
        )

        # Step 3: wait for `1::`; close the websocket again if the server refuses or stays silent.
        try:
            await self._wait_for_connect_packet()
        except BaseException:
            await self._websocket.close()
            raise
        self._reader_task = asyncio.create_task(self._read_frames())

    async def emit(self, event: str, *args, timeout_s: float = DEFAULT_ACK_TIMEOUT_S) -> list:
        """Send an event that wants a data ack and return the ack's arguments.

        Raises ConnectionError when the connection ends before the ack, TimeoutError after `timeout_s`.
        """
        self._raise_if_closed()
        self._last_ack_id += 1
        ack_id = self._last_ack_id
        ack_future = asyncio.get_running_loop().create_future()
        self._pending_acks[ack_id] = ack_future
        try:
            await self._websocket.send_str(encode_event(event, args, message_id=str(ack_id)))
            return await asyncio.wait_for(ack_future, timeout_s)
        finally:
            self._pending_acks.pop(ack_id, None)

    async def emit_no_ack(self, event: str, *args) -> None:
        """Send a fire-and-forget event (no id, so the server's handler gets no callback)."""
        self._raise_if_closed()
        await self._websocket.send_str(encode_event(event, args))

    async def close(self) -> None:
        """Tell the server we leave (`0::`), close the websocket and post the disconnect sentinel."""
        if self._closed_reason is None:
            try:
                await self._websocket.send_str(encode_frame(PACKET_DISCONNECT))
            except ConnectionResetError:
                pass  # the transport died at this very moment; nothing is left to tell the server
        self._finish("client closed")
        await self._websocket.close()
        await self._reader_task

    # ── Internals ─────────────────────────────────────────────────────────

    async def _wait_for_connect_packet(self) -> None:
        """Return once the server sent `1::`; ConnectionError for an error/disconnect frame or a closed socket."""
        message = await self._websocket.receive(timeout=CONNECT_TIMEOUT_S)
        if message.type != aiohttp.WSMsgType.TEXT:
            raise ConnectionError(f"socket.io websocket ended before connecting: {message.type.name}")
        frame = decode_frame(message.data)
        if frame.packet_type == PACKET_ERROR:
            raise ConnectionError(f"socket.io connection refused: {describe_error(frame.data)}")
        if frame.packet_type != PACKET_CONNECT:
            raise ConnectionError(f"socket.io connection refused: {message.data[:80]!r}")

    def _raise_if_closed(self) -> None:
        """Refuse to send on a finished connection."""
        if self._closed_reason is not None:
            raise ConnectionError(f"socket.io connection closed: {self._closed_reason}")

    async def _read_frames(self) -> None:
        """Dispatch incoming frames until the transport ends, then post the disconnect sentinel."""
        reason = "transport closed"
        try:
            while True:
                message = await self._websocket.receive(timeout=self._heartbeat_timeout_s)
                if message.type != aiohttp.WSMsgType.TEXT:
                    reason = f"websocket {message.type.name.lower()}"
                    break
                frame = decode_frame(message.data)
                if frame.packet_type == PACKET_HEARTBEAT:
                    await self._websocket.send_str(encode_frame(PACKET_HEARTBEAT))
                elif frame.packet_type == PACKET_EVENT:
                    self.events.put_nowait(decode_event(frame.data))
                elif frame.packet_type == PACKET_ACK:
                    self._resolve_ack(frame.data)
                elif frame.packet_type == PACKET_DISCONNECT:
                    reason = "server disconnect"
                    break
                elif frame.packet_type == PACKET_ERROR:
                    reason = f"server error: {describe_error(frame.data)}"
                    break
        except TimeoutError:
            reason = "heartbeat timeout"
        except ConnectionResetError as error:
            # Raised by send_str (heartbeat answer) when the transport is already gone.
            reason = f"transport error: {error}"
        finally:
            self._finish(reason)
        await self._websocket.close()

    def _resolve_ack(self, data: str) -> None:
        """Hand an ack's arguments to the waiting `emit` (late acks after a timeout are dropped)."""
        ack_id, arguments = decode_ack(data)
        ack_future = self._pending_acks.get(ack_id)
        if ack_future is not None and not ack_future.done():
            ack_future.set_result(arguments)

    def _finish(self, reason: str) -> None:
        """Mark the connection finished once: fail waiting emits and post the disconnect sentinel."""
        if self._closed_reason is not None:
            return
        self._closed_reason = reason
        for ack_future in self._pending_acks.values():
            if not ack_future.done():
                ack_future.set_exception(ConnectionError(f"socket.io connection closed: {reason}"))
        self.events.put_nowait((DISCONNECT_EVENT, [reason]))
