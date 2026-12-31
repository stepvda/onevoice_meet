"""The two opt-in options the AI gateway uses (fake engines, no models):

* ``words=1``: word timings and segments; without it the request and response are Meet's own.
* ``priority=background``: waits for free capacity instead of taking the last slot, never jumps
  Meet's queue, and gives up with 503 after ``background_wait_s``.
"""

from __future__ import annotations

import sys
import threading
import time
import types

import anyio
import httpx
import numpy as np
import pytest

from conftest import FakeSynthesizer, FakeTranscriber, make_settings, tone
from meetpp_speech.app import create_app
from meetpp_speech.timings import timed_result
from test_api import client_for, signed_post


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _seg(start, end, text, words, **kw):
    return {"start": start, "end": end, "text": text, "avg_logprob": -0.21, "no_speech_prob": 0.01,
            "compression_ratio": 1.3, "temperature": 0.0, "tokens": [1, 2, 3],
            "words": [{"word": w, "start": s, "end": e, "probability": p} for w, s, e, p in words], **kw}


SEGMENTS = [
    _seg(0.0, 2.1, " Good evening everyone.", [(" Good", 0.0, 0.4, 0.98), (" evening", 0.4, 0.9, 0.97),
                                               (" everyone.", 0.9, 2.1, 0.95)]),
    _seg(2.5, 4.0, " The board met.", [(" The", 2.5, 2.7, 0.99), (" board", 2.7, 3.2, 0.96),
                                      (" met.", 3.2, 4.0, 0.91)]),
]


class WordsTranscriber(FakeTranscriber):
    """Like the real Transcriber: ``words`` only as a keyword, timed segments only when asked."""

    def __init__(self, segments=None, **kw):
        super().__init__(**kw)
        self.segments = SEGMENTS if segments is None else segments
        self.word_calls: list[bool] = []

    def transcribe(self, audio, language="en", prompt=None, words=False):
        self.word_calls.append(words)
        out = super().transcribe(audio, language, prompt)
        out["text"] = "".join(s["text"] for s in self.segments).strip()
        if words:
            out["timed_segments"] = self.segments
        return out


def _post(c, body: bytes, query: str = ""):
    return signed_post(c, f"/transcribe{query}", body)


# --------------------------------------------------------------------------- words=1
MEET_KEYS = ["text", "avg_logprob", "duration_s", "rtf", "model", "repetition", "no_speech_prob",
             "compression_ratio", "temperature", "wait_s"]


def test_without_the_options_the_response_is_meets():
    t = FakeTranscriber()            # no `words` parameter at all: it must never be passed one
    with client_for(t) as c:
        r = _post(c, tone(1.5), "?language=en")
    assert r.status_code == 200, r.text
    assert list(r.json()) == MEET_KEYS
    assert t.calls == [(1.5, "en", None)]


def test_words_returns_word_timings_and_segments():
    t = WordsTranscriber()
    with client_for(t) as c:
        r = _post(c, tone(4.5), "?language=en&words=1")
    assert r.status_code == 200, r.text
    j = r.json()
    assert t.word_calls == [True]
    assert list(j)[:len(MEET_KEYS)] == MEET_KEYS and list(j)[len(MEET_KEYS):] == ["language", "words", "segments"]
    assert j["text"] == "Good evening everyone. The board met." and j["language"] == "en"
    assert j["words"][0] == {"word": "Good", "start": 0.0, "end": 0.4, "probability": 0.98}
    assert [w["word"] for w in j["words"]] == ["Good", "evening", "everyone.", "The", "board", "met."]
    assert j["segments"][1] == {"id": 1, "start": 2.5, "end": 4.0, "text": "The board met.", "avg_logprob": -0.21,
                                "no_speech_prob": 0.01, "compression_ratio": 1.3, "temperature": 0.0}
    assert j["repetition"] is False and "text_raw" not in j


def test_words_without_speech_and_on_tiny_audio():
    with client_for(WordsTranscriber(segments=[])) as c:
        j = _post(c, tone(1.0), "?words=true").json()
        assert (j["text"], j["words"], j["segments"]) == ("", [], [])
        tiny = _post(c, tone(0.05), "?words=1").json()
    assert tiny["text"] == "" and tiny["words"] == [] and tiny["segments"] == [] and tiny["language"] == "en"


def test_words_cuts_a_loop_in_its_segment_and_keeps_the_rest():
    loop = " We move on. I'm going to say" + " I'm going to say" * 5
    toks = loop.split()
    seg1 = _seg(0.0, 30.0, loop, [(" " + w, i * 0.5, i * 0.5 + 0.4, 0.9) for i, w in enumerate(toks)])
    seg2 = _seg(30.0, 32.0, " Next item.", [(" Next", 30.0, 30.6, 0.9), (" item.", 30.6, 31.5, 0.9)])
    with client_for(WordsTranscriber(segments=[seg1, seg2])) as c:
        j = _post(c, tone(2.0), "?words=1").json()
    assert j["repetition"] is True and j["repetition_segments"] == 1
    assert j["text"] == "We move on. Next item."
    assert [w["word"] for w in j["words"]] == ["We", "move", "on.", "Next", "item."]
    assert j["segments"][0]["end"] == j["words"][2]["end"]          # the cut segment ends with its last word
    assert j["text_raw"].startswith("We move on. I'm going to say")


def test_timed_result_cleans_words():
    seg = _seg(1.0, None, "  Hi there", [(" Hi", 1.0, 1.2, 0.912345), ("  ", 1.2, 1.3, 0.5),
                                         (" there", 1.5, 1.4, float("nan"))])
    r = timed_result([seg, _seg(5, 6, "  ", [])])
    assert r["text"] == "Hi there" and len(r["segments"]) == 1
    assert r["words"] == [{"word": "Hi", "start": 1.0, "end": 1.2, "probability": 0.9123},
                          {"word": "there", "start": 1.5, "end": 1.5, "probability": 0.0}]
    assert r["segments"][0]["end"] == 1.5                         # no segment end: its last word's


def test_transcriber_asks_whisper_for_word_timestamps_only_with_words(monkeypatch):
    seen = []

    def fake_transcribe(audio, **kw):
        seen.append(kw["word_timestamps"])
        return {"text": " Hello.", "segments": [_seg(0.0, 1.0, " Hello.", [(" Hello.", 0.0, 0.8, 0.9)])]}

    monkeypatch.setitem(sys.modules, "mlx_whisper", types.SimpleNamespace(transcribe=fake_transcribe))
    from meetpp_speech.stt import Transcriber

    tr = Transcriber("repo")
    audio = np.zeros(16000, dtype=np.float32)
    plain = tr.transcribe(audio, "en", None)
    timed = tr.transcribe(audio, "en", None, words=True)
    assert seen == [False, True]
    assert "timed_segments" not in plain and list(plain) == ["text", "avg_logprob", "no_speech_prob",
                                                             "compression_ratio", "temperature", "segments"]
    assert timed["timed_segments"][0]["words"][0]["word"] == " Hello."


def test_unknown_priority_is_422():
    with client_for() as c:
        assert _post(c, tone(1.0), "?priority=urgent").status_code == 422


# --------------------------------------------------------------------------- priority=background
class Probe(WordsTranscriber):
    """Records when each request (named by its prompt) ran."""

    def __init__(self, delay: float):
        super().__init__(delay=delay)
        self.runs: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()

    def transcribe(self, audio, language="en", prompt=None, words=False):
        t0 = time.monotonic()
        out = super().transcribe(audio, language, prompt, words=words)
        with self.lock:
            self.runs[prompt] = (t0, time.monotonic())
        return out


async def _app(probe, **settings):
    return create_app(make_settings(**settings), probe, FakeSynthesizer())


@pytest.mark.anyio
async def test_background_waits_for_free_capacity_and_meet_goes_first():
    """2 slots, 1 kept for Meet: a background request starts only when nothing runs, and a Meet
    request that arrives while it waits (or while it runs) starts at once."""
    probe = Probe(delay=0.4)
    app = await _app(probe, max_parallel=2, queue_max_s=30.0)
    body = tone(1.0)
    codes: dict[str, int] = {}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            async def go(label, query, delay=0.0):
                await anyio.sleep(delay)
                r = await signed_post(c, f"/transcribe?prompt={label}{query}", body)
                codes[label] = r.status_code

            async def peek():
                await anyio.sleep(0.15)
                h = (await c.get("/health")).json()
                assert h["busy"] == 1 and h["background"] == 0 and h["background_queue"] == 1

            async with anyio.create_task_group() as tg:
                tg.start_soon(go, "meet1", "")
                tg.start_soon(go, "bg", "&priority=background&words=1", 0.05)
                tg.start_soon(go, "meet2", "", 0.25)         # arrives while bg waits: not held back
                tg.start_soon(go, "meet3", "", 0.95)         # arrives while bg runs: the free slot
                tg.start_soon(peek)
            h = (await c.get("/health")).json()
            assert h["background"] == 0 and h["background_queue"] == 0 and h["busy"] == 0
    assert codes == {"meet1": 200, "bg": 200, "meet2": 200, "meet3": 200}
    r = probe.runs
    assert r["meet2"][0] < r["meet1"][1]                     # meet2 used the second slot at once
    assert r["bg"][0] >= max(r["meet1"][1], r["meet2"][1])   # bg only once nothing ran
    assert r["meet3"][0] < r["bg"][1]                        # Meet runs next to a background request


@pytest.mark.anyio
async def test_background_never_jumps_meets_queue():
    probe = Probe(delay=0.3)
    app = await _app(probe, max_parallel=1, queue_max_s=30.0)
    body = tone(1.0)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            async def go(label, query, delay):
                await anyio.sleep(delay)
                assert (await signed_post(c, f"/transcribe?prompt={label}{query}", body)).status_code == 200

            async with anyio.create_task_group() as tg:
                tg.start_soon(go, "meet1", "", 0.0)
                tg.start_soon(go, "bg", "&priority=background", 0.05)    # waits first ...
                tg.start_soon(go, "meet2", "", 0.1)                        # ... but Meet goes before it
    r = probe.runs
    assert r["meet1"][1] <= r["meet2"][0] + 0.05 and r["meet2"][1] <= r["bg"][0] + 0.05


@pytest.mark.anyio
async def test_background_gives_up_after_its_wait():
    probe = Probe(delay=0.8)
    app = await _app(probe, max_parallel=2, background_wait_s=0.2)
    body = tone(1.0)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            out = {}

            async def go(label, query, delay):
                await anyio.sleep(delay)
                out[label] = await signed_post(c, f"/transcribe?prompt={label}{query}", body)

            async with anyio.create_task_group() as tg:
                tg.start_soon(go, "meet", "", 0.0)
                tg.start_soon(go, "bg", "&priority=background", 0.05)
    assert out["meet"].status_code == 200
    assert out["bg"].status_code == 503 and out["bg"].headers["retry-after"] == "5"
    assert "bg" not in probe.runs


@pytest.mark.anyio
async def test_background_queue_is_bounded_and_outside_meets_budget():
    """Background requests do not count against Meet's queue_max_s: with no audio allowed to wait,
    Meet still gets the free slot next to a waiting background request."""
    probe = Probe(delay=0.5)
    app = await _app(probe, max_parallel=2, queue_max_s=0.0, background_queue_max=1)
    body = tone(1.0)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            out = {}

            async def go(label, query, delay):
                await anyio.sleep(delay)
                out[label] = (await signed_post(c, f"/transcribe?prompt={label}{query}", body)).status_code

            async with anyio.create_task_group() as tg:
                tg.start_soon(go, "meet1", "", 0.0)
                tg.start_soon(go, "bg1", "&priority=background", 0.05)
                tg.start_soon(go, "bg2", "&priority=background", 0.1)     # one may wait: refused
                tg.start_soon(go, "meet2", "", 0.15)                       # the second slot, at once
    assert out == {"meet1": 200, "bg1": 200, "bg2": 503, "meet2": 200}
    assert probe.runs["meet2"][0] < probe.runs["meet1"][1]


def test_background_settings_from_env(monkeypatch):
    from meetpp_speech.config import Settings

    monkeypatch.setenv("MEETPP_SPEECH_SECRET", "x" * 32)
    s = Settings.from_env()
    assert (s.background_reserve, s.background_wait_s, s.background_queue_max) == (1, 120.0, 8)
    monkeypatch.setenv("MEETPP_SPEECH_BACKGROUND_RESERVE", "0")
    monkeypatch.setenv("MEETPP_SPEECH_BACKGROUND_WAIT_S", "30")
    monkeypatch.setenv("MEETPP_SPEECH_BACKGROUND_QUEUE", "2")
    s = Settings.from_env()
    assert (s.background_reserve, s.background_wait_s, s.background_queue_max) == (0, 30.0, 2)


# --------------------------------------------------------------------------- priority=interim
@pytest.mark.anyio
async def test_interim_runs_only_on_free_capacity_and_never_waits():
    """The assistant's live text: runs at once when nothing else runs, refused at once (503,
    Retry-After 1) while a request runs or waits, and never delays the request after it."""
    probe = Probe(delay=0.3)
    app = await _app(probe, max_parallel=2, queue_max_s=30.0)
    body = tone(1.0)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            alone = await signed_post(c, "/transcribe?prompt=alone&priority=interim", body)
            assert alone.status_code == 200 and alone.json()["text"]
            out = {}

            async def go(label, query, delay):
                await anyio.sleep(delay)
                t0 = time.monotonic()
                r = await signed_post(c, f"/transcribe?prompt={label}{query}", body)
                out[label] = (r.status_code, time.monotonic() - t0, r.headers.get("retry-after"))

            async with anyio.create_task_group() as tg:
                tg.start_soon(go, "meet", "", 0.0)
                tg.start_soon(go, "interim", "&priority=interim", 0.05)   # meet runs: refused at once
                tg.start_soon(go, "meet2", "", 0.1)                         # the second slot, at once
            h = (await c.get("/health")).json()
    assert out["interim"][0] == 503 and out["interim"][2] == "1" and out["interim"][1] < 0.2
    assert "interim" not in probe.runs
    assert out["meet"][0] == out["meet2"][0] == 200
    assert probe.runs["meet2"][0] < probe.runs["meet"][1]
    assert h["interim"] == 0 and h["interim_refused"] == 1


@pytest.mark.anyio
async def test_a_running_interim_leaves_meet_a_slot():
    probe = Probe(delay=0.4)
    app = await _app(probe, max_parallel=2, queue_max_s=30.0)
    body = tone(1.0)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            async def go(label, query, delay):
                await anyio.sleep(delay)
                assert (await signed_post(c, f"/transcribe?prompt={label}{query}", body)).status_code == 200

            async with anyio.create_task_group() as tg:
                tg.start_soon(go, "interim", "&priority=interim", 0.0)
                tg.start_soon(go, "meet", "", 0.1)
    assert probe.runs["meet"][0] < probe.runs["interim"][1]   # did not wait for the live guess
