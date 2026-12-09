"""Unit tests for the manager's WebSocket side: the handshake checks, client frames as RFC 6455
writes them, and the MIDI relay from a page to a stand-in for seqd's feeder socket."""

from __future__ import annotations

import io
import socket
import tempfile
import threading
import unittest
from pathlib import Path

import test_sessiond_support as support
from sessiond.midi import MESSAGE_LIMIT, MidiSession
from sessiond.websocket import (CloseCode, Closed, HandshakeRefusal, Opcode, ProtocolError, accept_value,
                                check_handshake, close_frame, encode_frame, read_frame)

# the example of RFC 6455 §1.3
RFC_KEY = "dGhlIHNhbXBsZSBub25jZQ=="
RFC_ACCEPT = "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
MASK = bytes((0x37, 0xFA, 0x21, 0x3D))


def handshake_headers(**changes: tuple[str, ...] | None) -> dict[str, tuple[str, ...]]:
    headers: dict[str, tuple[str, ...] | None] = {
        "upgrade": ("websocket",), "connection": ("keep-alive, Upgrade",),
        "sec-websocket-version": ("13",), "sec-websocket-key": (RFC_KEY,),
    }
    headers.update(changes)
    return {name: value for name, value in headers.items() if value is not None}


def client_frame(opcode: int, payload: bytes, *, fin: bool = True, masked: bool = True, rsv: int = 0,
                 length_form: int | None = None) -> bytes:
    """A frame as a client writes it; length_form forces the 16-bit (126) or 64-bit (127) length."""
    first = (0x80 if fin else 0) | rsv << 4 | opcode
    length = len(payload)
    form = length_form if length_form is not None else (length if length < 126 else 126 if length < 1 << 16 else 127)
    head = bytes((first, (0x80 if masked else 0) | form))
    if form == 126:
        head += length.to_bytes(2, "big")
    elif form == 127:
        head += length.to_bytes(8, "big")
    if not masked:
        return head + payload
    return head + MASK + bytes(byte ^ MASK[index % 4] for index, byte in enumerate(payload))


class Handshake(unittest.TestCase):
    def test_accept_value_of_the_rfc_example(self) -> None:
        self.assertEqual(accept_value(RFC_KEY), RFC_ACCEPT)
        self.assertEqual(check_handshake("GET", handshake_headers()), RFC_ACCEPT)

    def test_header_tokens_are_read_without_case(self) -> None:
        headers = handshake_headers(upgrade=("WebSocket",), connection=("Upgrade",))
        self.assertEqual(check_handshake("GET", headers), RFC_ACCEPT)

    def test_refusals(self) -> None:
        cases = (
            ("POST", handshake_headers(), 405, ("Allow", "GET")),
            ("GET", handshake_headers(upgrade=None), 426, ("Upgrade", "websocket")),
            ("GET", handshake_headers(connection=("keep-alive",)), 426, ("Upgrade", "websocket")),
            ("GET", handshake_headers(**{"sec-websocket-version": ("8",)}), 426, ("Sec-WebSocket-Version", "13")),
            ("GET", handshake_headers(**{"sec-websocket-version": None}), 426, ("Sec-WebSocket-Version", "13")),
            ("GET", handshake_headers(**{"sec-websocket-key": None}), 400, None),
            ("GET", handshake_headers(**{"sec-websocket-key": (RFC_KEY, RFC_KEY)}), 400, None),
            ("GET", handshake_headers(**{"sec-websocket-key": ("c2hvcnQ=",)}), 400, None),
            ("GET", handshake_headers(**{"sec-websocket-key": ("not base64!",)}), 400, None),
        )
        for method, headers, status, header in cases:
            with self.subTest(method=method, headers=headers):
                refusal = check_handshake(method, headers)
                self.assertIsInstance(refusal, HandshakeRefusal)
                assert isinstance(refusal, HandshakeRefusal)
                self.assertEqual(refusal.status, status)
                if header is not None:
                    self.assertIn(header, refusal.headers)


class Frames(unittest.TestCase):
    def read(self, data: bytes, limit: int = MESSAGE_LIMIT) -> object:
        return read_frame(io.BufferedReader(io.BytesIO(data)), limit)  # type: ignore[arg-type]

    def assert_refused(self, data: bytes, code: CloseCode, limit: int = MESSAGE_LIMIT) -> None:
        with self.assertRaises(ProtocolError) as caught:
            self.read(data, limit)
        self.assertEqual(caught.exception.code, code)

    def test_masked_binary_frame(self) -> None:
        frame = self.read(client_frame(Opcode.BINARY, bytes((0x90, 60, 100))))
        self.assertEqual((frame.fin, frame.opcode, frame.payload), (True, Opcode.BINARY, bytes((0x90, 60, 100))))

    def test_extended_lengths(self) -> None:
        payload = bytes(range(256)) * 2
        self.assertEqual(self.read(client_frame(Opcode.BINARY, payload), 1 << 20).payload, payload)
        big = bytes(70000)
        self.assertEqual(self.read(client_frame(Opcode.BINARY, big), 1 << 20).payload, big)

    def test_refusals(self) -> None:
        self.assert_refused(client_frame(Opcode.BINARY, b"\x90<d", masked=False), CloseCode.PROTOCOL_ERROR)
        self.assert_refused(client_frame(Opcode.BINARY, b"\x90<d", rsv=4), CloseCode.PROTOCOL_ERROR)
        self.assert_refused(client_frame(0x3, b"\x90<d"), CloseCode.PROTOCOL_ERROR)
        self.assert_refused(client_frame(Opcode.BINARY, b"\x90<d\x00"), CloseCode.MESSAGE_TOO_BIG)
        self.assert_refused(client_frame(Opcode.PING, b"x", fin=False), CloseCode.PROTOCOL_ERROR)
        self.assert_refused(client_frame(Opcode.PING, bytes(126)), CloseCode.PROTOCOL_ERROR)
        self.assert_refused(client_frame(Opcode.BINARY, b"\x90<d", length_form=126), CloseCode.PROTOCOL_ERROR)
        self.assert_refused(client_frame(Opcode.BINARY, bytes(300), length_form=127), CloseCode.PROTOCOL_ERROR, 1000)

    def test_control_frames_are_not_held_to_the_message_limit(self) -> None:
        frame = self.read(client_frame(Opcode.PING, bytes(125)))
        self.assertEqual((frame.opcode, len(frame.payload)), (Opcode.PING, 125))

    def test_a_short_read_is_the_end_of_the_connection(self) -> None:
        whole = client_frame(Opcode.BINARY, b"\x90<d")
        for cut in range(len(whole)):
            with self.subTest(cut=cut), self.assertRaises(Closed):
                self.read(whole[:cut])

    def test_server_frames(self) -> None:
        self.assertEqual(encode_frame(Opcode.PONG, b"hi"), b"\x8a\x02hi")
        self.assertEqual(encode_frame(Opcode.BINARY, bytes(200))[:4], b"\x82\x7e\x00\xc8")
        self.assertEqual(close_frame(CloseCode.GOING_AWAY, "bye"), b"\x88\x05\x03\xe9bye")
        long_reason = close_frame(CloseCode.NORMAL, "é" * 100)
        self.assertLessEqual(len(long_reason) - 2, 125)
        (long_reason[4:]).decode()  # cut on a character boundary


class FakeWriter:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes) -> int:
        self.data += data
        return len(data)


@unittest.skipUnless(support.LINUX, "SOCK_SEQPACKET Unix sockets: Linux only")
class Relay(unittest.TestCase):
    """MidiSession against a socket pair standing in for seqd's feeder socket."""

    def setUp(self) -> None:
        theirs, ours = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.seqd = theirs
        self.addCleanup(theirs.close)
        self.session = MidiSession("0123456789abcdef0123456789abcdef", ours)

    def run_session(self, *frames: bytes) -> bytes:
        writer = FakeWriter()
        with self.assertLogs("musescore-web-sessiond", "INFO") as logs:
            self.session.run(io.BufferedReader(io.BytesIO(b"".join(frames))), writer)  # type: ignore[arg-type]
        self.logs = logs.output
        return bytes(writer.data)

    def received(self) -> list[bytes]:
        self.seqd.setblocking(False)
        packets = []
        while True:
            try:
                packet = self.seqd.recv(64)
            except BlockingIOError:
                return packets
            if not packet:
                return packets
            packets.append(packet)

    def test_each_message_is_one_packet_and_close_is_answered(self) -> None:
        answer = self.run_session(client_frame(Opcode.BINARY, bytes((0x90, 60, 100))),
                                  client_frame(Opcode.PING, b"p"),
                                  client_frame(Opcode.BINARY, bytes((0xC0, 5))),
                                  client_frame(Opcode.BINARY, bytes((0x80, 60, 64))),
                                  client_frame(Opcode.CLOSE, (1000).to_bytes(2, "big")))
        self.assertEqual(self.received(), [bytes((0x90, 60, 100)), bytes((0xC0, 5)), bytes((0x80, 60, 64))])
        self.assertEqual(answer, encode_frame(Opcode.PONG, b"p") + close_frame(CloseCode.NORMAL, ""))
        self.assertIn("after 3 messages: the page closed it (1000 NORMAL)", self.logs[-1])

    def test_the_session_closes_its_connection_to_seqd(self) -> None:
        self.run_session(client_frame(Opcode.CLOSE, b""))
        self.seqd.settimeout(1)
        self.assertEqual(self.seqd.recv(64), b"")  # end of file: seqd releases the page's notes

    def test_refused_messages(self) -> None:
        cases = (
            (client_frame(Opcode.TEXT, b"hi"), CloseCode.UNSUPPORTED_DATA),
            (client_frame(Opcode.BINARY, b""), CloseCode.UNSUPPORTED_DATA),
            (client_frame(Opcode.BINARY, b"\x90", fin=False), CloseCode.UNSUPPORTED_DATA),
            (client_frame(Opcode.CONTINUATION, b"<d"), CloseCode.UNSUPPORTED_DATA),
            (client_frame(Opcode.BINARY, bytes(MESSAGE_LIMIT + 1)), CloseCode.MESSAGE_TOO_BIG),
        )
        for frame, code in cases:
            with self.subTest(frame=frame):
                self.setUp()
                answer = self.run_session(frame, client_frame(Opcode.BINARY, bytes((0x90, 60, 100))))
                self.assertEqual(answer[:4], bytes((0x88, answer[1])) + code.to_bytes(2, "big"))
                self.assertEqual(self.received(), [])
                self.assertIn("after 0 messages: refused", self.logs[-1])

    def test_the_page_going_away(self) -> None:
        self.run_session(client_frame(Opcode.BINARY, bytes((0x90, 60, 100))), b"\x82")
        self.assertEqual(self.received(), [bytes((0x90, 60, 100))])
        self.assertIn("after 1 messages: the page went away", self.logs[-1])

    def test_seqd_closing_the_connection(self) -> None:
        self.seqd.close()
        answer = self.run_session(client_frame(Opcode.BINARY, bytes((0x90, 60, 100))))
        self.assertEqual(answer, close_frame(CloseCode.GOING_AWAY, "the MIDI device closed the connection"))
        self.assertIn("the sequencer closed the connection", self.logs[-1])

    def test_connect_refused_without_seqd(self) -> None:
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(OSError):
            MidiSession.connect("0123456789abcdef0123456789abcdef", Path(directory) / "feeder.sock")

    def test_a_real_connection(self) -> None:
        """connect() makes a SOCK_SEQPACKET connection, as seqd's feeder socket takes."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "feeder.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            self.addCleanup(listener.close)
            listener.bind(str(path))
            listener.listen(1)
            accepted: list[socket.socket] = []
            thread = threading.Thread(target=lambda: accepted.append(listener.accept()[0]))
            thread.start()
            session = MidiSession.connect("0123456789abcdef0123456789abcdef", path)
            thread.join(5)
            self.addCleanup(accepted[0].close)
            writer = FakeWriter()
            with self.assertLogs("musescore-web-sessiond", "INFO"):
                session.run(io.BufferedReader(io.BytesIO(client_frame(Opcode.BINARY, bytes((0xE0, 0, 64))))),  # type: ignore[arg-type]
                            writer)
            self.assertEqual(accepted[0].recv(64), bytes((0xE0, 0, 64)))


if __name__ == "__main__":
    unittest.main()
