"""Settings from the environment (contract section 8)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

#: meetpp-speech/ (the directory holding this package, run.sh, models/ ...)
ROOT = Path(__file__).resolve().parent.parent

DEFAULT_MODEL = "mlx-community/whisper-large-v3-turbo"

#: The Kokoro voices offered to One Voice's voice mode (its picker), as voiced offered them.
KOKORO_VOICE_IDS = ("af_heart", "af_bella", "af_sky", "af_nicole", "am_michael", "am_adam", "am_onyx",
                    "bf_emma", "bm_george", "bm_lewis")


class ConfigError(RuntimeError):
    pass


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


def _path(name: str, default: Path) -> Path:
    raw = os.environ.get(name, "").strip()
    return Path(raw).expanduser() if raw else default


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _list(name: str) -> tuple[str, ...]:
    return tuple(v.strip() for v in os.environ.get(name, "").split(",") if v.strip())


def _uids(name: str) -> tuple[int, ...]:
    try:
        return tuple(int(v) for v in _list(name))
    except ValueError as exc:
        raise ConfigError(f"{name} must be a comma-separated list of user ids") from exc


def _mode(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw, 8)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an octal mode such as 0660, got {raw!r}") from exc


def short_model_name(repo: str) -> str:
    """'mlx-community/whisper-large-v3-turbo' -> 'large-v3-turbo' (as in /health)."""
    name = repo.rstrip("/").rsplit("/", 1)[-1]
    return name[len("whisper-"):] if name.startswith("whisper-") else name


@dataclass(frozen=True)
class Settings:
    secret: bytes
    bind: str = "127.0.0.1"
    port: int = 9310
    # A second address on the same port, for callers on this Mac (the AI gateway). The WireGuard
    # address can't be reached from the Mac itself: macOS sends the connect into the tunnel.
    local_bind: str = ""
    model: str = DEFAULT_MODEL
    kokoro_model: Path = ROOT / "models" / "kokoro-v1.0.onnx"
    kokoro_voices: Path = ROOT / "models" / "voices-v1.0.bin"
    # --- tuning (optional env, sensible defaults) ---
    max_parallel: int = 2          # transcriptions running at once
    queue_max_s: float = 30.0      # seconds of audio allowed to wait for a slot
    max_audio_s: float = 300.0     # longest single request accepted
    max_body_bytes: int = 4 * 1024 * 1024  # 300 s of Opus at 24 kbit/s is ~0.9 MB
    decode_parallel: int = 2       # audio decodes running at once
    tts_parallel: int = 1
    tts_queue_max: int = 4         # TTS requests allowed to wait
    tts_max_chars: int = 400
    kokoro_threads: int = 4        # onnxruntime intra-op threads
    mlx_cache_mb: int = 512        # MLX buffer cache cap (keeps memory modest)
    clock_skew_s: int = 60
    prompt_max_chars: int = 600
    # --- priority=background (the AI gateway's batch work; Meet never sends it) ---
    background_reserve: int = 1    # slots a background request leaves free: it starts only while
                                   # fewer than max_parallel - reserve (at least 1) transcriptions run
    background_wait_s: float = 120.0   # longest a background request waits for that capacity
    background_queue_max: int = 8  # background requests allowed to wait
    # --- One Voice's voice mode, on a Unix socket (voice_socket.py); off while voice_socket is "" ---
    voice_socket: str = ""             # e.g. /opt/meetpp-speech/voice/voice.sock
    voice_socket_mode: int = 0o660     # the folder (install-daemon.sh) and the peer check do the rest
    voice_peer_uids: tuple[int, ...] = ()   # users that may connect; () = this service's own user only
    voice_max_concurrency: int = 8     # requests at once on the socket (as voiced)
    voice_language: str = ""           # "" = Whisper detects the language of each utterance
    voice_kokoro_voices: tuple[str, ...] = KOKORO_VOICE_IDS
    piper_python: Path = ROOT / "piper-venv" / "bin" / "python"
    piper_voices: Path = ROOT / "models" / "piper"
    piper_default_voice: str = "en_US-ljspeech-medium"
    piper_spare: bool = True           # keep one loaded piper process for the voice last used
    piper_idle_s: float = 900.0        # stop that spare after this long unused
    turn_model: Path = ROOT / "models" / "smart-turn-v3.onnx"
    turn_threads: int = 4

    @property
    def model_name(self) -> str:
        return short_model_name(self.model)

    @classmethod
    def from_env(cls) -> "Settings":
        secret = os.environ.get("MEETPP_SPEECH_SECRET", "")
        if not secret.strip():
            raise ConfigError(
                "MEETPP_SPEECH_SECRET is required (shared with meetpp-agent); "
                "set it in ~/.config/meetpp-speech/env"
            )
        return cls(
            secret=secret.strip().encode("utf-8"),
            bind=os.environ.get("MEETPP_SPEECH_BIND", "").strip() or "127.0.0.1",
            port=_int("MEETPP_SPEECH_PORT", 9310),
            local_bind=os.environ.get("MEETPP_SPEECH_LOCAL_BIND", "").strip(),
            model=os.environ.get("MEETPP_SPEECH_MODEL", "").strip() or DEFAULT_MODEL,
            kokoro_model=Path(
                os.environ.get("KOKORO_MODEL", "").strip()
                or ROOT / "models" / "kokoro-v1.0.onnx"
            ).expanduser(),
            kokoro_voices=Path(
                os.environ.get("KOKORO_VOICES", "").strip()
                or ROOT / "models" / "voices-v1.0.bin"
            ).expanduser(),
            max_parallel=max(1, _int("MEETPP_SPEECH_MAX_PARALLEL", 2)),
            queue_max_s=_float("MEETPP_SPEECH_QUEUE_S", 30.0),
            max_audio_s=_float("MEETPP_SPEECH_MAX_AUDIO_S", 300.0),
            kokoro_threads=max(1, _int("KOKORO_THREADS", 4)),
            mlx_cache_mb=max(0, _int("MEETPP_SPEECH_MLX_CACHE_MB", 512)),
            background_reserve=max(0, _int("MEETPP_SPEECH_BACKGROUND_RESERVE", 1)),
            background_wait_s=max(0.0, _float("MEETPP_SPEECH_BACKGROUND_WAIT_S", 120.0)),
            background_queue_max=max(0, _int("MEETPP_SPEECH_BACKGROUND_QUEUE", 8)),
            voice_socket=os.environ.get("MEETPP_SPEECH_VOICE_SOCKET", "").strip(),
            voice_socket_mode=_mode("MEETPP_SPEECH_VOICE_SOCKET_MODE", 0o660),
            voice_peer_uids=_uids("MEETPP_SPEECH_VOICE_PEER_UIDS"),
            voice_max_concurrency=max(1, _int("MEETPP_SPEECH_VOICE_MAX_CONCURRENCY", 8)),
            voice_language=os.environ.get("MEETPP_SPEECH_VOICE_LANGUAGE", "").strip().lower(),
            voice_kokoro_voices=_list("MEETPP_SPEECH_VOICE_KOKORO_VOICES") or KOKORO_VOICE_IDS,
            piper_python=_path("MEETPP_SPEECH_PIPER_PYTHON", ROOT / "piper-venv" / "bin" / "python"),
            piper_voices=_path("MEETPP_SPEECH_PIPER_DIR", ROOT / "models" / "piper"),
            piper_default_voice=os.environ.get("MEETPP_SPEECH_PIPER_VOICE", "").strip() or "en_US-ljspeech-medium",
            piper_spare=_flag("MEETPP_SPEECH_PIPER_SPARE", True),
            piper_idle_s=max(0.0, _float("MEETPP_SPEECH_PIPER_IDLE_S", 900.0)),
            turn_model=_path("MEETPP_SPEECH_TURN_MODEL", ROOT / "models" / "smart-turn-v3.onnx"),
            turn_threads=max(1, _int("MEETPP_SPEECH_TURN_THREADS", 4)),
        )
