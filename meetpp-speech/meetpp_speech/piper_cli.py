"""piper voices for One Voice's voice mode, through the piper CLI in its own venv.

piper (piper-tts, OHF-Voice/piper1-gpl) is GPL-3.0-or-later. This repository is MIT, so piper
is never imported here: it runs as a separate program (``<piper-venv>/bin/python -m piper``),
installed by ``install.sh --voice`` into ``piper-venv/``. The clause goes in on stdin and raw
Int16-LE PCM comes back on stdout; nothing touches the disk.

A cold ``piper -m voice.onnx`` spends most of its ~1 s to first audio loading the voice, so
one spare process is kept for the voice last used: it loads its voice and then blocks on its
stdin. A clause takes the spare, writes the text, closes stdin (the end of the audio is a
clean EOF) and streams stdout; the next spare is started once the first audio is out, so it
loads while the current clause plays. An unused spare is stopped after ``idle_s``.

The child gets a minimal environment: never the service's own (its secret)."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Iterator

log = logging.getLogger("meetpp_speech.piper")

#: A voice id is a bare model stem: it can neither leave the voices folder nor name another file.
VOICE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
CHUNK_MS = 100        # largest chunk handed on; smaller ones reach the speaker sooner
MIN_CHUNK_MS = 20     # no chunk shorter than this while the clause is still coming


class _Chunker:
    """Whole Int16 samples in chunks of at most CHUNK_MS; an odd byte waits for its pair."""

    def __init__(self, sample_rate: int, chunk_ms: int = CHUNK_MS):
        self._buf = bytearray()
        self._max = max(1, int(sample_rate * chunk_ms / 1000)) * 2
        self._min = max(2, int(sample_rate * MIN_CHUNK_MS / 1000) * 2)

    def push(self, data: bytes) -> list[bytes]:
        self._buf += data
        return self._take(final=False)

    def finish(self) -> list[bytes]:
        out = self._take(final=True)
        self._buf.clear()  # a lone trailing byte is not a sample
        return out

    def _take(self, final: bool) -> list[bytes]:
        out: list[bytes] = []
        while True:
            avail = (len(self._buf) // 2) * 2
            if avail == 0 or (not final and avail < self._min):
                return out
            n = min(avail, self._max)
            out.append(bytes(self._buf[:n]))
            del self._buf[:n]


class _StderrTail:
    """Drain a child's stderr on a thread, keeping the last bytes: a child that fills its stderr
    pipe would otherwise block with its stdout half written."""

    def __init__(self, proc: subprocess.Popen, limit: int = 4096):
        self._buf = bytearray()
        self._limit = limit
        self._lock = threading.Lock()
        threading.Thread(target=self._drain, args=(proc.stderr,), name="piper-stderr", daemon=True).start()

    def _drain(self, pipe) -> None:
        try:
            while True:
                data = pipe.read(4096)
                if not data:
                    return
                with self._lock:
                    self._buf += data
                    del self._buf[:-self._limit]
        except Exception:
            return  # the pipe was closed by _kill

    def text(self) -> str:
        with self._lock:
            return bytes(self._buf).decode("utf-8", "replace")


def _kill(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if pipe is not None:
                pipe.close()
        except Exception:
            pass
    if proc.poll() is None:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass


def _sample_rate(cfg: Path, default: int = 22050) -> int:
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
        rate = int((data.get("audio") or {}).get("sample_rate") or data.get("sample_rate") or 0)
        return rate if rate > 0 else default
    except Exception:
        return default


class PiperVoices:
    def __init__(self, python: Path, voices_dir: Path, default_voice: str, *, spare: bool = True,
                 idle_s: float = 900.0, chunk_ms: int = CHUNK_MS):
        self.python = Path(python)
        self.voices_dir = Path(voices_dir)
        self.default_voice = default_voice
        self.spare_enabled = spare
        self.idle_s = idle_s
        self.chunk_ms = chunk_ms
        self._gate = threading.Semaphore(1)  # one clause at a time (a Semaphore: released from any thread)
        self._lock = threading.Lock()
        self._spare: tuple[str, subprocess.Popen] | None = None
        self._last_use = time.monotonic()
        self.cold_starts = 0
        self.spare_hits = 0

    # ---------------------------------------------------------------- voices
    def available(self) -> bool:
        return self.python.is_file() and bool(self.voices())

    def voices(self) -> list[dict]:
        """Every installed voice (.onnx with its .onnx.json); reads the folder only."""
        if not self.voices_dir.is_dir():
            return []
        out = []
        for model in sorted(self.voices_dir.glob("*.onnx")):
            cfg = Path(str(model) + ".json")
            if cfg.is_file() and VOICE_ID.fullmatch(model.stem):
                out.append({"id": model.stem, "sr": _sample_rate(cfg)})
        return out

    def resolve(self, voice: str | None) -> str | None:
        """The voice to use: the one asked for if installed, else the default, else the first."""
        installed = [v["id"] for v in self.voices()]
        if voice and voice in installed:
            return voice
        if voice:
            log.warning("piper voice %r is not installed; using %s", voice[:64], self.default_voice)
        if self.default_voice in installed:
            return self.default_voice
        return installed[0] if installed else None

    def sample_rate(self, voice: str) -> int:
        return _sample_rate(self.voices_dir / f"{voice}.onnx.json")

    # ---------------------------------------------------------------- processes
    def _command(self, voice: str) -> list[str]:
        model = self.voices_dir / f"{voice}.onnx"
        return [str(self.python), "-m", "piper", "-m", str(model), "-c", str(model) + ".json", "--output-raw"]

    def _spawn(self, voice: str) -> subprocess.Popen | None:
        env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp"),
               "TMPDIR": os.environ.get("TMPDIR", "/tmp"), "PYTHONDONTWRITEBYTECODE": "1",
               "LANG": "en_US.UTF-8"}
        try:
            proc = subprocess.Popen(self._command(voice), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, cwd=str(self.voices_dir), env=env)
        except Exception as exc:
            log.error("piper did not start (%s)", exc.__class__.__name__)
            return None
        proc.stderr_tail = _StderrTail(proc)  # type: ignore[attr-defined]
        return proc

    def _take(self, voice: str) -> subprocess.Popen | None:
        with self._lock:
            spare, self._spare = self._spare, None
        if spare is not None:
            spare_voice, proc = spare
            if spare_voice == voice and proc.poll() is None:
                self.spare_hits += 1
                return proc
            _kill(proc)
        self.cold_starts += 1
        return self._spawn(voice)

    def _ensure_spare(self, voice: str) -> None:
        if not self.spare_enabled:
            return
        with self._lock:
            if self._spare is not None and self._spare[0] == voice and self._spare[1].poll() is None:
                return
            old, self._spare = self._spare, None
        _kill(old[1] if old else None)
        proc = self._spawn(voice)
        if proc is None:
            return
        with self._lock:
            if self._spare is None:
                self._spare = (voice, proc)
                return
        _kill(proc)  # another thread was faster

    def warm(self, voice: str | None = None) -> bool:
        """Start a spare for `voice` (default voice): the first clause then skips the load."""
        self._last_use = time.monotonic()
        chosen = self.resolve(voice)
        if chosen is None or not self.python.is_file():
            return False
        self._ensure_spare(chosen)
        return True

    def reap_idle(self) -> None:
        if time.monotonic() - self._last_use < self.idle_s:
            return
        with self._lock:
            spare, self._spare = self._spare, None
        if spare is not None:
            _kill(spare[1])
            log.info("piper spare stopped after %.0f s unused", self.idle_s)

    def close(self) -> None:
        with self._lock:
            spare, self._spare = self._spare, None
        _kill(spare[1] if spare else None)

    # ---------------------------------------------------------------- synthesis
    def stream(self, text: str, voice: str, cancel: threading.Event | None = None) -> Iterator[bytes]:
        """Int16-LE mono chunks at sample_rate(voice). Closing the generator (barge-in) or
        setting `cancel` kills the child."""
        clause = (text or "").strip()
        if not clause:
            return
        self._gate.acquire()
        self._last_use = time.monotonic()
        proc = None
        chunker = _Chunker(self.sample_rate(voice), self.chunk_ms)
        first = True
        try:
            proc = self._take(voice)
            if proc is None:
                return
            try:
                proc.stdin.write(clause.encode("utf-8") + b"\n")
                proc.stdin.flush()
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            while True:
                if cancel is not None and cancel.is_set():
                    return
                # read1: whatever piper has written so far, not a full 4 KiB block.
                data = proc.stdout.read1(4096)
                if not data:
                    break
                for chunk in chunker.push(data):
                    yield chunk
                    if first:
                        first = False
                        # The next clause's process loads while this one plays.
                        self._ensure_spare(voice)
            for chunk in chunker.finish():
                yield chunk
            rc = proc.wait(timeout=15)
            if rc != 0:
                # stderr may quote the clause: log its length only, never its text.
                tail = proc.stderr_tail.text() if hasattr(proc, "stderr_tail") else ""  # type: ignore[attr-defined]
                log.warning("piper exited %s (%d chars of stderr)", rc, len(tail))
        finally:
            _kill(proc)
            self._last_use = time.monotonic()
            self._gate.release()
            self._ensure_spare(voice)  # no-op when the spare is already there
