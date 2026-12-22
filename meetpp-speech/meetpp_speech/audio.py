"""Audio decode/encode with soundfile (bundled libsndfile, incl. Ogg/Opus).

No ffmpeg anywhere in the service path: the Mac Studio has no ffmpeg, and
mlx_whisper's own file loader shells out to it, so the service always hands
mlx_whisper a 16 kHz mono float32 numpy array.
"""

from __future__ import annotations

import io

import numpy as np
import soundfile as sf
import soxr

TARGET_SR = 16000
OPUS_RATES = (8000, 12000, 16000, 24000, 48000)
MAX_CHANNELS = 2
MAX_RATE = 96000
#: The body must be Ogg/Opus: the only thing meetpp-agent sends (tier2.transcribe).
#: Anything else is refused before libsndfile parses it, so its WAV, FLAC, AIFF and
#: Vorbis readers never see what arrives from turn (One Voice Mail D-0743).
ACCEPTED = "Ogg/Opus"


class AudioDecodeError(ValueError):
    pass


class AudioTooLong(AudioDecodeError):
    pass


def resample(x: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    if sr_in == sr_out:
        return np.ascontiguousarray(x, dtype=np.float32)
    return np.ascontiguousarray(soxr.resample(x, sr_in, sr_out, quality="HQ"), dtype=np.float32)


def is_ogg_opus(data: bytes) -> bool:
    """An Ogg stream whose first packet is Opus's identification header (RFC 7845 §3).

    The first page holds only that packet: a 27-byte page header, its segment
    table and the 19-byte `OpusHead`, all well within the first 300 bytes.
    """
    return data[:4] == b"OggS" and b"OpusHead" in data[:300]


def decode_to_16k_mono(data: bytes, max_s: float | None = None) -> np.ndarray:
    """Decode Ogg/Opus bytes to 16 kHz mono float32; refuse every other format.

    With `max_s`, the length in the header is checked before anything is
    decoded (a small compressed body can hold hours of audio) and the read is
    capped, so a file whose header understates its length cannot get past it.
    """
    if not data:
        raise AudioDecodeError("empty body")
    if not is_ogg_opus(data):
        raise AudioDecodeError(f"only {ACCEPTED} audio is accepted")
    try:
        with sf.SoundFile(io.BytesIO(data)) as f:
            if (f.format, f.subtype) != ("OGG", "OPUS"):
                raise AudioDecodeError(f"only {ACCEPTED} audio is accepted, not {f.format}/{f.subtype}")
            sr, channels = f.samplerate, f.channels
            if channels > MAX_CHANNELS:
                raise AudioDecodeError(f"{channels} channels (at most {MAX_CHANNELS})")
            if not 0 < sr <= MAX_RATE:
                raise AudioDecodeError(f"unsupported sample rate {sr}")
            cap = -1
            if max_s is not None:
                cap = int(max_s * sr)
                if f.frames > cap:
                    raise AudioTooLong(f"audio longer than {max_s:.0f}s")
            x = f.read(frames=cap, dtype="float32", always_2d=True)
    except AudioDecodeError:
        raise
    except Exception as exc:  # soundfile raises LibsndfileError / RuntimeError / TypeError
        raise AudioDecodeError(f"cannot decode audio: {exc}") from None
    if x.size == 0:
        return np.zeros(0, dtype=np.float32)
    mono = x.mean(axis=1) if x.shape[1] > 1 else x[:, 0]
    if not np.isfinite(mono).all():
        raise AudioDecodeError("audio contains NaN/Inf samples")
    return resample(mono, int(sr), TARGET_SR)


def encode_ogg_opus(samples: np.ndarray, sr: int) -> bytes:
    if sr not in OPUS_RATES:
        samples, sr = resample(samples, sr, 48000), 48000
    buf = io.BytesIO()
    sf.write(buf, np.asarray(samples, dtype=np.float32), sr, format="OGG", subtype="OPUS")
    return buf.getvalue()


def encode_wav(samples: np.ndarray, sr: int) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, np.asarray(samples, dtype=np.float32), sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def encode(samples: np.ndarray, sr: int, fmt: str) -> tuple[bytes, str]:
    """Encode to the requested format; Ogg/Opus falls back to WAV if unavailable.

    Returns (bytes, content_type).
    """
    if fmt == "ogg":
        try:
            return encode_ogg_opus(samples, sr), "audio/ogg"
        except Exception:
            pass  # libsndfile without Opus: fall through to WAV
    return encode_wav(samples, sr), "audio/wav"
