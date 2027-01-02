"""Unix-socket wire format between the backend and the speech sidecar.

A verbatim copy of One Voice's react/backend/voiced/protocol.py: One Voice's voice mode (its
backend's app/voice/sidecar_client.py) talks to meetpp-speech's voice socket (voice_socket.py)
with exactly this format. Change both copies together, or not at all.

Contract: VOICE_V2_CONTRACT.md section 3.

Deliberately tiny and dependency-free (stdlib only, no numpy, no fastapi): it is
imported by the sidecar's ``server.py`` **and** by the backend's socket client,
which live in two different Python interpreters (3.12 here, 3.14 in prod). The
only thing both sides may ever agree on is this file, so it must import cleanly
under both and must never grow a third-party dependency.

Wire format
-----------

A connection is a strictly sequential request/response channel. One request is
fully written and fully answered before the next one starts::

    request   : one newline-delimited JSON object
                (+ for `asr`/`eot`: exactly ONE length-prefixed binary payload)
    response  : one newline-delimited JSON object
                (+ for `tts` on success: a STREAM of length-prefixed payloads,
                   terminated by a zero length)

Every binary payload is prefixed by its length as a **u32 big-endian**::

    <u32 length><length bytes>            one payload
    <u32 0>                               stream terminator

`asr` and `eot` requests carry a single payload with no terminator, because the
length is already known before the call. `tts` responses are a stream, because
the sidecar starts writing audio before it knows how much there will be.

Audio on the wire is always **Int16 little-endian, mono**. Uplink is 16 kHz;
downlink is whatever the TTS voice's native rate is, declared in the `tts`
response's ``sr`` field before the first chunk.

Ops::

    req  {"op":"asr",  "gen":N, "sr":16000}  + <u32 len><pcm int16le>
    req  {"op":"asr_stream", "sid":"u1-2400", "final":false, "sr":16000}
                                             + <u32 len><pcm int16le>  (len MAY be 0)
         resp {"ok":true, "text":"...so far", "final":false}
         Incremental decode: text is finalized+draft tokens so far. final=true
         returns the finished transcript and drops the per-sid stream state.
    resp {"ok":true, "text":"…", "ms":123}

    req  {"op":"eot",  "sr":16000}           + <u32 len><pcm int16le>
    resp {"ok":true, "p":0.83, "ms":21}

    req  {"op":"tts",  "text":"…"}
    resp {"ok":true, "sr":22050}  then <u32 len><pcm> frames …  then <u32 0>

    req  {"op":"health"}
    resp {"ok":true, "loaded":bool, "engines":{…}}

Failure responses are always ``{"ok": false, "code": "<code>", "message": "…"}``
and carry no binary payload at all — so a client that sees ``ok == false`` must
NOT try to read a stream. `busy` additionally carries ``retry_after`` seconds.
"""

from __future__ import annotations

import asyncio
import json
import os
import struct
from typing import Any, AsyncIterator, Final

# --- framing --------------------------------------------------------------

#: u32 big-endian length prefix in front of every binary payload.
LENGTH_STRUCT: Final[struct.Struct] = struct.Struct(">I")
LENGTH_SIZE: Final[int] = LENGTH_STRUCT.size  # 4

#: A zero length ends a payload stream.
STREAM_END: Final[bytes] = LENGTH_STRUCT.pack(0)

#: A JSON request line longer than this is a protocol violation, not a request.
#: A `tts` clause is a sentence; 64 KiB is three orders of magnitude of headroom.
MAX_LINE_BYTES: Final[int] = 64 * 1024

#: 8 MiB == ~4.4 minutes of 16 kHz mono int16. ASR clamps to 30 s internally, so
#: anything near this ceiling is a bug or an attempt to exhaust the sidecar's RAM
#: on a box that has ~72 MB free.
MAX_CHUNK_BYTES: Final[int] = 8 * 1024 * 1024

# --- ops ------------------------------------------------------------------

OP_ASR: Final[str] = "asr"
OP_ASR_STREAM: Final = "asr_stream"
OP_EOT: Final[str] = "eot"
OP_TTS: Final[str] = "tts"
OP_HEALTH: Final[str] = "health"
#: Explicit "load the models now". Unlike health, this DOES load and DOES reset
#: the idle clock. Sent when the user enables voice mode, so the cold load lands
#: while they are still drawing breath rather than on their first utterance.
OP_WARM: Final[str] = "warm"

OPS: Final[frozenset[str]] = frozenset({OP_ASR, OP_ASR_STREAM, OP_EOT, OP_TTS, OP_HEALTH, OP_WARM})

#: Ops whose request is followed by exactly one length-prefixed audio payload.
# asr_stream's payload MAY be zero-length: the final flush after silence often
# has no new audio, only the request to finalize and drop the stream state.
OPS_WITH_PAYLOAD: Final[frozenset[str]] = frozenset({OP_ASR, OP_ASR_STREAM, OP_EOT})

# --- error codes ----------------------------------------------------------

ERR_BAD_REQUEST: Final[str] = "bad_request"
ERR_UNSUPPORTED: Final[str] = "unsupported_op"
ERR_TOO_LARGE: Final[str] = "payload_too_large"
ERR_BUSY: Final[str] = "busy"
ERR_INTERNAL: Final[str] = "internal"

# --- defaults -------------------------------------------------------------

#: Contract section 1. Overridden by ONEVOICE_VOICED_SOCKET.
DEFAULT_SOCKET_PATH: Final[str] = "/Users/nstephane/Dev/onevoice/react/local/run/voiced.sock"

#: The uplink is fixed at 16 kHz by the browser capture worklet.
UPLINK_SAMPLE_RATE: Final[int] = 16000


def socket_path() -> str:
    """The Unix socket both sides must agree on.

    Read from ``os.environ`` — never from ``.env``. ``config.py`` is
    pydantic-settings with ``extra="forbid"`` and an undeclared ``.env`` key
    crashes ``Settings()`` at import; that has already taken the backend down
    once. See the contract's decision 5.
    """
    return (os.getenv("ONEVOICE_VOICED_SOCKET") or "").strip() or DEFAULT_SOCKET_PATH


class ProtocolError(Exception):
    """The peer sent something that is not a valid frame. Close the connection."""


class PayloadTooLarge(ProtocolError):
    """A declared length exceeded ``MAX_CHUNK_BYTES``."""


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------


def encode_json_line(obj: dict[str, Any]) -> bytes:
    """Serialise one JSON message, newline-terminated.

    ``ensure_ascii=True`` on purpose: it keeps the payload byte-exact across the
    two interpreters and guarantees the separator byte (0x0A) can never appear
    inside a multi-byte UTF-8 sequence.
    """
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"


def decode_json_line(raw: bytes | bytearray | memoryview) -> dict[str, Any]:
    """Parse one JSON message line.

    Leading NUL bytes are tolerated and skipped. That is not decoration: a
    client that (wrongly) writes a stream terminator after an `asr` payload
    would otherwise leave four zero bytes in front of its next request line and
    desynchronise the whole connection with an error that is very hard to read
    in a log. Being forgiving here costs nothing and removes a whole class of
    integration bug.
    """
    data = bytes(raw).lstrip(b"\x00").strip()
    if not data:
        raise ProtocolError("empty request line")
    try:
        message = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProtocolError(f"malformed JSON line ({exc.__class__.__name__})") from exc
    if not isinstance(message, dict):
        raise ProtocolError(f"expected a JSON object, got {type(message).__name__}")
    return message


def encode_chunk(payload: bytes | bytearray | memoryview) -> bytes:
    """One length-prefixed binary payload.

    A zero-length payload is refused: on the wire that IS the stream terminator,
    so emitting one by accident truncates the audio.
    """
    body = bytes(payload)
    if not body:
        raise ProtocolError("refusing to encode a zero-length chunk (that is the terminator)")
    if len(body) > MAX_CHUNK_BYTES:
        raise PayloadTooLarge(f"chunk of {len(body)} bytes exceeds {MAX_CHUNK_BYTES}")
    return LENGTH_STRUCT.pack(len(body)) + body


def encode_stream_end() -> bytes:
    """The u32 zero that terminates a payload stream."""
    return STREAM_END


# ---------------------------------------------------------------------------
# Decoding (asyncio.StreamReader)
# ---------------------------------------------------------------------------


async def read_exactly(reader: asyncio.StreamReader, count: int) -> bytes | None:
    """Read exactly ``count`` bytes, or return None on a clean EOF.

    ``StreamReader.readexactly`` raises ``IncompleteReadError`` for both "the
    peer went away" and "the peer went away mid-frame". Only the second is a
    protocol error; a peer that closes between requests is normal.
    """
    if count <= 0:
        return b""
    try:
        return await reader.readexactly(count)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise ProtocolError(
            f"truncated frame: wanted {count} bytes, got {len(exc.partial)}"
        ) from exc


async def read_json_line(
    reader: asyncio.StreamReader, max_bytes: int = MAX_LINE_BYTES
) -> dict[str, Any] | None:
    """Read one JSON request/response line, or None when the peer closed."""
    try:
        raw = await reader.readuntil(b"\n")
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise ProtocolError("connection closed mid-line") from exc
    except (asyncio.LimitOverrunError, ValueError) as exc:
        # StreamReader's own buffer limit tripped before ours did.
        raise ProtocolError(f"JSON line too long ({exc.__class__.__name__})") from exc
    if len(raw) > max_bytes:
        raise ProtocolError(f"JSON line of {len(raw)} bytes exceeds {max_bytes}")
    return decode_json_line(raw)


async def read_chunk(
    reader: asyncio.StreamReader, max_bytes: int = MAX_CHUNK_BYTES
) -> bytes | None:
    """Read one length-prefixed payload.

    Returns ``b""`` for a zero length (the stream terminator) and ``None`` when
    the peer closed the connection cleanly before the prefix.
    """
    header = await read_exactly(reader, LENGTH_SIZE)
    if header is None:
        return None
    (length,) = LENGTH_STRUCT.unpack(header)
    if length == 0:
        return b""
    if length > max_bytes:
        raise PayloadTooLarge(f"declared payload of {length} bytes exceeds {max_bytes}")
    body = await read_exactly(reader, length)
    if body is None:
        raise ProtocolError(f"connection closed before a {length}-byte payload")
    return body


async def read_payload(
    reader: asyncio.StreamReader,
    max_bytes: int = MAX_CHUNK_BYTES,
    *,
    allow_empty: bool = False,
) -> bytes:
    """Read the single payload that follows an `asr`/`asr_stream`/`eot` request.

    For `asr`/`eot` an empty payload means the request was truncated -- a
    protocol error, not a valid empty request. `asr_stream`'s FINAL flush is
    the one legitimate zero-length payload: "no new audio, finish the stream"
    (``allow_empty=True``).
    """
    body = await read_chunk(reader, max_bytes)
    if body is None:
        raise ProtocolError("connection closed before the request payload")
    if not body and not allow_empty:
        raise ProtocolError("zero-length request payload (expected audio)")
    return body


async def read_stream(
    reader: asyncio.StreamReader, max_bytes: int = MAX_CHUNK_BYTES
) -> AsyncIterator[bytes]:
    """Yield payloads until the zero-length terminator.

    Only the client needs this (to consume a `tts` response); it lives here so
    both sides read the same code rather than two hand-rolled loops.
    """
    while True:
        chunk = await read_chunk(reader, max_bytes)
        if chunk is None:
            raise ProtocolError("connection closed before the stream terminator")
        if not chunk:
            return
        yield chunk


# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------


def ok(**fields: Any) -> dict[str, Any]:
    """Build a success response body."""
    body: dict[str, Any] = {"ok": True}
    body.update(fields)
    return body


def error(code: str, message: str, **fields: Any) -> dict[str, Any]:
    """Build a failure response body.

    ``message`` is for a human reading the sidecar's log or the backend's log.
    It must never contain a transcript or any part of one — contract section 4.
    """
    body: dict[str, Any] = {"ok": False, "code": code, "message": message}
    body.update(fields)
    return body


__all__ = [
    "LENGTH_STRUCT",
    "LENGTH_SIZE",
    "STREAM_END",
    "MAX_LINE_BYTES",
    "MAX_CHUNK_BYTES",
    "OP_ASR",
    "OP_EOT",
    "OP_TTS",
    "OP_HEALTH",
    "OPS",
    "OP_ASR_STREAM",
    "OPS_WITH_PAYLOAD",
    "ERR_BAD_REQUEST",
    "ERR_UNSUPPORTED",
    "ERR_TOO_LARGE",
    "ERR_BUSY",
    "ERR_INTERNAL",
    "DEFAULT_SOCKET_PATH",
    "UPLINK_SAMPLE_RATE",
    "socket_path",
    "ProtocolError",
    "PayloadTooLarge",
    "encode_json_line",
    "decode_json_line",
    "encode_chunk",
    "encode_stream_end",
    "read_exactly",
    "read_json_line",
    "read_chunk",
    "read_payload",
    "read_stream",
    "ok",
    "error",
]
