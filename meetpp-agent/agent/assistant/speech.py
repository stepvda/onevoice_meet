"""The assistant's voice in the meeting (ANS-2..7, LIS-5).

* `SentenceChunker` groups the answer's text into what is synthesised in
  one go: the first piece early (it starts the voice: at the first sentence
  end or clause of FIRST_MIN characters, whichever comes first), the rest in
  whole sentences, long sentences cut at a clause (same limits as TI One
  Voice's voice mode, services/voice ServerClauseChunker).
* `Speaker` publishes one microphone track and plays clips through a small
  `rtc.AudioSource` queue. Synthesis of the next sentence runs while the
  current one plays (meetpp-speech synthesises one clip at a time, whole).
  `interrupt()` drops what is queued in the source at once (clear_queue),
  cancels the synthesis in flight and forgets the rest: everyone hears it
  stop together (LIS-5), and nothing queued is played afterwards.
* Fillers: a pre-synthesised clip ("One moment.") is queued with its audio
  (`say_pcm`), so it plays at once; it does not count in the measurements.
* Measurements (ANS-3): time from a sentence's text to its first audio
  frame, and from the question to the first audio of the answer.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import time
import wave
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import numpy as np

log = logging.getLogger("meetpp.assistant")

FIRST_MIN = 12
MIN = 40
SOFT_CLAUSE_MIN = 90
MAX = 160
FRAME_MS = 20
SOURCE_QUEUE_MS = 200
# A sentence end: punctuation (+ closing quotes/brackets) followed by space
# or the end of the text so far, or a line break.
_BOUNDARY = re.compile(r"[.!?…]['\")\]]*(?:\s+|$)|\n\s*")
_CLAUSE = re.compile(r"[,;:—–]\s")


class SentenceChunker:
    def __init__(self) -> None:
        self.buf = ""
        self.emitted = 0

    def push(self, text: str) -> list[str]:
        self.buf += text
        out: list[str] = []
        while True:
            piece = self._take()
            if piece is None:
                break
            out.append(piece)
        return out

    def _take(self) -> str | None:
        b = self.buf
        minimum = FIRST_MIN if self.emitted == 0 else MIN
        # The EARLIEST sentence end past the minimum, inside the buffer or at
        # its end: when several sentences arrive at once, the first one is
        # spoken first and soonest (ANS-3), never all of them as one piece.
        sentence = None
        for mt in _BOUNDARY.finditer(b):
            if len(b[: mt.end()].strip()) >= minimum:
                sentence = mt.end()
                break
        if self.emitted == 0:
            # The voice starts at the first clause when it ends before the
            # first sentence does.
            for mt in _CLAUSE.finditer(b):
                end = mt.end()
                if (sentence is not None and end >= sentence) or end > MAX:
                    break
                if len(b[:end].strip()) >= FIRST_MIN:
                    return self._cut(end)
        if sentence is not None and sentence <= MAX:
            return self._cut(sentence)
        # (a sentence longer than MAX: cut it at a clause below)
        if len(b) >= SOFT_CLAUSE_MIN:
            cuts = [mt.end() for mt in _CLAUSE.finditer(b) if SOFT_CLAUSE_MIN // 2 <= mt.end() <= MAX]
            if cuts:
                return self._cut(cuts[-1])
        if len(b) >= MAX:
            sp = b.rfind(" ", 0, MAX)
            return self._cut(sp if sp > MAX // 2 else MAX)
        return None

    def _cut(self, i: int) -> str | None:
        piece, self.buf = self.buf[:i].strip(), self.buf[i:]
        if not piece:
            return None
        self.emitted += 1
        return piece

    def flush(self) -> str | None:
        piece, self.buf = self.buf.strip(), ""
        if piece:
            self.emitted += 1
            return piece
        return None


def wav_to_pcm(data: bytes) -> tuple[np.ndarray, int]:
    """WAV bytes → int16 mono samples and the sample rate."""
    with wave.open(io.BytesIO(data), "rb") as w:
        sr, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError(f"unsupported WAV sample width {width}")
    pcm = np.frombuffer(raw, dtype=np.int16)
    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1).astype(np.int16)
    return pcm, sr


def resample_int16(pcm: np.ndarray, sr: int, target: int) -> np.ndarray:
    if sr == target or not len(pcm):
        return pcm
    n = int(round(len(pcm) * target / sr))
    x = np.linspace(0, len(pcm) - 1, n)
    return np.interp(x, np.arange(len(pcm)), pcm.astype(np.float32)).astype(np.int16)


Synth = Callable[[str], Awaitable[tuple[np.ndarray, int]]]


@dataclass
class Clip:
    gen: int
    answer_id: int | None
    text: str
    created: float = field(default_factory=time.monotonic)
    # Pre-synthesised audio (a filler): played as is, not measured.
    pcm: np.ndarray | None = None
    sr: int = 0
    filler: bool = False


class Speaker:
    """One voice track; one answer plays at a time, in order."""

    def __init__(
        self,
        *,
        synth: Synth,
        source=None,
        sample_rate: int = 24000,
        clock: Callable[[], float] = time.monotonic,
        on_first_audio: Callable[[Clip, float], None] | None = None,
    ) -> None:
        self.synth = synth
        self.sample_rate = sample_rate
        self.source = source
        self.track = None
        self._clock = clock
        self.on_first_audio = on_first_audio
        self.gen = 0
        self._texts: asyncio.Queue[Clip | None] = asyncio.Queue()
        self._audio: asyncio.Queue[tuple[Clip, np.ndarray] | None] = asyncio.Queue(maxsize=2)
        self._tasks: list[asyncio.Task] = []
        self._synth_task: asyncio.Task | None = None
        self.playing = False  # frames are being pushed for the current gen
        self.played_until = 0.0  # monotonic time the last audio ends playing
        self.spoken: list[tuple[float, str]] = []  # (time, text) for the echo guard
        self.synth_ms: list[int] = []
        self.first_audio_ms: list[int] = []

    # ── LiveKit track ──
    def make_track(self):
        from livekit import rtc

        if self.source is None:
            self.source = rtc.AudioSource(self.sample_rate, 1, queue_size_ms=SOURCE_QUEUE_MS)
        self.track = rtc.LocalAudioTrack.create_audio_track("assistant-voice", self.source)
        return self.track

    async def publish(self, room) -> None:
        from livekit import rtc

        track = self.make_track()
        opts = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        await room.local_participant.publish_track(track, opts)

    def start(self) -> None:
        if not self._tasks:
            self._tasks = [
                asyncio.create_task(self._synth_loop(), name="assistant-synth"),
                asyncio.create_task(self._play_loop(), name="assistant-play"),
            ]

    async def close(self) -> None:
        self.interrupt()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._tasks = []

    # ── speaking ──
    def new_generation(self) -> int:
        self.gen += 1
        return self.gen

    def say(self, gen: int, text: str, answer_id: int | None = None) -> None:
        if gen == self.gen and text.strip():
            self._texts.put_nowait(Clip(gen, answer_id, text.strip()))

    def say_pcm(self, gen: int, pcm: np.ndarray, sr: int, text: str) -> bool:
        """Queue a pre-synthesised filler clip; False when `gen` is stale."""
        if gen != self.gen or pcm is None or not len(pcm):
            return False
        self._texts.put_nowait(Clip(gen, None, text, pcm=pcm, sr=sr, filler=True))
        return True

    @property
    def busy(self) -> bool:
        """Speaking now or about to (text waiting, audio queued)."""
        return self.playing or not self._texts.empty() or not self._audio.empty() or self._clock() < self.played_until

    def interrupt(self) -> bool:
        """Stop for everyone now and drop everything queued."""
        was = self.busy
        self.gen += 1
        if self.source is not None:
            try:
                self.source.clear_queue()
            except Exception:  # noqa: BLE001
                pass
        if self._synth_task is not None and not self._synth_task.done():
            self._synth_task.cancel()
        for q in (self._texts, self._audio):
            while not q.empty():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    break
        self.playing = False
        self.played_until = 0.0
        return was

    async def _synth_loop(self) -> None:
        while True:
            clip = await self._texts.get()
            if clip is None or clip.gen != self.gen:
                continue
            if clip.pcm is not None:
                await self._audio.put((clip, resample_int16(clip.pcm, clip.sr, self.sample_rate)))
                continue
            t0 = self._clock()
            self._synth_task = asyncio.create_task(self.synth(clip.text))
            try:
                pcm, sr = await self._synth_task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                continue  # interrupted
            except Exception as exc:  # noqa: BLE001
                log.warning("ASSISTANT tts failed (%d chars): %s", len(clip.text), exc)
                continue
            self.synth_ms.append(int((self._clock() - t0) * 1000))
            if clip.gen != self.gen:
                continue
            pcm = resample_int16(pcm, sr, self.sample_rate)
            await self._audio.put((clip, pcm))

    async def _play_loop(self) -> None:
        from livekit import rtc

        per = self.sample_rate * FRAME_MS // 1000
        while True:
            item = await self._audio.get()
            if item is None:
                continue
            clip, pcm = item
            if clip.gen != self.gen:
                continue
            self.playing = True
            first = True
            try:
                for i in range(0, len(pcm), per):
                    if clip.gen != self.gen:
                        break
                    chunk = pcm[i : i + per]
                    if len(chunk) < per:
                        chunk = np.pad(chunk, (0, per - len(chunk)))
                    frame = rtc.AudioFrame(chunk.tobytes(), self.sample_rate, 1, per)
                    await self.source.capture_frame(frame)
                    if first:
                        first = False
                        self.spoken.append((time.time(), clip.text))
                        del self.spoken[:-12]
                        if clip.filler:
                            continue
                        ms = int((self._clock() - clip.created) * 1000)
                        self.first_audio_ms.append(ms)
                        if self.on_first_audio is not None:
                            try:
                                self.on_first_audio(clip, self._clock())
                            except Exception:  # noqa: BLE001
                                log.exception("on_first_audio failed")
                if clip.gen == self.gen:
                    self.played_until = self._clock() + SOURCE_QUEUE_MS / 1000.0
            finally:
                if self._audio.empty():
                    self.playing = False

    async def wait_idle(self, timeout: float = 120.0) -> None:
        """Until everything queued for the current generation was played."""
        end = self._clock() + timeout
        while self.busy and self._clock() < end:
            await asyncio.sleep(0.05)

    def recent_texts(self, within_s: float = 20.0) -> list[str]:
        now = time.time()
        return [t for at, t in self.spoken if now - at <= within_s]
