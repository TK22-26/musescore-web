"""A page's MIDI input: from its WebSocket to the instance's sequencer (src/seqemu/README.md).

The page (midi-bridge.js) reads the user's MIDI keyboard through Web MIDI and sends each MIDI 1.0
channel message as one binary WebSocket message. Each goes on unchanged, as one packet, to the
instance's seqd through its feeder socket (<instance dir>/seqemu/feeder.sock, SOCK_SEQPACKET), which
turns it into an event of the instance's "Browser MIDI" device for MuseScore. seqd checks every
message and closes the connection on one it refuses, logging why in the instance log; when the
connection closes for any reason, it releases the notes and the sustain pedal this page still holds.
So this side checks only what the WebSocket carries: binary messages of 1 to 3 bytes.
"""

from __future__ import annotations

import socket
from pathlib import Path
from typing import BinaryIO

from . import log
from .websocket import CloseCode, Closed, Opcode, ProtocolError, close_code, close_frame, encode_frame, read_frame

MESSAGE_LIMIT = 3  # the longest MIDI 1.0 channel message


class MidiSession:
    """One page's connection to its instance's seqd, for one WebSocket."""

    def __init__(self, instance_id: str, feeder: socket.socket) -> None:
        self._id = instance_id
        self._feeder = feeder
        self._sent = 0  # messages passed on to seqd

    @classmethod
    def connect(cls, instance_id: str, path: Path) -> MidiSession:
        """Raises OSError when seqd does not take the connection."""
        feeder = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_CLOEXEC)
        try:
            feeder.connect(str(path))
        except OSError:
            feeder.close()
            raise
        return cls(instance_id, feeder)

    def close(self) -> None:
        """Ends the connection to seqd, which then releases what this page held; idempotent."""
        self._feeder.close()

    def run(self, reader: BinaryIO, writer: BinaryIO) -> None:
        """Carries the page's messages until either side ends the connection; then closes it."""
        log.info(self._id, "MIDI: a page connected")
        try:
            how = self._relay(reader, writer)
        except OSError as error:  # an answer to the page could not be written: it has gone
            how = f"the page went away ({error})"
        finally:
            self.close()
        log.info(self._id, f"MIDI: a page's connection ended after {self._sent} messages: {how}")

    def _relay(self, reader: BinaryIO, writer: BinaryIO) -> str:
        """How the connection ended. Raises OSError when writing to the page fails."""
        while True:
            try:
                frame = read_frame(reader, MESSAGE_LIMIT)
            except ProtocolError as error:
                writer.write(close_frame(error.code, error.reason))
                return f"refused: {error.reason}"
            except (Closed, OSError) as error:
                return f"the page went away ({error})"
            match frame.opcode:
                case Opcode.BINARY if frame.fin and frame.payload:
                    try:
                        self._feeder.send(frame.payload, socket.MSG_NOSIGNAL)
                    except OSError as error:
                        # seqd refused a message (its log says which) or has stopped with the instance
                        writer.write(close_frame(CloseCode.GOING_AWAY, "the MIDI device closed the connection"))
                        return f"the sequencer closed the connection ({error})"
                    self._sent += 1
                case Opcode.BINARY | Opcode.CONTINUATION:
                    reason = "a MIDI message must be one whole, non-empty binary message"
                    writer.write(close_frame(CloseCode.UNSUPPORTED_DATA, reason))
                    return f"refused: {reason}"
                case Opcode.TEXT:
                    reason = "only binary MIDI messages are taken"
                    writer.write(close_frame(CloseCode.UNSUPPORTED_DATA, reason))
                    return f"refused: {reason}"
                case Opcode.PING:
                    writer.write(encode_frame(Opcode.PONG, frame.payload))
                case Opcode.PONG:
                    pass
                case Opcode.CLOSE:
                    writer.write(close_frame(CloseCode.NORMAL, ""))
                    code = close_code(frame.payload)
                    return f"the page closed it ({'no code' if code is None else f'{code.value} {code.name}'})"
