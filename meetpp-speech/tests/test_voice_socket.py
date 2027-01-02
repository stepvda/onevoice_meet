"""One Voice's voice mode on meetpp-speech's Unix socket (voice_socket.py), with fake engines.

The client side is written here from the wire format (voice_protocol.py), as One Voice's
app/voice/sidecar_client.py speaks it: one request per connection or several in a row."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import FakeSynthesizer, FakeTranscriber, make_settings
from meetpp_speech import voice_protocol as vp
from meetpp_speech.app import Service, create_app
from meetpp_speech.piper_cli import PiperVoices, _Chunker
from meetpp_speech.turn import N_FRAMES, N_MELS, TurnDetector, log_mel_spectrogram
from meetpp_speech.voice_socket import VoiceServer

FAKE_PIPER = r'''#!{python}
import os, sys, time
log = os.environ.get("HOME", "/tmp") + "/piper.log"
args = sys.argv[1:]
model = args[len(args) - 1 - args[::-1].index("-m") + 1] if "-m" in args else "?"  # after "-m piper"
with open(log, "a") as fh:
    fh.write(f"{{os.getpid()}} start {{os.path.basename(model)}} secret={{'MEETPP_SPEECH_SECRET' in os.environ}}\n")
text = sys.stdin.buffer.read()
with open(log, "a") as fh:
    fh.write(f"{{os.getpid()}} speak {{len(text)}}\n")
slow = b"slow" in text
out = sys.stdout.buffer
samples = int(os.environ.get("FAKE_SAMPLES", "11025"))
for i in range(10):
    out.write(b"\x01\x00" * (samples // 10))
    out.flush()
    if slow:
        time.sleep(0.3)
'''


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeTurn:
    name = "smart-turn-v3 (fake)"
    loaded = True

    def __init__(self, p: float = 0.83):
        self.p = p
        self.calls: list[int] = []

    def available(self) -> bool:
        return True

    def load(self) -> float:
        return 0.0

    def probability(self, audio: np.ndarray) -> float:
        self.calls.append(audio.size)
        return self.p


@pytest.fixture
def voice_env():
    """A short socket path (macOS: at most 104 bytes), a fake piper and two fake voices."""
    root = Path(tempfile.mkdtemp(prefix="vs", dir="/tmp"))
    home = root / "home"
    home.mkdir()
    voices = root / "voices"
    voices.mkdir()
    for stem, rate in (("en_US-ljspeech-medium", 22050), ("en_US-bryce-medium", 16000)):
        (voices / f"{stem}.onnx").write_bytes(b"")
        (voices / f"{stem}.onnx.json").write_text(json.dumps({"audio": {"sample_rate": rate}}))
    fake = root / "python"
    fake.write_text(FAKE_PIPER.format(python=sys.executable))
    fake.chmod(0o755)
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = str(home)  # the child's HOME: where the fake piper writes its log
    os.environ["MEETPP_SPEECH_SECRET"] = "must-not-reach-piper"
    try:
        yield {"root": root, "sock": str(root / "v.sock"), "voices": voices, "python": fake, "log": home / "piper.log"}
    finally:
        os.environ.pop("MEETPP_SPEECH_SECRET", None)
        if old_home is not None:
            os.environ["HOME"] = old_home
        shutil.rmtree(root, ignore_errors=True)


def make_server(env, transcriber=None, turn=None, spare=True, **kw) -> VoiceServer:
    settings = make_settings(voice_socket=env["sock"], piper_python=env["python"], piper_voices=env["voices"], **kw)
    svc = Service(settings, transcriber or FakeTranscriber(), FakeSynthesizer())
    piper = PiperVoices(env["python"], env["voices"], settings.piper_default_voice, spare=spare, idle_s=0.5)
    return VoiceServer(svc, settings, turn=turn or FakeTurn(), piper=piper)


def pcm(seconds: float, rate: int = 16000) -> bytes:
    t = np.arange(int(rate * seconds)) / rate
    return (0.2 * np.sin(2 * np.pi * 220 * t) * 32767).astype("<i2").tobytes()


async def call(path: str, request: dict, payload: bytes | None = None, *, frames: bool = False):
    reader, writer = await asyncio.open_unix_connection(path, limit=vp.MAX_LINE_BYTES + 1024)
    try:
        writer.write(vp.encode_json_line(request))
        if payload is not None:
            writer.write(vp.LENGTH_STRUCT.pack(len(payload)) + payload)
        await writer.drain()
        resp = await vp.read_json_line(reader)
        if frames and resp and resp.get("ok"):
            chunks = [c async for c in vp.read_stream(reader)]
            return resp, chunks
        return resp
    finally:
        writer.close()


def piper_log(env) -> list[list[str]]:
    p = env["log"]
    return [line.split() for line in p.read_text().splitlines()] if p.exists() else []


# --------------------------------------------------------------------------- health, asr
@pytest.mark.anyio
async def test_health_lists_piper_and_kokoro_voices_and_no_streaming(voice_env):
    server = make_server(voice_env)
    await server.start()
    try:
        h = await call(voice_env["sock"], {"op": "health"})
    finally:
        await server.close()
    assert h["ok"] is True and h["loaded"] is True and h["stream_asr"] is False
    ids = [v["id"] for v in h["voices"]]
    # piper voices (folder order), then the offered Kokoro voices this Kokoro has, in the picker's order
    assert ids == ["en_US-bryce-medium", "en_US-ljspeech-medium", "af_heart", "am_michael", "bm_george"]
    assert {v["id"]: v["sr"] for v in h["voices"]}["en_US-bryce-medium"] == 16000
    assert h["engines"]["asr"] == "whisper-large-v3-turbo (meetpp-speech)"
    assert h["engines"]["eot"] == "smart-turn-v3 (fake)" and h["engines"]["tts"] == "piper-cli/en_US-ljspeech-medium"
    assert h["server"] == "meetpp-speech"


@pytest.mark.anyio
async def test_asr_detects_the_language_and_echoes_the_generation(voice_env):
    tr = FakeTranscriber(text="Hoe laat gaat de trein?")
    server = make_server(voice_env, transcriber=tr)
    await server.start()
    try:
        r = await call(voice_env["sock"], {"op": "asr", "gen": 7, "sr": 16000}, pcm(1.0))
    finally:
        await server.close()
    assert r == {"ok": True, "text": "Hoe laat gaat de trein?", "ms": r["ms"], "gen": 7}
    assert tr.calls == [(1.0, None, None)]  # no language: Whisper detects it


@pytest.mark.anyio
async def test_asr_takes_a_configured_language_and_resamples(voice_env):
    tr = FakeTranscriber()
    server = make_server(voice_env, transcriber=tr, voice_language="nl")
    await server.start()
    try:
        r = await call(voice_env["sock"], {"op": "asr", "sr": 48000}, pcm(1.0, 48000))
    finally:
        await server.close()
    assert r["ok"] and tr.calls[0][1] == "nl" and abs(tr.calls[0][0] - 1.0) < 0.01


@pytest.mark.anyio
async def test_asr_answers_a_tiny_clip_without_the_model(voice_env):
    tr = FakeTranscriber()
    server = make_server(voice_env, transcriber=tr)
    await server.start()
    try:
        r = await call(voice_env["sock"], {"op": "asr", "gen": 3}, pcm(0.1))
    finally:
        await server.close()
    assert r["ok"] and r["text"] == "" and r["gen"] == 3 and tr.calls == []


@pytest.mark.anyio
async def test_a_partial_never_waits_behind_a_line(voice_env):
    """A partial while Whisper works is refused at once (busy, no breaker for the client); the
    final line after it is transcribed."""
    tr = FakeTranscriber(delay=0.4)
    server = make_server(voice_env, transcriber=tr)
    await server.start()
    try:
        final = asyncio.create_task(call(voice_env["sock"], {"op": "asr", "kind": "final"}, pcm(1.0)))
        await asyncio.sleep(0.1)
        t = time.perf_counter()
        partial = await call(voice_env["sock"], {"op": "asr", "kind": "partial"}, pcm(1.0))
        refused_in = time.perf_counter() - t
        done = await final
        h = await call(voice_env["sock"], {"op": "health"})
    finally:
        await server.close()
    assert partial["ok"] is False and partial["code"] == "busy" and partial["retry_after"] == 1
    assert refused_in < 0.2
    assert done["ok"] and done["text"] == "hello world"
    assert h["counts"]["asr_partial_busy"] == 1 and h["counts"]["asr_final"] == 1


@pytest.mark.anyio
async def test_asr_stream_is_unsupported_and_the_connection_stays_usable(voice_env):
    server = make_server(voice_env)
    await server.start()
    try:
        reader, writer = await asyncio.open_unix_connection(voice_env["sock"])
        payload = pcm(0.5)
        writer.write(vp.encode_json_line({"op": "asr_stream", "sid": "u1", "final": False}))
        writer.write(vp.LENGTH_STRUCT.pack(len(payload)) + payload)
        writer.write(vp.encode_json_line({"op": "health"}))
        await writer.drain()
        first = await vp.read_json_line(reader)
        second = await vp.read_json_line(reader)
        writer.close()
    finally:
        await server.close()
    assert first["ok"] is False and first["code"] == "unsupported_op"
    assert second["ok"] is True and "voices" in second  # the payload was consumed


@pytest.mark.anyio
async def test_an_unknown_op_closes_the_connection(voice_env):
    server = make_server(voice_env)
    await server.start()
    try:
        reader, writer = await asyncio.open_unix_connection(voice_env["sock"])
        writer.write(vp.encode_json_line({"op": "format_disk"}))
        await writer.drain()
        line = await vp.read_json_line(reader)
        writer.close()
    finally:
        await server.close()
    assert line is None


@pytest.mark.anyio
async def test_eot_scores_the_tail(voice_env):
    turn = FakeTurn(p=0.91)
    server = make_server(voice_env, turn=turn)
    await server.start()
    try:
        r = await call(voice_env["sock"], {"op": "eot", "sr": 16000, "gen": 2}, pcm(2.0))
    finally:
        await server.close()
    assert r["ok"] and r["p"] == 0.91 and r["gen"] == 2 and turn.calls == [32000]


# --------------------------------------------------------------------------- tts
@pytest.mark.anyio
async def test_piper_speaks_the_default_voice_then_uses_the_spare(voice_env):
    server = make_server(voice_env)
    await server.start()
    try:
        r1, c1 = await call(voice_env["sock"], {"op": "tts", "text": "Hello there."}, frames=True)
        await asyncio.sleep(0.3)  # the spare starts once the first audio is out
        r2, c2 = await call(voice_env["sock"], {"op": "tts", "text": "And again."}, frames=True)
        h = await call(voice_env["sock"], {"op": "health"})
    finally:
        await server.close()
    assert r1 == {"ok": True, "sr": 22050} and r2["sr"] == 22050
    assert sum(map(len, c1)) == 10 * (11025 // 10) * 2  # everything the fake piper wrote
    assert all(len(c) % 2 == 0 for c in c1 + c2)
    assert max(len(c) for c in c1) <= int(22050 * 0.1) * 2
    assert h["piper"]["spare_hits"] >= 1
    lines = piper_log(voice_env)
    assert all(l[2] == "en_US-ljspeech-medium.onnx" for l in lines if l[1] == "start")
    assert all(l[3] == "secret=False" for l in lines if l[1] == "start")  # the child never gets the secret


@pytest.mark.anyio
async def test_piper_uses_the_voice_asked_for_and_falls_back_for_an_unknown_one(voice_env):
    server = make_server(voice_env, spare=False)
    await server.start()
    try:
        r1, _ = await call(voice_env["sock"], {"op": "tts", "text": "Hi.", "voice": "en_US-bryce-medium"}, frames=True)
        r2, c2 = await call(voice_env["sock"], {"op": "tts", "text": "Hi.", "voice": "../../etc/passwd"}, frames=True)
    finally:
        await server.close()
    assert r1["sr"] == 16000 and r2["sr"] == 22050 and c2
    started = [l[2] for l in piper_log(voice_env) if l[1] == "start"]
    assert started == ["en_US-bryce-medium.onnx", "en_US-ljspeech-medium.onnx"]


@pytest.mark.anyio
async def test_kokoro_voices_use_this_services_kokoro(voice_env):
    server = make_server(voice_env)
    await server.start()
    try:
        r, chunks = await call(voice_env["sock"], {"op": "tts", "text": "Hello.", "voice": "af_heart", "gen": 5},
                               frames=True)
    finally:
        await server.close()
    assert r == {"ok": True, "sr": 24000, "gen": 5}
    assert sum(map(len, chunks)) == int(24000 * 0.8) * 2
    assert not piper_log(voice_env)  # piper was not involved


@pytest.mark.anyio
async def test_a_barge_in_stops_the_piper_child(voice_env):
    server = make_server(voice_env, spare=False)
    await server.start()
    try:
        reader, writer = await asyncio.open_unix_connection(voice_env["sock"])
        writer.write(vp.encode_json_line({"op": "tts", "text": "slow slow slow"}))
        await writer.drain()
        assert (await vp.read_json_line(reader))["ok"]
        assert await vp.read_chunk(reader)  # the first audio
        writer.close()  # the barge-in
        await asyncio.sleep(1.5)
        speaking = [int(l[0]) for l in piper_log(voice_env) if l[1] == "speak"]
        h = await call(voice_env["sock"], {"op": "health"})
    finally:
        await server.close()
    assert len(speaking) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(speaking[0], 0)
    assert h["ok"]


@pytest.mark.anyio
async def test_empty_and_oversized_clauses_are_refused(voice_env):
    server = make_server(voice_env)
    await server.start()
    try:
        empty = await call(voice_env["sock"], {"op": "tts", "text": "  "})
        huge = await call(voice_env["sock"], {"op": "tts", "text": "a" * 8001})
    finally:
        await server.close()
    assert empty["code"] == "bad_request" and huge["code"] == "payload_too_large"


# --------------------------------------------------------------------------- access and lifecycle
@pytest.mark.anyio
async def test_a_user_not_listed_is_refused(voice_env):
    server = make_server(voice_env, voice_peer_uids=(os.getuid() + 12345,))
    await server.start()
    try:
        reader, writer = await asyncio.open_unix_connection(voice_env["sock"])
        writer.write(vp.encode_json_line({"op": "health"}))
        await writer.drain()
        line = await vp.read_json_line(reader)
        writer.close()
    finally:
        await server.close()
    assert line is None


@pytest.mark.anyio
async def test_the_socket_gets_its_mode_replaces_a_stale_one_and_is_removed(voice_env):
    import socket as pysocket

    stale = pysocket.socket(pysocket.AF_UNIX)
    stale.bind(voice_env["sock"])
    stale.close()
    server = make_server(voice_env)
    await server.start()
    mode = stat.S_IMODE(os.stat(voice_env["sock"]).st_mode)
    await server.close()
    assert mode == 0o660 and not os.path.exists(voice_env["sock"])


@pytest.mark.anyio
async def test_a_file_in_the_way_is_never_deleted(voice_env):
    Path(voice_env["sock"]).write_text("not a socket")
    server = make_server(voice_env)
    with pytest.raises(RuntimeError):
        await server.start()
    assert Path(voice_env["sock"]).read_text() == "not a socket"


def test_the_service_starts_the_socket_when_configured(voice_env):
    settings = dict(voice_socket=voice_env["sock"], piper_python=voice_env["python"], piper_voices=voice_env["voices"],
                    turn_model=voice_env["root"] / "missing.onnx")
    app = create_app(make_settings(**settings), FakeTranscriber(), FakeSynthesizer())
    with TestClient(app) as c:
        assert c.get("/health").json()["voice_socket"] is True
        assert stat.S_ISSOCK(os.stat(voice_env["sock"]).st_mode)
        h = asyncio.run(call(voice_env["sock"], {"op": "health"}))
        assert h["engines"]["eot"].startswith("null")  # no turn model: turns end on silence
    assert not os.path.exists(voice_env["sock"])


def test_the_service_runs_without_a_voice_socket():
    app = create_app(make_settings(), FakeTranscriber(), FakeSynthesizer())
    with TestClient(app) as c:
        assert c.get("/health").json()["voice_socket"] is False


# --------------------------------------------------------------------------- helpers
def test_log_mel_has_the_models_shape():
    feats = log_mel_spectrogram(np.zeros(N_FRAMES * 160, dtype=np.float32))
    assert feats.shape == (N_MELS, N_FRAMES) and feats.dtype == np.float32


def test_no_turn_model_means_done():
    t = TurnDetector(Path("/nonexistent/smart-turn.onnx"))
    assert not t.available() and t.probability(np.ones(16000, dtype=np.float32)) == 1.0


def test_chunker_keeps_whole_samples():
    ch = _Chunker(22050)
    out = ch.push(b"\x01" * 1001) + ch.push(b"\x02" * 5000) + ch.finish()
    assert all(len(c) % 2 == 0 for c in out) and sum(map(len, out)) == 6000
