"""The AI assistant in the agent: being addressed, own voice, speech
chunking, barge-in, follow-ups and cross-talk, the correction check."""
from __future__ import annotations

import asyncio
import io
import time
import wave

import numpy as np
import pytest

from agent.assistant import wake
from agent.assistant.session import AssistantServices, AssistantSession, Question, supports
from agent.assistant.speech import SentenceChunker, Speaker, resample_int16, wav_to_pcm

# ─── wake name (port of One Voice's nameMatcher) ──────────────────────────


@pytest.mark.parametrize(
    "said, rest",
    [
        ("Chatbot, what is on the agenda?", "what is on the agenda?"),
        ("Hey chatbot what time is it", "what time is it"),
        ("OK Chat bot, summarise the last point.", "summarise the last point."),
        ("chat-bot can you check the budget", "can you check the budget"),
        ("Chatbott, what's the weather in Ghent?", "what's the weather in Ghent?"),
        ("What do you think, Chatbot?", "What do you think?"),
    ],
)
def test_wake_name_matches_and_strips(said, rest):
    m = wake.match_wake_name(said, "Chatbot")
    assert m.matched, said
    assert wake.strip_wake_name(said, m) == rest


@pytest.mark.parametrize(
    "said",
    [
        "I asked the chatbot yesterday about it",
        "we should look at the budget",
        "I asked Chatbot",
        "the bot said something about chat",
        "chat later",
    ],
)
def test_wake_name_stays_silent_when_only_mentioned(said):
    assert not wake.match_wake_name(said, "Chatbot").matched, said


def test_phonetic_key_matches_one_voice():
    # Same values as nameMatcher.test.js.
    assert wake.phonetic_key("bobby") == "b"
    assert wake.phonetic_key("robert") == "rbrt"
    assert wake.similarity("bobi", "bobby") == pytest.approx(0.6)


# ─── own voice (LIS-8) ────────────────────────────────────────────────────


def test_echo_of_its_own_answer_is_recognised():
    said = ["The budget for next year was approved at the last board meeting.", "Maria sends the minutes on Friday."]
    assert wake.is_echo("the budget for next year was approved at the last board meeting", said)
    assert wake.is_echo("Maria sends the minutes", said)
    assert not wake.is_echo("I disagree with the budget", said)
    assert not wake.is_echo("Chatbot, who sends the minutes?", said)


# ─── speech chunking (ANS-3) ──────────────────────────────────────────────


def test_chunker_starts_early_then_whole_sentences():
    c = SentenceChunker()
    out = []
    for piece in ["The budget ", "is approved.", " Maria will send ", "the minutes on Friday, ", "after the review. ", "Anything else?"]:
        out += c.push(piece)
    rest = c.flush()
    assert out[0] == "The budget is approved."
    assert "Maria will send the minutes on Friday, after the review." in out
    assert rest == "Anything else?"


def test_chunker_speaks_the_first_sentence_first_when_several_arrive_at_once():
    c = SentenceChunker()
    text = (
        "I found three documents in your library about this. The most relevant one is the 2024 field "
        "report, which describes the measurements in detail. I have put links to all three in the chat."
    )
    out = c.push(text)
    rest = c.flush()
    pieces = out + ([rest] if rest else [])
    assert pieces[0] == "I found three documents in your library about this."
    assert all(len(p) <= 160 for p in pieces)
    assert " ".join(pieces) == text
    # a short opener waits for the next sentence (FIRST_MIN)
    c = SentenceChunker()
    assert c.push("Sure. The budget is forty-two thousand euros.") == ["Sure. The budget is forty-two thousand euros."]


def test_ans6_script_cuts_exactly_like_the_agent():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "ans6_voice_samples.py"
    spec = importlib.util.spec_from_file_location("ans6", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    long = "We looked at " + ", ".join(f"option number {i} in detail" for i in range(8)) + "."
    for text in [*mod.ANSWERS, long, "Yes.", "Sure. Item three: the budget, which is approved. Next."]:
        c = SentenceChunker()
        agent = c.push(text)
        rest = c.flush()
        assert mod.chunks(text) == agent + ([rest] if rest else []), text


def test_chunker_cuts_a_very_long_sentence_at_a_clause():
    c = SentenceChunker()
    c.emitted = 1
    long = "We looked at " + ", ".join(f"option number {i} in detail" for i in range(8)) + " and"
    out = c.push(long)
    assert out and all(len(p) <= 160 for p in out)


def test_wav_round_trip_and_resample():
    pcm = (np.sin(np.linspace(0, 100, 24000)) * 10000).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(pcm.tobytes())
    out, sr = wav_to_pcm(buf.getvalue())
    assert sr == 24000 and len(out) == 24000
    assert len(resample_int16(out, 24000, 48000)) == 48000


# ─── speaker: barge-in drops everything at once (LIS-5) ───────────────────


class FakeSource:
    def __init__(self) -> None:
        self.frames = 0
        self.cleared = 0

    async def capture_frame(self, frame) -> None:
        self.frames += 1
        await asyncio.sleep(0.02)  # real time, like the SDK's queue

    def clear_queue(self) -> None:
        self.cleared += 1


async def _synth(text: str):
    await asyncio.sleep(0.01)
    return np.zeros(24000 // 2, dtype=np.int16), 24000  # 0.5 s per clip


async def test_speaker_plays_in_order_and_interrupt_stops_and_forgets():
    src = FakeSource()
    firsts = []
    sp = Speaker(synth=_synth, source=src, on_first_audio=lambda clip, now: firsts.append(clip.text))
    sp.start()
    gen = sp.new_generation()
    for t in ["One.", "Two.", "Three.", "Four."]:
        sp.say(gen, t)
    await asyncio.sleep(0.15)
    assert sp.busy and firsts == ["One."]
    t0 = time.monotonic()
    assert sp.interrupt() is True
    frames_at_interrupt = src.frames
    await asyncio.sleep(0.3)
    # Stopped at once: at most the frame in flight, then nothing queued plays.
    assert src.cleared == 1 and src.frames <= frames_at_interrupt + 1
    assert not sp.busy and firsts == ["One."]
    assert time.monotonic() - t0 < 1.0
    # A stale generation says nothing.
    sp.say(gen, "Five.")
    await asyncio.sleep(0.1)
    assert firsts == ["One."]
    await sp.close()


# ─── session: addressing, follow-ups, cross-talk (LIS-2..7) ───────────────


class FakeApi:
    def __init__(self, answer: list[str] | None = None) -> None:
        self.calls: list[tuple[str, str, object]] = []
        self.answer = answer or ["The budget is approved. ", "Maria sends the minutes."]
        self.next_id = 100

    async def call(self, method, path, body=None, timeout=10.0):
        self.calls.append((method, path, body))
        if path == "/lines":
            self.next_id += 1
            return {"id": self.next_id}
        return {}

    async def ask(self, body):
        self.calls.append(("ASK", "/ask", body))
        yield {"type": "start", "message_id": 555}
        for t in self.answer:
            await asyncio.sleep(0)
            yield {"type": "text", "text": t}
        yield {"type": "done", "message_id": 555, "status": "done"}


class FakeSpeaker:
    def __init__(self) -> None:
        self.gen = 0
        self.said: list[tuple[int, str]] = []
        self.interrupted = 0
        self._busy = False
        self.first_audio_ms: list[int] = []
        self.synth_ms: list[int] = []
        self.spoken: list = []

    def new_generation(self):
        self.gen += 1
        return self.gen

    def say(self, gen, text, answer_id=None):
        if gen == self.gen:
            self.said.append((gen, text))

    @property
    def busy(self):
        return self._busy

    def interrupt(self):
        was = self._busy
        self._busy = False
        self.gen += 1
        self.interrupted += 1
        return was

    async def wait_idle(self, timeout=0):
        return None

    def recent_texts(self, within_s=20.0):
        return [t for _g, t in self.said]

    async def close(self):
        return None


def _session(api=None, speaker=None) -> AssistantSession:
    services = AssistantServices(http=None, worker=None, vad=None, tier2=None)
    return AssistantSession(
        "01JZZZZZZZZZZZZZZZZZZZZZZZ", room="r", ws_url="ws://x", token="t", identity="ai-assistant-x",
        display_name="Chatbot (AI assistant)", wake_name="Chatbot", inviter_identity="user-42",
        services=services, api=api or FakeApi(), speaker=speaker or FakeSpeaker(),
    )


def test_name_makes_a_question_mention_does_not():
    s = _session()
    s._consider("user-1", "Ann", "Chatbot, what is the budget?", 1, 0.0)
    s._consider("user-2", "Bob", "I asked chatbot yesterday", 2, 0.0)
    q = s._questions.get_nowait()
    assert q.text == "what is the budget?" and q.identity == "user-1" and q.source == "voice"
    assert s._questions.empty()


def test_follow_up_without_name_only_for_the_same_person_without_cross_talk():
    s = _session()
    s._follow = {"identity": "user-1", "until": s._clock() + 10}
    s._consider("user-1", "Ann", "and what about next year?", 3, 0.0)
    assert s._questions.get_nowait().text == "and what about next year?"
    # Cross-talk: somebody else talks in the window → silent, window closed.
    s._follow = {"identity": "user-1", "until": s._clock() + 10}
    s._consider("user-2", "Bob", "I think we should move on", 4, 0.0)
    s._consider("user-1", "Ann", "yes let's move on", 5, 0.0)
    assert s._questions.empty() and s._follow is None
    # "Thanks" is not a question.
    s._follow = {"identity": "user-1", "until": s._clock() + 10}
    s._consider("user-1", "Ann", "Thank you.", 6, 0.0)
    assert s._questions.empty()


def test_just_the_name_gets_a_short_reply_and_opens_the_window():
    sp = FakeSpeaker()
    s = _session(speaker=sp)

    async def run():
        s._consider("user-1", "Ann", "Chatbot?", 1, 0.0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(run())
    assert sp.said[-1][1] == "Yes?" and s._follow["identity"] == "user-1"


async def test_answer_is_spoken_and_reported():
    api, sp = FakeApi(), FakeSpeaker()
    s = _session(api, sp)
    await s._answer(Question("user-1", "Ann", "what is the budget?", "voice", line_id=7))
    ask = [c for c in api.calls if c[0] == "ASK"][0][2]
    assert ask == {"identity": "user-1", "name": "Ann", "text": "what is the budget?", "source": "voice", "message_id": None, "line_id": 7}
    spoken = " ".join(t for _g, t in sp.said)
    assert spoken == "The budget is approved. Maria sends the minutes."
    # No audio from the fake speaker: reported as "unavailable", not silently.
    assert ("POST", "/answers/555/speech", {"state": "unavailable"}) in api.calls
    # The asker may follow up without the name.
    assert s._follow["identity"] == "user-1"


async def test_barge_in_interrupts_for_everyone_and_reports_it():
    api, sp = FakeApi(), FakeSpeaker()
    s = _session(api, sp)
    sp._busy = True
    s._current = {"message_id": 555, "question": None, "first_audio": 1.0, "interrupted": False, "gen": sp.gen}
    s.interrupt("user-2")
    await asyncio.sleep(0)
    assert sp.interrupted == 1 and s._current["interrupted"] is True
    assert ("POST", "/answers/555/speech", {"state": "interrupted"}) in api.calls
    assert s._follow["identity"] == "user-2" and s.interruptions == 1


class Seg:
    def __init__(self, in_speech):
        self.in_speech = in_speech


class Cons:
    def __init__(self, identity, in_speech):
        self.identity = identity
        self.segmenter = Seg(in_speech)


def test_short_noise_does_not_count_as_talking():
    s = _session()
    # speech run building (a cough) is not an opened utterance
    s.consumers = {"a": Cons("user-1", False)}
    assert s._talking_now() is None
    s.consumers["b"] = Cons("user-2", True)
    assert s._talking_now() == "user-2"


# ─── correction check against the audio (TRA-8) ───────────────────────────


def test_correction_needs_the_audio_to_agree():
    ch = [{"from": "Steven", "to": "Stephane"}]
    assert supports(wake.normalize("we sent it to Stephane yesterday"), ch)
    assert not supports(wake.normalize("we sent it to Steven yesterday"), ch)
    assert not supports(wake.normalize("we sent it to Stephane Steven yesterday"), ch)
    assert not supports("anything", [])
