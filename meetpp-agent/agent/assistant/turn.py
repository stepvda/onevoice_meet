"""Semantic end of turn: has the speaker finished? (docs/AI_ASSISTANT_LATENCY.md, phase 2)

Smart Turn v3 (pipecat-ai/smart-turn-v3, ``smart-turn-v3.2-cpu.onnx``,
BSD-2-Clause, 8.7 MB), vendored at ``meetpp-agent/models/smart-turn-v3.onnx``
and checked against ``SMART_TURN_SHA256``. It reads the last 8 s of an
utterance as Whisper log-mel features and returns the probability that the
turn is complete. Ported from TI One Voice's voice sidecar
(react/backend/voiced/engines.py, SmartTurnV3EOT), whose thresholds the
assistant uses: commit at p >= 0.72, wait for more below 0.35.

Runs on turn's CPU (one ONNX session, one intra-op thread: 2 vCPUs are shared
with Silero and tier 1). Fails open: no model, or an error, gives None, and
the 800 ms silence alone decides, as before.
"""
from __future__ import annotations

import hashlib
import logging
import math
import os
import time
from pathlib import Path

import numpy as np

log = logging.getLogger("meetpp.assistant")

SAMPLE_RATE = 16000
SMART_TURN_SHA256 = "2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f"
DEFAULT_PATH = Path(__file__).resolve().parents[2] / "models" / "smart-turn-v3.onnx"

# Whisper feature-extractor constants (the model was exported with them).
N_FFT = 400
HOP_LENGTH = 160
N_MELS = 80
N_FRAMES = 800  # 8 s * 16000 / 160

COMPLETE = 0.72  # One Voice voice V2: the turn is over
INCOMPLETE = 0.35  # below this: the sentence is not finished, wait for the rest


def _hz_to_mel(freq):
    freq = np.asarray(freq, dtype=np.float64)
    f_sp, min_log_hz = 200.0 / 3.0, 1000.0
    min_log_mel, logstep = min_log_hz / f_sp, math.log(6.4) / 27.0
    return np.where(freq >= min_log_hz, min_log_mel + np.log(np.maximum(freq, 1e-12) / min_log_hz) / logstep, freq / f_sp)


def _mel_to_hz(mels):
    mels = np.asarray(mels, dtype=np.float64)
    f_sp, min_log_hz = 200.0 / 3.0, 1000.0
    min_log_mel, logstep = min_log_hz / f_sp, math.log(6.4) / 27.0
    return np.where(mels >= min_log_mel, min_log_hz * np.exp(logstep * (mels - min_log_mel)), f_sp * mels)


def mel_filterbank(sample_rate: int = SAMPLE_RATE, n_fft: int = N_FFT, n_mels: int = N_MELS) -> np.ndarray:
    """Slaney-normalised triangular filters (librosa.filters.mel(norm='slaney'))."""
    fft_freqs = np.linspace(0.0, sample_rate / 2.0, 1 + n_fft // 2)
    mel_f = _mel_to_hz(np.linspace(float(_hz_to_mel(0.0)), float(_hz_to_mel(sample_rate / 2.0)), n_mels + 2))
    fdiff = np.diff(mel_f)
    ramps = mel_f[:, None] - fft_freqs[None, :]
    weights = np.maximum(0.0, np.minimum(-ramps[:-2] / fdiff[:-1, None], ramps[2:] / fdiff[1:, None]))
    weights *= (2.0 / (mel_f[2 : n_mels + 2] - mel_f[:n_mels]))[:, None]
    return weights.astype(np.float32)


def log_mel(audio: np.ndarray, filterbank: np.ndarray) -> np.ndarray:
    """Whisper log-mel features [n_mels, frames]: n_fft 400, hop 160, periodic
    Hann, reflect padding, power spectrum, log10 floored at 1e-10, clamped to
    max-8, then (x + 4) / 4 (within 2.4e-7 of openai-whisper, per One Voice)."""
    audio = np.asarray(audio, dtype=np.float32)
    pad = N_FFT // 2
    if audio.size < pad + 1:
        audio = np.pad(audio, (0, pad + 1 - audio.size))
    padded = np.pad(audio, (pad, pad), mode="reflect")
    window = np.hanning(N_FFT + 1)[:-1].astype(np.float32)
    n_frames = 1 + (padded.size - N_FFT) // HOP_LENGTH
    idx = np.arange(N_FFT)[None, :] + HOP_LENGTH * np.arange(n_frames)[:, None]
    spectrum = np.fft.rfft(padded[idx] * window, n=N_FFT, axis=-1)
    magnitudes = (np.abs(spectrum) ** 2).T.astype(np.float32)[:, :-1]
    spec = np.log10(np.maximum(filterbank @ magnitudes, 1e-10))
    spec = np.maximum(spec, spec.max() - 8.0)
    return ((spec + 4.0) / 4.0).astype(np.float32)


class SmartTurn:
    """``probability(audio)`` → 0..1, or None when it cannot tell."""

    def __init__(self, path: str | Path = DEFAULT_PATH, *, session=None, threads: int = 1) -> None:
        self.ms: list[int] = []
        if session is not None:
            self._session = session
        else:
            p = Path(path)
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            if digest != SMART_TURN_SHA256:
                raise ValueError(f"smart-turn checksum mismatch for {p}: {digest}")
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = max(1, int(threads))
            opts.inter_op_num_threads = 1
            opts.log_severity_level = 3
            self._session = ort.InferenceSession(str(p), sess_options=opts, providers=["CPUExecutionProvider"])
        inp = self._session.get_inputs()[0]
        shape = list(getattr(inp, "shape", None) or [])
        self._input = inp.name
        self._n_mels = shape[1] if len(shape) == 3 and isinstance(shape[1], int) else N_MELS
        self._n_frames = shape[2] if len(shape) == 3 and isinstance(shape[2], int) else N_FRAMES
        self._window = self._n_frames * HOP_LENGTH
        self._fb = mel_filterbank(SAMPLE_RATE, N_FFT, self._n_mels)

    def probability(self, audio: np.ndarray) -> float | None:
        a = np.asarray(audio, dtype=np.float32).reshape(-1)
        if a.size == 0:
            return None
        if not np.all(np.isfinite(a)):
            a = np.nan_to_num(a, nan=0.0, posinf=0.0, neginf=0.0)
        # The last 8 s, right-padded with silence (pipecat: padding="max_length").
        a = a[-self._window :] if a.size > self._window else np.pad(a, (0, self._window - a.size))
        t0 = time.perf_counter()
        try:
            feats = log_mel(a, self._fb)
            if feats.shape[1] != self._n_frames:
                feats = (feats[:, : self._n_frames] if feats.shape[1] > self._n_frames
                         else np.pad(feats, ((0, 0), (0, self._n_frames - feats.shape[1]))))
            out = self._session.run(None, {self._input: feats[None].astype(np.float32)})
            value = float(np.asarray(out[0]).ravel()[0])
        except Exception as exc:  # noqa: BLE001 — fail open
            log.warning("ASSISTANT smart-turn failed: %s", type(exc).__name__)
            return None
        self.ms.append(int((time.perf_counter() - t0) * 1000))
        del self.ms[:-200]
        if value < 0.0 or value > 1.0:  # an export without the final Sigmoid
            value = 1.0 / (1.0 + math.exp(-value))
        return min(1.0, max(0.0, value))


def load(path: str | Path | None = None) -> SmartTurn | None:
    """The detector, or None (logged) when the model or onnxruntime is missing."""
    if os.environ.get("ASSISTANT_SMART_TURN", "1").strip().lower() in ("0", "off", "false", "no"):
        log.info("ASSISTANT smart-turn off (ASSISTANT_SMART_TURN)")
        return None
    p = Path(path or os.environ.get("ASSISTANT_SMART_TURN_MODEL") or DEFAULT_PATH)
    try:
        st = SmartTurn(p, threads=int(os.environ.get("ASSISTANT_SMART_TURN_THREADS", "1")))
        st.probability(np.zeros(SAMPLE_RATE, dtype=np.float32))  # warm up
        log.info("ASSISTANT smart-turn loaded (%s, %d ms warm-up)", p.name, st.ms[-1] if st.ms else -1)
        return st
    except Exception as exc:  # noqa: BLE001
        log.warning("ASSISTANT smart-turn unavailable (%s): the 800 ms silence decides", exc)
        return None
