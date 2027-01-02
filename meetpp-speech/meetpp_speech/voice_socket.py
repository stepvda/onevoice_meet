"""One Voice's voice mode on meetpp-speech: voiced's Unix-socket protocol (voice_protocol.py).

One Voice used to run its own speech sidecar for voice mode (voiced: parakeet, Smart Turn,
piper, Kokoro) next to this service on the same Mac. This listener speaks voiced's protocol so
voice mode can use this service instead, and the Mac keeps one set of speech models:

  asr     Whisper, through the same SttGate as Meet. `"kind":"partial"` (the live text while the
          person still speaks) runs only on free capacity and is refused at once otherwise
          (priority=interim); every other kind waits like one of Meet's own lines. No language
          is sent: Whisper detects it (MEETPP_SPEECH_VOICE_LANGUAGE fixes one).
  eot     Smart Turn v3 (turn.py) on the CPU.
  tts     piper voices through the piper CLI (piper_cli.py), Kokoro voices through this
          service's Kokoro, behind the same slot and queue as Meet's /tts.
  health  engines and voices, free. warm: start a piper spare. asr_stream: unsupported_op.

Who may connect: the socket's folder and mode (install-daemon.sh: _meetpp:staff 750, socket
660) and the peer's user id (getpeereid), which must be in MEETPP_SPEECH_VOICE_PEER_UIDS.
Nothing here logs a transcript or a clause: lengths, durations and codes only."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import functools
import logging
import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import numpy as np

from . import __version__
from . import voice_protocol as vp
from .audio import TARGET_SR, resample
from .piper_cli import PiperVoices
from .repetition import detect_repetition
from .turn import TurnDetector

log = logging.getLogger("meetpp_speech.voice")

MIN_AUDIO_S = 0.2          # as voiced: shorter is answered with "" without running Whisper
KOKORO_RATE = 24000
CHUNK_MS = 100
BUSY_RETRY_AFTER_S = 1
ASR_KINDS = ("partial", "speculative", "final")
_END = object()


def pcm16_to_float32(raw: bytes) -> np.ndarray:
    n = len(raw) // 2
    return np.frombuffer(raw[:n * 2], dtype="<i2").astype(np.float32) / 32768.0


def float32_to_pcm16(x: np.ndarray) -> bytes:
    return np.clip(np.asarray(x, dtype=np.float32) * 32767.0, -32768, 32767).astype("<i2").tobytes()


def peer_uid(sock) -> int | None:
    """The connecting process's user id (macOS/BSD getpeereid), or None if it can't be read."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        uid, gid = ctypes.c_uint32(), ctypes.c_uint32()
        if libc.getpeereid(sock.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
            return None
        return int(uid.value)
    except Exception:
        return None


class VoiceServer:
    def __init__(self, svc: Any, settings: Any, *, turn: TurnDetector | None = None,
                 piper: PiperVoices | None = None):
        self.svc = svc
        self.settings = settings
        self.turn = turn if turn is not None else TurnDetector(settings.turn_model, settings.turn_threads)
        self.piper = piper if piper is not None else PiperVoices(
            settings.piper_python, settings.piper_voices, settings.piper_default_voice,
            spare=settings.piper_spare, idle_s=settings.piper_idle_s)
        self.allowed_uids = set(settings.voice_peer_uids) or {os.getuid()}
        self.turn_pool = ThreadPoolExecutor(1, thread_name_prefix="turn")
        self.piper_pool = ThreadPoolExecutor(2, thread_name_prefix="piper")
        self._server: asyncio.base_events.Server | None = None
        self._inode: int | None = None
        self._reaper: asyncio.Task | None = None
        self._active = 0
        self.counts: dict[str, int] = {}

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        path = self.settings.voice_socket
        if self.turn.available() and not self.turn.loaded:
            try:
                dt = await asyncio.to_thread(self.turn.load)
                log.info("voice: %s loaded in %.2fs", self.turn.name, dt)
            except Exception:
                log.exception("voice: the turn model failed to load; turns end on silence only")
        elif not self.turn.available():
            log.warning("voice: no turn model at %s; turns end on silence only", self.settings.turn_model)
        if not self.piper.available():
            log.warning("voice: piper is not installed (%s, %s); piper voices are off",
                        self.settings.piper_python, self.settings.piper_voices)
        with contextlib.suppress(FileNotFoundError):
            st = os.lstat(path)
            if not stat.S_ISSOCK(st.st_mode):
                raise RuntimeError(f"{path} exists and is not a socket")
            os.unlink(path)  # left by a previous run
        self._server = await asyncio.start_unix_server(self._handle, path=path, limit=vp.MAX_LINE_BYTES + 1024)
        os.chmod(path, self.settings.voice_socket_mode)
        self._inode = os.stat(path).st_ino
        self._reaper = asyncio.create_task(self._reap())
        log.info("voice: listening on %s (users %s)", path, ",".join(str(u) for u in sorted(self.allowed_uids)))

    async def close(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), timeout=2)
        path = self.settings.voice_socket
        with contextlib.suppress(OSError):
            if self._inode is not None and os.stat(path).st_ino == self._inode:
                os.unlink(path)  # only our own socket, never a newer instance's
        self.piper.close()
        self.turn_pool.shutdown(wait=False, cancel_futures=True)
        self.piper_pool.shutdown(wait=False, cancel_futures=True)

    async def _reap(self) -> None:
        while True:
            await asyncio.sleep(60)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.piper.reap_idle)

    def _count(self, key: str) -> None:
        self.counts[key] = self.counts.get(key, 0) + 1

    # ---------------------------------------------------------------- connections
    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        uid = peer_uid(writer.get_extra_info("socket"))
        if uid is None or uid not in self.allowed_uids:
            log.warning("voice: refused a connection from user %s", uid)
            writer.close()
            return
        try:
            while True:
                request = await vp.read_json_line(reader)
                if request is None:
                    break
                await self._dispatch(request, reader, writer)
        except (ConnectionResetError, BrokenPipeError):
            pass  # the client dropped the connection: a barge-in or a timeout on its side
        except vp.ProtocolError as exc:
            log.warning("voice: protocol error (%s); connection closed", exc)
        except Exception:
            log.exception("voice: connection failed")
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    async def _respond(self, writer: asyncio.StreamWriter, body: dict) -> None:
        writer.write(vp.encode_json_line(body))
        await writer.drain()

    @staticmethod
    def _rate(request: dict) -> int:
        try:
            rate = int(request.get("sr") or vp.UPLINK_SAMPLE_RATE)
        except (TypeError, ValueError):
            rate = vp.UPLINK_SAMPLE_RATE
        return rate if 4000 <= rate <= 192000 else vp.UPLINK_SAMPLE_RATE

    def _audio(self, request: dict, payload: bytes) -> np.ndarray:
        audio = pcm16_to_float32(payload)
        rate = self._rate(request)
        return resample(audio, rate, TARGET_SR) if rate != TARGET_SR and audio.size else audio

    @staticmethod
    def _with_gen(request: dict, body: dict) -> dict:
        if "gen" in request:
            body["gen"] = request["gen"]
        return body

    async def _dispatch(self, request: dict, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        op = str(request.get("op") or "").strip().lower()
        if op not in vp.OPS:
            # An unknown op may carry a payload we can't skip: the channel ends here.
            raise vp.ProtocolError(f"unsupported op {op[:32]!r}")
        payload = b""
        if op in vp.OPS_WITH_PAYLOAD:
            # Read the payload even when refusing, or the audio would be parsed as the next line.
            payload = await vp.read_payload(reader, allow_empty=(op == vp.OP_ASR_STREAM))
        if op == vp.OP_HEALTH:
            await self._respond(writer, vp.ok(**self.health()))
            return
        if op == vp.OP_WARM:
            voice = request.get("voice") if isinstance(request.get("voice"), str) else None
            t = time.perf_counter()
            loaded = await asyncio.get_running_loop().run_in_executor(self.piper_pool, self.piper.warm, voice)
            log.info("voice: warm in %.0f ms (piper spare %s)", (time.perf_counter() - t) * 1000, loaded)
            await self._respond(writer, vp.ok(loaded=bool(getattr(self.svc.stt, "loaded", False))))
            return
        if op == vp.OP_ASR_STREAM:
            await self._respond(writer, vp.error(vp.ERR_UNSUPPORTED, "asr engine has no streaming path"))
            return
        if self._active >= self.settings.voice_max_concurrency:
            self._count("busy")
            await self._respond(writer, vp.error(vp.ERR_BUSY, "at capacity", retry_after=BUSY_RETRY_AFTER_S))
            return
        self._active += 1
        try:
            if op == vp.OP_ASR:
                await self._op_asr(request, payload, writer)
            elif op == vp.OP_EOT:
                await self._op_eot(request, payload, writer)
            else:
                await self._op_tts(request, writer)
        finally:
            self._active -= 1

    # ---------------------------------------------------------------- health
    def kokoro_voices(self) -> list[str]:
        tts = self.svc.tts
        if not getattr(tts, "loaded", False):
            return []
        return [v for v in self.settings.voice_kokoro_voices if v in tts.voices]

    def health(self) -> dict[str, Any]:
        """As voiced's health: loads nothing."""
        stt_loaded = bool(getattr(self.svc.stt, "loaded", False))
        piper_ok = self.piper.available()
        return {
            "loaded": stt_loaded,
            "engines": {
                "asr": f"whisper-{self.settings.model_name} (meetpp-speech)" if stt_loaded else None,
                "eot": self.turn.name,
                "tts": f"piper-cli/{self.piper.default_voice}" if piper_ok else None,
                "kokoro": "kokoro-onnx" if getattr(self.svc.tts, "loaded", False) else None,
            },
            "inflight": self._active,
            "voices": (self.piper.voices() if piper_ok else [])
                      + [{"id": v, "sr": KOKORO_RATE} for v in self.kokoro_voices()],
            "stream_asr": False,  # no incremental decode: the bridge sends batch partials instead
            "counts": dict(self.counts),
            "piper": {"cold_starts": self.piper.cold_starts, "spare_hits": self.piper.spare_hits},
            "pid": os.getpid(),
            "server": "meetpp-speech",
            "version": __version__,
        }

    # ---------------------------------------------------------------- asr
    async def _op_asr(self, request: dict, payload: bytes, writer: asyncio.StreamWriter) -> None:
        from .app import Busy  # the gate's refusal (app.py imports this module)

        kind = str(request.get("kind") or "final").lower()
        kind = kind if kind in ASR_KINDS else "final"
        audio = self._audio(request, payload)
        duration = audio.size / TARGET_SR
        if duration < MIN_AUDIO_S:
            await self._respond(writer, self._with_gen(request, vp.ok(text="", ms=0.0)))
            return
        if duration > self.settings.max_audio_s:
            await self._respond(writer, vp.error(vp.ERR_TOO_LARGE, f"audio longer than "
                                                                   f"{self.settings.max_audio_s:.0f}s"))
            return
        stt = self.svc.stt
        lang = str(request.get("lang") or self.settings.voice_language or "").strip().lower() or None
        if lang and hasattr(stt, "supports_language") and not stt.supports_language(lang):
            lang = None
        gate = self.svc.gate.interim_slot() if kind == "partial" else self.svc.gate.slot(duration)
        t_queued = time.perf_counter()
        try:
            async with gate:
                t = time.perf_counter()
                run = functools.partial(stt.transcribe, audio, lang, None)
                result = await asyncio.get_running_loop().run_in_executor(self.svc.stt_pool, run)
                ms = (time.perf_counter() - t) * 1000.0
        except Busy:
            self._count(f"asr_{kind}_busy")
            await self._respond(writer, vp.error(vp.ERR_BUSY, "speech recognition busy",
                                                 retry_after=BUSY_RETRY_AFTER_S))
            return
        except Exception:
            self._count("asr_failed")
            log.exception("voice: asr failed (%.1fs audio)", duration)
            await self._respond(writer, vp.error(vp.ERR_INTERNAL, "asr failed"))
            return
        text = result.get("text") or ""
        rep = detect_repetition(text)
        if rep.found:
            text = rep.text
            log.warning("voice: repetition loop in a %.1fs utterance", duration)
        self._count(f"asr_{kind}")
        wait_ms = (t - t_queued) * 1000.0
        log.info("voice: asr %s %.1fs audio %.0f ms (wait %.0f ms) lang=%s chars=%d",
                 kind, duration, ms, wait_ms, result.get("language") or "?", len(text))
        body = vp.ok(text=text, ms=round(ms, 1))
        if result.get("language"):
            body["lang"] = result["language"]
        await self._respond(writer, self._with_gen(request, body))

    # ---------------------------------------------------------------- eot
    async def _op_eot(self, request: dict, payload: bytes, writer: asyncio.StreamWriter) -> None:
        audio = self._audio(request, payload)
        t = time.perf_counter()
        p = await asyncio.get_running_loop().run_in_executor(self.turn_pool, self.turn.probability, audio)
        self._count("eot")
        await self._respond(writer, self._with_gen(
            request, vp.ok(p=round(float(p), 4), ms=round((time.perf_counter() - t) * 1000.0, 1))))

    # ---------------------------------------------------------------- tts
    async def _op_tts(self, request: dict, writer: asyncio.StreamWriter) -> None:
        text = request.get("text")
        voice = request.get("voice") if isinstance(request.get("voice"), str) else None
        if not isinstance(text, str) or not text.strip():
            await self._respond(writer, vp.error(vp.ERR_BAD_REQUEST, "tts requires a non-empty text"))
            return
        if len(text) > 8000:
            await self._respond(writer, vp.error(vp.ERR_TOO_LARGE, f"clause of {len(text)} chars is too long"))
            return
        tts = self.svc.tts
        if voice and getattr(tts, "loaded", False) and voice in tts.voices:
            await self._kokoro(request, text, voice, writer)
            return
        chosen = self.piper.resolve(voice) if self.piper.python.is_file() else None
        if chosen is None:
            if self.kokoro_voices():  # no piper here: speak with Kokoro rather than not at all
                await self._kokoro(request, text, self.kokoro_voices()[0], writer)
                return
            await self._respond(writer, vp.error(vp.ERR_INTERNAL, "no voice installed"))
            return
        await self._piper(request, text, chosen, writer)

    async def _kokoro(self, request: dict, text: str, voice: str, writer: asyncio.StreamWriter) -> None:
        svc, s = self.svc, self.settings
        if svc.tts_running + svc.tts_waiting >= s.tts_parallel + s.tts_queue_max:
            self._count("tts_busy")
            await self._respond(writer, vp.error(vp.ERR_BUSY, "tts busy", retry_after=2))
            return
        svc.tts_waiting += 1
        try:
            await svc.tts_sem.acquire()
        finally:
            svc.tts_waiting -= 1
        svc.tts_running += 1
        t = time.perf_counter()
        try:
            run = functools.partial(svc.tts.synthesize, text, voice, 1.0)
            pcm, sr = await asyncio.get_running_loop().run_in_executor(svc.tts_pool, run)
        except Exception:
            self._count("tts_failed")
            log.exception("voice: kokoro failed (%d chars)", len(text))
            await self._respond(writer, vp.error(vp.ERR_INTERNAL, "tts failed"))
            return
        finally:
            svc.tts_running -= 1
            svc.tts_sem.release()
        first_ms = (time.perf_counter() - t) * 1000.0
        raw = float32_to_pcm16(pcm)
        step = max(2, int(sr * CHUNK_MS / 1000) * 2)
        await self._respond(writer, self._with_gen(request, vp.ok(sr=int(sr))))
        for i in range(0, len(raw), step):
            writer.write(vp.encode_chunk(raw[i:i + step]))
            await writer.drain()
        writer.write(vp.encode_stream_end())
        await writer.drain()
        self._count("tts_kokoro")
        log.info("voice: tts kokoro chars=%d audio %.1fs first audio %.0f ms", len(text), len(pcm) / sr, first_ms)

    async def _piper(self, request: dict, text: str, voice: str, writer: asyncio.StreamWriter) -> None:
        loop = asyncio.get_running_loop()
        sr = self.piper.sample_rate(voice)
        await self._respond(writer, self._with_gen(request, vp.ok(sr=int(sr))))
        queue: asyncio.Queue = asyncio.Queue()  # unbounded: a clause is a few hundred KB at most
        cancel = threading.Event()
        t = time.perf_counter()

        def produce() -> None:
            chunks = self.piper.stream(text, voice, cancel)
            try:
                for chunk in chunks:
                    if cancel.is_set():
                        break
                    loop.call_soon_threadsafe(queue.put_nowait, chunk)
            except Exception as exc:
                log.error("voice: piper failed (%s, %d chars)", exc.__class__.__name__, len(text))
            finally:
                with contextlib.suppress(Exception):
                    chunks.close()  # kills the child on a barge-in, on the thread that iterated it
                loop.call_soon_threadsafe(queue.put_nowait, _END)

        producer = loop.run_in_executor(self.piper_pool, produce)
        sent = 0
        first_ms = None
        try:
            while True:
                item = await queue.get()
                if item is _END:
                    break
                if first_ms is None:
                    first_ms = (time.perf_counter() - t) * 1000.0
                writer.write(vp.encode_chunk(item))
                await writer.drain()
                sent += len(item)
            writer.write(vp.encode_stream_end())
            await writer.drain()
        finally:
            cancel.set()
            with contextlib.suppress(Exception):
                await producer
        self._count("tts_piper")
        log.info("voice: tts piper chars=%d audio %.1fs first audio %s ms", len(text), sent / 2 / sr,
                 "none" if first_ms is None else f"{first_ms:.0f}")
