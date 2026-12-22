"""Word timings for ``POST /transcribe?words=1`` (opt-in; Meet never asks for them).

Whisper is run with ``word_timestamps=True`` and its segments are turned into

    words    = [{"word", "start", "end", "probability"}]          (seconds, from the start of the audio)
    segments = [{"id", "start", "end", "text", "avg_logprob", "no_speech_prob",
                 "compression_ratio", "temperature"}]

A request with words can be minutes long (the AI gateway sends recordings in parts of up to two
minutes), so the repetition guard runs per segment: a loop cuts that segment's text and its words,
and the segments after it are kept. Without words the guard keeps its Meet behaviour (one short
utterance: the whole text is cut before the loop; see app.py).
"""

from __future__ import annotations

import re
from typing import Any

from .repetition import detect_repetition

_TOKEN = re.compile(r"\S+")


def _num(value: Any, digits: int) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return round(f, digits)


def _word(w: dict) -> dict | None:
    text = str(w.get("word") or "").strip()
    start, end = _num(w.get("start"), 3), _num(w.get("end"), 3)
    if not text or start is None or end is None:
        return None
    prob = _num(w.get("probability"), 4)
    return {"word": text, "start": start, "end": max(start, end), "probability": 0.0 if prob is None else prob}


def timed_result(segments: list[dict]) -> dict[str, Any]:
    """Whisper segments (with their ``words``) -> text, words and segments, with loops cut per segment.

    Returns {"text", "words", "segments", "repetition", "repetition_count", "repetition_ngram"}:
    ``repetition_count`` is the number of segments that held a loop, ``repetition_ngram`` the first
    loop's n-gram (None without a loop)."""
    pieces: list[str] = []
    words: list[dict] = []
    out_segments: list[dict] = []
    loops = 0
    first_ngram: str | None = None
    for seg in segments or []:
        raw = str(seg.get("text") or "")
        text = raw.strip()
        seg_words = [w for w in (_word(x) for x in (seg.get("words") or []) if isinstance(x, dict)) if w]
        cut = False
        if text:
            rep = detect_repetition(text)
            if rep.found:
                loops += 1
                first_ngram = first_ngram or rep.ngram
                # Whisper's words follow the text's whitespace-separated tokens (punctuation stays on
                # its word), so the words before the loop are as many as the tokens before it.
                keep = len(_TOKEN.findall(text[: rep.start_char or 0]))
                seg_words = seg_words[:keep]
                text = rep.text
                cut = True
        if not text and not seg_words:
            continue
        start = _num(seg.get("start"), 3)
        end = _num(seg.get("end"), 3)
        if start is None:
            start = seg_words[0]["start"] if seg_words else 0.0
        if end is None or (cut and seg_words):
            end = seg_words[-1]["end"] if seg_words else start
        if cut and not seg_words:
            end = start
        out_segments.append({
            "id": len(out_segments),
            "start": start,
            "end": max(start, end),
            "text": text,
            "avg_logprob": _num(seg.get("avg_logprob"), 4),
            "no_speech_prob": _num(seg.get("no_speech_prob"), 4),
            "compression_ratio": _num(seg.get("compression_ratio"), 3),
            "temperature": _num(seg.get("temperature"), 2),
        })
        words.extend(seg_words)
        # Whisper's own spacing: a segment's text starts with its separator (" " in English).
        lead = raw[: len(raw) - len(raw.lstrip())] if raw.strip() else ""
        pieces.append((lead or " ") + text)
    return {
        "text": "".join(pieces).strip(),
        "words": words,
        "segments": out_segments,
        "repetition": loops > 0,
        "repetition_count": loops,
        "repetition_ngram": first_ngram,
    }
