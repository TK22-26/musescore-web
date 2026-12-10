"""The server side of WebSocket (RFC 6455), for the manager's one WebSocket: a page's MIDI input.

Only what that needs: the opening handshake's checks and answer, and whole frames read from and
written to a connection that the HTTP server has handed over (http_server.py). The pages that connect
send every message as one frame (midi-bridge.js), so a fragmented message is refused rather than
reassembled. The Origin check is the API's (http_api.py), as for every request that changes something.
"""

from __future__ import annotations

import base64
import enum
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import BinaryIO

ACCEPT_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # RFC 6455 §1.3
VERSION = "13"
CONTROL_PAYLOAD_LIMIT = 125  # RFC 6455 §5.5
CLOSE_REASON_LIMIT = CONTROL_PAYLOAD_LIMIT - 2


class Opcode(enum.IntEnum):
    CONTINUATION = 0x0
    TEXT = 0x1
    BINARY = 0x2
    CLOSE = 0x8
    PING = 0x9
    PONG = 0xA


class CloseCode(enum.IntEnum):
    NORMAL = 1000
    GOING_AWAY = 1001
    PROTOCOL_ERROR = 1002
    UNSUPPORTED_DATA = 1003
    POLICY_VIOLATION = 1008
    MESSAGE_TOO_BIG = 1009
    INTERNAL_ERROR = 1011


class ProtocolError(Exception):
    """The peer broke the protocol, or sent what this server does not take: close with code."""

    def __init__(self, code: CloseCode, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class Closed(Exception):
    """The connection ended without a closing handshake."""


@dataclass(frozen=True)
class HandshakeRefusal:
    status: int
    detail: str
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Frame:
    fin: bool
    opcode: Opcode
    payload: bytes


def _tokens(headers: Mapping[str, tuple[str, ...]], name: str) -> set[str]:
    """The comma-separated tokens of every value of a header, in lower case."""
    return {token.strip().lower() for value in headers.get(name, ()) for token in value.split(",") if token.strip()}


def is_upgrade(headers: Mapping[str, tuple[str, ...]]) -> bool:
    """Whether a request asks to become a WebSocket, well-formed or not."""
    return "websocket" in _tokens(headers, "upgrade")


def check_handshake(method: str, headers: Mapping[str, tuple[str, ...]]) -> HandshakeRefusal | str:
    """The Sec-WebSocket-Accept value for a valid opening handshake (RFC 6455 §4.2.1), else why not."""
    if method != "GET":
        return HandshakeRefusal(405, "a WebSocket opens with GET", (("Allow", "GET"),))
    if not is_upgrade(headers) or "upgrade" not in _tokens(headers, "connection"):
        return HandshakeRefusal(426, "this address takes only a WebSocket", (("Upgrade", "websocket"),))
    if headers.get("sec-websocket-version", ()) != (VERSION,):
        return HandshakeRefusal(426, f"only WebSocket version {VERSION} is spoken",
                                (("Sec-WebSocket-Version", VERSION),))
    keys = headers.get("sec-websocket-key", ())
    if len(keys) != 1:
        return HandshakeRefusal(400, "the handshake needs exactly one Sec-WebSocket-Key")
    try:
        nonce = base64.b64decode(keys[0].strip(), validate=True)
    except ValueError:
        nonce = b""
    if len(nonce) != 16:
        return HandshakeRefusal(400, "Sec-WebSocket-Key is not 16 bytes in base64")
    return accept_value(keys[0].strip())


def accept_value(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + ACCEPT_GUID).encode()).digest()).decode()


def _read_exactly(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size) if size else b""
    if len(data) != size:
        raise Closed(f"the connection ended {size - len(data)} bytes short of a frame")
    return data


def read_frame(stream: BinaryIO, payload_limit: int) -> Frame:
    """The next frame from a client (RFC 6455 §5.2), unmasked. payload_limit bounds data frames;
    control frames are bounded by the protocol."""
    first, second = _read_exactly(stream, 2)
    if first & 0x70:
        raise ProtocolError(CloseCode.PROTOCOL_ERROR, "reserved bits are set, and no extension was agreed")
    try:
        opcode = Opcode(first & 0x0F)
    except ValueError:
        raise ProtocolError(CloseCode.PROTOCOL_ERROR, f"unknown opcode {first & 0x0F:#x}") from None
    fin = bool(first & 0x80)
    if not second & 0x80:
        raise ProtocolError(CloseCode.PROTOCOL_ERROR, "a client frame must be masked")
    length = second & 0x7F
    if length == 126:
        length = int.from_bytes(_read_exactly(stream, 2), "big")
        if length < 126:
            raise ProtocolError(CloseCode.PROTOCOL_ERROR, "a payload length is not in its shortest form")
    elif length == 127:
        length = int.from_bytes(_read_exactly(stream, 8), "big")
        if length < 1 << 16 or length >> 63:
            raise ProtocolError(CloseCode.PROTOCOL_ERROR, "a payload length is not in its shortest form")
    if opcode >= Opcode.CLOSE:
        if not fin or length > CONTROL_PAYLOAD_LIMIT:
            raise ProtocolError(CloseCode.PROTOCOL_ERROR, "a control frame must be whole and at most 125 bytes")
    elif length > payload_limit:
        raise ProtocolError(CloseCode.MESSAGE_TOO_BIG, f"a message of {length} bytes is over {payload_limit}")
    mask = _read_exactly(stream, 4)
    payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(_read_exactly(stream, length)))
    return Frame(fin, opcode, payload)


def encode_frame(opcode: Opcode, payload: bytes = b"") -> bytes:
    """A whole, unmasked frame, as a server sends it."""
    length = len(payload)
    if opcode >= Opcode.CLOSE and length > CONTROL_PAYLOAD_LIMIT:
        raise ValueError(f"a control frame payload of {length} bytes is over {CONTROL_PAYLOAD_LIMIT}")
    if length < 126:
        header = bytes((0x80 | opcode, length))
    elif length < 1 << 16:
        header = bytes((0x80 | opcode, 126)) + length.to_bytes(2, "big")
    else:
        header = bytes((0x80 | opcode, 127)) + length.to_bytes(8, "big")
    return header + payload


def close_frame(code: CloseCode, reason: str) -> bytes:
    """A Close frame; the reason is cut, on a character boundary, to the 123 bytes it may take."""
    encoded = reason.encode()
    while len(encoded) > CLOSE_REASON_LIMIT:
        reason = reason[:-1]
        encoded = reason.encode()
    return encode_frame(Opcode.CLOSE, code.to_bytes(2, "big") + encoded)


def close_code(payload: bytes) -> CloseCode | None:
    """The code of a Close frame the client sent, for the log; None if it gave none or an unknown one."""
    if len(payload) < 2:
        return None
    try:
        return CloseCode(int.from_bytes(payload[:2], "big"))
    except ValueError:
        return None
