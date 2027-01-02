"""End of turn for One Voice's voice mode: Smart Turn v3 (ONNX, BSD-2-Clause, ~8 MB) on the CPU.

Ported from One Voice's voiced/engines.py (SmartTurnV3EOT), which this replaces. The model
scores the last 8 s of an utterance: the probability that the speaker has finished. The
features are Whisper's log-mel spectrogram, computed here in numpy (within 2.4e-7 of
librosa/openai-whisper, measured when voiced was built).

Fails open: a missing model or a failed run answers 1.0 ("done"), so the caller's silence
timeout decides the turn and nobody is left waiting mid-sentence.
"""

from __future__ import annotations

import logging
import math
import time
from pathlib import Path

import numpy as np

log = logging.getLogger("meetpp_speech.turn")

SAMPLE_RATE = 16000
# Whisper feature-extractor constants. Do not change without re-exporting the model.
N_FFT = 400
HOP_LENGTH = 160
N_MELS = 80
N_FRAMES = 800  # 8 s * 16000 / 160


def _hz_to_mel(freq):
    """Slaney mel scale (librosa htk=False)."""
    freq = np.asarray(freq, dtype=np.float64)
    f_sp = 200.0 / 3.0
    min_log_hz = 1000.0
    min_log_mel = min_log_hz / f_sp
    logstep = math.log(6.4) / 27.0
    return np.where(freq >= min_log_hz,
                    min_log_mel + np.log(np.maximum(freq, 1e-12) / min_log_hz) / logstep,
                    freq / f_sp)


def _mel_to_hz(mels):
    mels = np.asarray(mels, dtype=np.float64)
    f_sp = 200.0 / 3.0
    min_log_hz = 1000.0
    min_log_mel = min_log_hz / f_sp
    logstep = math.log(6.4) / 27.0
    return np.where(mels >= min_log_mel, min_log_hz * np.exp(logstep * (mels - min_log_mel)), f_sp * mels)


def mel_filterbank(sample_rate: int = SAMPLE_RATE, n_fft: int = N_FFT, n_mels: int = N_MELS) -> np.ndarray:
    """Slaney-normalised triangular filters, as librosa.filters.mel(norm='slaney')."""
    fft_freqs = np.linspace(0.0, sample_rate / 2.0, 1 + n_fft // 2)
    mel_points = np.linspace(float(_hz_to_mel(0.0)), float(_hz_to_mel(sample_rate / 2.0)), n_mels + 2)
    mel_f = _mel_to_hz(mel_points)
    fdiff = np.diff(mel_f)
    ramps = mel_f[:, None] - fft_freqs[None, :]
    lower = -ramps[:-2] / fdiff[:-1, None]
    upper = ramps[2:] / fdiff[1:, None]
    weights = np.maximum(0.0, np.minimum(lower, upper))
    weights *= (2.0 / (mel_f[2:n_mels + 2] - mel_f[:n_mels]))[:, None]
    return weights.astype(np.float32)


def log_mel_spectrogram(audio: np.ndarray, filterbank: np.ndarray | None = None, n_fft: int = N_FFT,
                        hop_length: int = HOP_LENGTH) -> np.ndarray:
    """Whisper log-mel features, shape [n_mels, frames]: periodic Hann, reflect-padded centre,
    power spectrum, slaney mel filters, log10 floored at 1e-10, clamped at max-8, (x + 4) / 4."""
    if filterbank is None:
        filterbank = mel_filterbank()
    audio = np.asarray(audio, dtype=np.float32)
    pad = n_fft // 2
    if audio.size < pad + 1:  # reflect padding needs a few samples
        audio = np.pad(audio, (0, pad + 1 - audio.size))
    padded = np.pad(audio, (pad, pad), mode="reflect")
    window = np.hanning(n_fft + 1)[:-1].astype(np.float32)
    n_frames = 1 + (padded.size - n_fft) // hop_length
    idx = np.arange(n_fft)[None, :] + hop_length * np.arange(n_frames)[:, None]
    spectrum = np.fft.rfft(padded[idx] * window, n=n_fft, axis=-1)
    magnitudes = (np.abs(spectrum) ** 2).T.astype(np.float32)[:, :-1]  # whisper drops the last frame
    log_spec = np.log10(np.maximum(filterbank @ magnitudes, 1e-10))
    log_spec = np.maximum(log_spec, log_spec.max() - 8.0)
    return ((log_spec + 4.0) / 4.0).astype(np.float32)


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


class TurnDetector:
    """Smart Turn v3: input "input_features" float32 [batch, 80, 800], output [batch, 1].

    The graph ends in a Sigmoid, so the output already is a probability; a sigmoid is applied
    only when a value falls outside [0, 1] (an export without that node). Shapes are read from
    the loaded session."""

    def __init__(self, model_path: Path, threads: int = 4):
        self.model_path = Path(model_path)
        self.threads = max(1, int(threads))
        self._session = None
        self._input = "input_features"
        self._n_mels = N_MELS
        self._n_frames = N_FRAMES
        self._filterbank = mel_filterbank()
        self.name = "null (silence timeout only)"

    @property
    def loaded(self) -> bool:
        return self._session is not None

    def available(self) -> bool:
        return self.model_path.is_file()

    def load(self) -> float:
        t0 = time.perf_counter()
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = self.threads
        opts.inter_op_num_threads = 1
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        session = ort.InferenceSession(str(self.model_path), opts, providers=["CPUExecutionProvider"])
        model_input = session.get_inputs()[0]
        shape = list(model_input.shape or [])
        self._input = model_input.name
        if len(shape) == 3 and isinstance(shape[1], int):
            self._n_mels = shape[1]
        if len(shape) == 3 and isinstance(shape[2], int):
            self._n_frames = shape[2]
        self._filterbank = mel_filterbank(n_mels=self._n_mels)
        self._session = session
        self.name = f"smart-turn-v3 ({self.model_path.name})"
        return time.perf_counter() - t0

    def probability(self, audio: np.ndarray) -> float:
        """`audio`: 16 kHz mono float32. Blocking; run it in a worker thread."""
        session = self._session
        if session is None:
            return 1.0
        audio = np.asarray(audio, dtype=np.float32)
        if audio.size == 0:
            return 1.0
        if not np.all(np.isfinite(audio)):
            audio = np.nan_to_num(audio, nan=0.0, posinf=0.0, neginf=0.0)
        window = self._n_frames * HOP_LENGTH
        # The last 8 s, right-padded with silence to exactly 8 s (as pipecat's
        # WhisperFeatureExtractor(chunk_length=8, padding="max_length")).
        audio = audio[-window:] if audio.size > window else np.pad(audio, (0, window - audio.size))
        try:
            features = log_mel_spectrogram(audio, self._filterbank)
            if features.shape[1] > self._n_frames:
                features = features[:, :self._n_frames]
            elif features.shape[1] < self._n_frames:
                features = np.pad(features, ((0, 0), (0, self._n_frames - features.shape[1])))
            out = session.run(None, {self._input: features[None, :, :].astype(np.float32)})
            value = float(np.asarray(out[0]).ravel()[0])
        except Exception as exc:
            log.warning("turn model failed (%s); answering 1.0", exc.__class__.__name__)
            return 1.0
        if value < 0.0 or value > 1.0:
            value = _sigmoid(value)
        return min(1.0, max(0.0, value))
