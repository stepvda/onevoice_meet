#!/usr/bin/env python3
"""ANS-6: three sample answers per candidate voice, with the time to first
audio measured the way the assistant speaks (docs/AI_ASSISTANT.md).

Run ON the machine that runs meetpp-speech (the Mac Studio), so the service
secret never leaves it. Stdlib only (python3 >= 3.8):

    python3 ans6_voice_samples.py [--env ~/.config/meetpp-speech/env] [--out ~/meet-assistant-voices]

For every voice and answer: the answer is cut into the same sentence-sized
pieces the agent speaks (SentenceChunker in agent/assistant/speech.py:
first piece >= 12 chars, later ones 40..160), each piece is synthesised with
POST /tts (format wav, as the agent asks), and we record:

  first_audio_ms   request -> complete WAV of the FIRST piece (what the
                   listener waits for once the first sentence of the answer
                   is known; target ANS-3: <= 300 ms)
  piece_ms         the same for every piece (a later piece only stalls the
                   voice if it takes longer than the audio before it)
  audio_s, rtf     length of the answer's audio, synthesis time / audio time

The answer's audio is written as one WAV (and an AAC .m4a when afconvert
exists) per voice, for listening, plus results.json and results.md.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import json
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
import wave

VOICES = ["am_michael", "am_onyx", "am_adam", "bm_george", "bm_lewis"]

ANSWERS = [
    "Sure. The budget for the second quarter is forty-two thousand euros, which is about eight percent "
    "above the first quarter.",
    "Good question. According to last week's minutes, Anna agreed to send the revised draft by Friday, "
    "and the team will review it together on Monday morning.",
    "I found three documents in your library about this. The most relevant one is the 2024 field report, "
    "which describes the measurements in detail. I have put links to all three in the chat, so you can "
    "open them after the meeting.",
]

# A copy of agent/assistant/speech.py SentenceChunker (this script runs where
# the agent is not installed); tests/test_assistant.py keeps the two equal.
FIRST_MIN, MIN, SOFT_CLAUSE_MIN, MAX = 12, 40, 90, 160
_BOUNDARY = re.compile(r"[.!?\u2026]['\")\]]*(?:\s+|$)|\n\s*")
_CLAUSE = re.compile(r"[,;:\u2014\u2013]\s")


def chunks(text: str) -> list:
    buf, emitted, out = text, 0, []

    def take():
        nonlocal buf, emitted
        b = buf
        minimum = FIRST_MIN if emitted == 0 else MIN
        cut = sentence = None
        for mt in _BOUNDARY.finditer(b):
            if len(b[: mt.end()].strip()) >= minimum:
                sentence = mt.end()
                break
        if emitted == 0:
            for mt in _CLAUSE.finditer(b):
                end = mt.end()
                if (sentence is not None and end >= sentence) or end > MAX:
                    break
                if len(b[:end].strip()) >= FIRST_MIN:
                    cut = end
                    break
        if cut is None and sentence is not None and sentence <= MAX:
            cut = sentence
        if cut is None and len(b) >= SOFT_CLAUSE_MIN:
            cuts = [mt.end() for mt in _CLAUSE.finditer(b) if SOFT_CLAUSE_MIN // 2 <= mt.end() <= MAX]
            if cuts:
                cut = cuts[-1]
        if cut is None and len(b) >= MAX:
            sp = b.rfind(" ", 0, MAX)
            cut = sp if sp > MAX // 2 else MAX
        if cut is None:
            return None
        piece, buf = b[:cut].strip(), b[cut:]
        if piece:
            emitted += 1
        return piece

    while True:
        piece = take()
        if piece is None:
            break
        if piece:
            out.append(piece)
    if buf.strip():
        out.append(buf.strip())
    return out


def read_env(path: str) -> dict:
    env = {}
    with open(os.path.expanduser(path)) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip("'\"")
    return env


def sign(secret: str, ts: int, method: str, target: str, body: bytes) -> str:
    msg = f"v2\n{ts}\n{method}\n{target}\n".encode() + hashlib.sha256(body).hexdigest().encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def tts(base: str, secret: str, text: str, voice: str) -> tuple[float, bytes]:
    body = json.dumps({"text": text, "voice": voice, "format": "wav"}).encode()
    req = urllib.request.Request(f"{base}/tts", data=body, method="POST", headers={"Content-Type": "application/json"})
    ts = int(time.time())
    req.add_header("X-Meetpp-Timestamp", str(ts))
    req.add_header("X-Meetpp-Signature", sign(secret, ts, "POST", req.selector, body))
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"/tts {voice}: HTTP {exc.code} {exc.read()[:200]!r}")
    return (time.perf_counter() - t0) * 1000.0, data


def wav_frames(data: bytes) -> tuple[bytes, int, int, int]:
    with wave.open(io.BytesIO(data)) as w:
        return w.readframes(w.getnframes()), w.getframerate(), w.getnchannels(), w.getsampwidth()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default="~/.config/meetpp-speech/env")
    ap.add_argument("--out", default="~/meet-assistant-voices")
    ap.add_argument("--voices", default=",".join(VOICES))
    args = ap.parse_args()
    env = read_env(args.env)
    secret = env.get("MEETPP_SPEECH_SECRET") or ""
    if not secret:
        raise SystemExit("no MEETPP_SPEECH_SECRET in the env file")
    host = env.get("MEETPP_SPEECH_LOCAL_BIND") or env.get("MEETPP_SPEECH_BIND") or "127.0.0.1"
    base = f"http://{host}:{env.get('MEETPP_SPEECH_PORT', '9310')}"
    out_dir = os.path.expanduser(args.out)
    os.makedirs(out_dir, exist_ok=True)
    voices = [v for v in args.voices.split(",") if v]

    tts(base, secret, "Warming up.", voices[0])  # model load, not measured
    results = []
    for voice in voices:
        tts(base, secret, "Hello.", voice)  # first use of this voice's style vector
        for n, answer in enumerate(ANSWERS, 1):
            pieces = chunks(answer)
            times, pcm = [], b""
            rate = ch = width = 0
            for piece in pieces:
                ms, data = tts(base, secret, piece, voice)
                frames, rate, ch, width = wav_frames(data)
                times.append(round(ms, 1))
                pcm += frames
            audio_s = len(pcm) / float(rate * ch * width)
            path = os.path.join(out_dir, f"{voice}-answer{n}.wav")
            with wave.open(path, "wb") as w:
                w.setnchannels(ch)
                w.setsampwidth(width)
                w.setframerate(rate)
                w.writeframes(pcm)
            try:
                subprocess.run(["afconvert", "-f", "m4af", "-d", "aac", "-b", "64000", path, path[:-4] + ".m4a"],
                               check=True, capture_output=True)
            except (OSError, subprocess.CalledProcessError):
                pass
            results.append({
                "voice": voice, "answer": n, "pieces": len(pieces), "first_piece": pieces[0],
                "first_audio_ms": times[0], "piece_ms": times, "audio_s": round(audio_s, 2),
                "rtf": round(sum(times) / 1000.0 / audio_s, 3),
            })
            print(f"{voice:11s} answer {n}: first audio {times[0]:6.1f} ms  pieces {times}  audio {audio_s:.1f}s")

    with open(os.path.join(out_dir, "results.json"), "w") as fh:
        json.dump({"base": base, "measured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "results": results}, fh, indent=2)
    lines = ["| Voice | First audio, median (ms) | First audio, max (ms) | Real-time factor | Samples |",
             "|---|---:|---:|---:|---|"]
    for voice in voices:
        rs = [r for r in results if r["voice"] == voice]
        fa = [r["first_audio_ms"] for r in rs]
        lines.append(
            f"| {voice} | {statistics.median(fa):.0f} | {max(fa):.0f} | "
            f"{statistics.mean(r['rtf'] for r in rs):.3f} | "
            + ", ".join(f"{voice}-answer{r['answer']}.m4a" for r in rs) + " |"
        )
    with open(os.path.join(out_dir, "results.md"), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
