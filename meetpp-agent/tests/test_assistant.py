"""The AI assistant in the agent: being addressed, own voice, speech
chunking, barge-in, follow-ups and cross-talk, the correction check."""
from __future__ import annotations

import asyncio
import io
import json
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


def test_chunker_starts_at_the_first_clause_when_it_comes_first():
    c = SentenceChunker()
    out = []
    for piece in ["Well, the budget ", "for 2027, which the board ", "approved in March, is forty-two thousand euros. ", "Next."]:
        out += c.push(piece)
    assert out[0] == "Well, the budget for 2027,"
    # a sentence that ends first still wins
    assert SentenceChunker().push("The budget is approved. Then, later on, more.")[0] == "The budget is approved."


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
    # It asked nothing: what the asker says next needs the name (2026-12-31).
    assert s._follow is None
    s._consider("user-1", "Ann", "They're useful.", 8, 0.0)
    assert s._questions.empty()


async def test_barge_in_interrupts_for_everyone_and_reports_it():
    api, sp = FakeApi(), FakeSpeaker()
    s = _session(api, sp)
    sp._busy = True
    s._current = {"message_id": 555, "question": None, "first_audio": 1.0, "interrupted": False, "gen": sp.gen}
    s.interrupt("user-2")
    await asyncio.sleep(0)
    assert sp.interrupted == 1 and s._current["interrupted"] is True
    assert ("POST", "/answers/555/speech", {"state": "interrupted"}) in api.calls
    # Talking over it is not talking to it: no window without the name.
    assert s._follow is None and s.interruptions == 1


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


# ─── response time (docs/AI_ASSISTANT_LATENCY.md) ─────────────────────────

from agent.assistant import session as sessmod  # noqa: E402
from agent.assistant.session import ends_open, points_back  # noqa: E402
from agent.vad import Pause  # noqa: E402


def test_half_sentences_and_pointers_back_are_recognised():
    assert ends_open("go and find the flaws in the") and ends_open("what about the budget and…")
    assert not ends_open("what is the budget?") and not ends_open("can you look into that")
    assert points_back("there was a question for you") and points_back("Can you answer that?")
    assert points_back("did you hear my question")
    assert not points_back("what is the question of the day about the budget for next year")
    assert not points_back("what is the budget?")


async def test_a_half_sentence_waits_for_the_rest(monkeypatch):
    s = _session()
    s._consider("user-1", "Ann", "Chatbot, go and find the flaws in the", 1, 0.0)
    assert s._questions.empty() and s._pending is not None
    s._consider("user-1", "Ann", "report from March.", 2, 0.0)
    q = s._questions.get_nowait()
    assert q.text == "go and find the flaws in the report from March." and q.line_id == 2
    # nobody goes on: asked as it is after MERGE_WAIT_S
    monkeypatch.setattr(sessmod, "MERGE_WAIT_S", 0.01)
    s._consider("user-1", "Ann", "Chatbot, tell me about the", 3, 0.0)
    await asyncio.sleep(0.05)
    assert s._questions.get_nowait().text == "tell me about the"


def test_pointer_back_and_bare_name_take_the_earlier_question():
    s = _session()
    now = s._clock()
    s._lines.append({"id": 10, "identity": "user-1", "text": "What did the board decide about the budget?", "at": now - 20, "audio": None})
    s._lines.append({"id": 11, "identity": "user-2", "text": "I don't know.", "at": now - 10, "audio": None})
    s._lines.append({"id": 12, "identity": "user-1", "text": "Chatbot, there was a question for you.", "at": now, "audio": None})
    s._consider("user-1", "Ann", "Chatbot, there was a question for you.", 12, 0.0)
    assert s._questions.get_nowait().text == "What did the board decide about the budget?"


async def test_bare_name_after_a_question_answers_it():
    s = _session()
    now = s._clock()
    s._lines.append({"id": 20, "identity": "user-1", "text": "Who sends the minutes?", "at": now - 5, "audio": None})
    s._lines.append({"id": 21, "identity": "user-1", "text": "Chatbot?", "at": now, "audio": None})
    s._consider("user-1", "Ann", "Chatbot?", 21, 0.0)
    assert s._questions.get_nowait().text == "Who sends the minutes?"


class SpecApi(FakeApi):
    """/ask with speculative=True answers with a spec id; confirm and cancel are recorded."""

    def __init__(self, confirm_ok=True):
        super().__init__(["Yes, ", "the budget is approved."])
        self.confirm_ok = confirm_ok

    async def call(self, method, path, body=None, timeout=10.0):
        self.calls.append((method, path, body))
        if path.endswith("/confirm"):
            return {"message_id": 777, "status": "done"} if self.confirm_ok else None
        return {}

    async def ask(self, body):
        self.calls.append(("ASK", "/ask", body))
        spec = body.get("speculative")
        yield {"type": "start", "message_id": None if spec else 555, "spec_id": "s1" if spec else None}
        for t in self.answer:
            await asyncio.sleep(0)
            yield {"type": "text", "text": t}
        yield {"type": "done", "message_id": None if spec else 555, "status": "done"}


class PauseCons:
    def __init__(self, identity="user-1", sid="TR1"):
        self.identity, self.name, self.track_sid = identity, "Ann", sid
        self.segmenter = PauseSeg()


class PauseSeg:
    def __init__(self):
        self.pause_start = 4800
        self.ends: list = []

    def set_end_silence(self, ms, silence_start):
        self.ends.append((ms, silence_start))


def _pause(silence=4800):
    return Pause(audio=np.zeros(8000, np.float32), start_sample=0, silence_start=silence, speech_ms=300)


async def test_speculative_answer_is_confirmed_and_spoken_without_a_second_ask():
    api, sp = SpecApi(), FakeSpeaker()
    s = _session(api, sp)
    c = PauseCons()
    s._maybe_speculate(c, _pause(), "Chatbot, is the budget approved?")
    assert s._spec is not None
    for _ in range(10):
        await asyncio.sleep(0)
    s._consider("user-1", "Ann", "Chatbot, is the budget approved?", 31, 0.0)
    q = s._questions.get_nowait()
    assert q.spec is not None and s._spec is None
    await s._answer(q)
    asks = [c for c in api.calls if c[0] == "ASK"]
    assert len(asks) == 1 and asks[0][2]["speculative"] is True
    assert ("POST", "/answers/spec/s1/confirm", {"identity": "user-1", "name": "Ann", "text": "is the budget approved?", "line_id": 31}) in api.calls
    assert " ".join(" ".join(t for _g, t in sp.said).split()) == "Yes, the budget is approved."
    assert s.speculative_used == 1
    assert ("POST", "/answers/777/speech", {"state": "unavailable"}) in api.calls


async def test_speculative_answer_for_other_words_is_cancelled_and_asked_again():
    api, sp = SpecApi(), FakeSpeaker()
    s = _session(api, sp)
    s._maybe_speculate(PauseCons(), _pause(), "Chatbot, go and find the flaws")
    for _ in range(10):
        await asyncio.sleep(0)
    s._consider("user-1", "Ann", "Chatbot, go and find the flaws in that report.", 32, 0.0)
    for _ in range(5):
        await asyncio.sleep(0)
    assert ("POST", "/answers/spec/s1/cancel", {}) in api.calls
    q = s._questions.get_nowait()
    assert q.spec is None and q.text == "go and find the flaws in that report."
    # a refused confirm (expired) falls back to a normal ask too
    api2 = SpecApi(confirm_ok=False)
    s2 = _session(api2, FakeSpeaker())
    s2._maybe_speculate(PauseCons(), _pause(), "Chatbot, is the budget approved?")
    for _ in range(10):
        await asyncio.sleep(0)
    s2._consider("user-1", "Ann", "Chatbot, is the budget approved?", 33, 0.0)
    await s2._answer(s2._questions.get_nowait())
    assert [c[2].get("speculative") for c in api2.calls if c[0] == "ASK"] == [True, None]


def test_no_speculation_for_talk_not_meant_for_it():
    s = _session(SpecApi())
    s._maybe_speculate(PauseCons(), _pause(), "we should look at the budget")
    assert s._spec is None


class FakeTurn:
    def __init__(self, p):
        self.p, self.ms = p, []

    def probability(self, audio):
        return self.p


async def test_smart_turn_shortens_or_lengthens_the_end_silence():
    for p, expect in ((0.9, sessmod.SHORT_END_MS), (0.1, sessmod.LONG_END_MS)):
        s = _session()
        s.services.turn = FakeTurn(p)
        c = PauseCons()
        await s._pause_turn(c, _pause())
        assert c.segmenter.ends == [(expect, 4800)]
    # unsure: the default stays
    s = _session()
    s.services.turn = FakeTurn(0.5)
    c = PauseCons()
    await s._pause_turn(c, _pause())
    assert c.segmenter.ends == []
    # speech resumed before the model answered: nothing is changed
    s = _session()
    s.services.turn = FakeTurn(0.9)
    c = PauseCons()
    c.segmenter.pause_start = None
    await s._pause_turn(c, _pause())
    assert c.segmenter.ends == []


class SlowApi(FakeApi):
    def __init__(self, events):
        super().__init__()
        self.events = events

    async def ask(self, body):
        self.calls.append(("ASK", "/ask", body))
        yield {"type": "start", "message_id": 555}
        for delay, ev in self.events:
            await asyncio.sleep(delay)
            yield ev
        yield {"type": "done", "message_id": 555, "status": "done"}


class PcmSpeaker(FakeSpeaker):
    def say_pcm(self, gen, pcm, sr, text):
        if gen != self.gen:
            return False
        self.said.append((gen, text))
        return True


async def test_fillers_play_once_and_only_before_the_answer(monkeypatch):
    monkeypatch.setattr(sessmod, "ACK_AFTER_S", 0.01)
    api = SlowApi([(0.05, {"type": "progress", "label": "Searching the Knowledge Base…"}),
                   (0.0, {"type": "progress", "label": "Searching the web…"}),
                   (0.0, {"type": "text", "text": "The budget is approved."}),
                   (0.0, {"type": "progress", "label": "Reading…"})])
    sp = PcmSpeaker()
    s = _session(api, sp)
    s._fillers = {"ack": [(np.zeros(10, np.int16), 24000, "One moment."), (np.zeros(10, np.int16), 24000, "Let me see.")],
                  "tool": [(np.zeros(10, np.int16), 24000, "Let me look that up.")]}
    await s._answer(Question("user-1", "Ann", "what is the budget?", "voice", at=s._clock()))
    assert [t for _g, t in sp.said] == ["One moment.", "Let me look that up.", "The budget is approved."]
    # the next answer takes the next phrase
    sp.said.clear()
    api.events = [(0.05, {"type": "text", "text": "Yes."})]
    await s._answer(Question("user-1", "Ann", "and next year?", "voice", at=s._clock()))
    assert [t for _g, t in sp.said] == ["Let me see.", "Yes."]
    # a typed question gets no spoken filler
    sp2 = PcmSpeaker()
    s2 = _session(SlowApi([(0.05, {"type": "text", "text": "Done."})]), sp2)
    s2._fillers = dict(s._fillers)
    await s2._answer(Question("user-1", "Ann", "what is the budget?", "chat", at=s2._clock()))
    assert [t for _g, t in sp2.said] == ["Done."]


def test_corrections_give_way_to_questions_and_wait_30_s():
    s = _session()
    t = [1000.0]
    s._clock = lambda: t[0]
    assert s._may_correct()
    t[0] += 10
    assert not s._may_correct()  # at most every 30 s
    t[0] += 30
    s._current = {"question": None}
    assert not s._may_correct()  # an answer is running
    s._current = None
    s._questions.put_nowait(Question("user-1", "Ann", "x", "voice"))
    assert not s._may_correct()  # a question waits
    s._questions.get_nowait()
    assert s._may_correct()


# ─── addressing: only a reply to its own question goes without the name ──


@pytest.mark.parametrize("answer, asks", [
    ("Your newest article is on games. Would you like me to open it for you?", True),
    ("Which report do you mean, the 2025 one or the 2026 one?", True),
    ("Go ahead and tell me about your beautiful day.", False),
    ("What topic would you like to talk about next?", False),
    ("Want to keep going, or shall we talk about something else?", False),
    ("Is there something else you'd like me to help with?", False),
    ("Anything else?", False),
    ("Do you have any other questions?", False),
    ("", False),
])
def test_asks_back_tells_a_question_from_a_closing_offer(answer, asks):
    assert sessmod.asks_back(answer) is asks


async def test_a_reply_to_its_own_question_needs_no_name_for_a_short_while():
    api, sp = FakeApi(), FakeSpeaker()
    api.answer = ["Your newest article is on games.", " Would you like me to open it for you?"]
    s = _session(api, sp)
    await s._answer(Question("user-1", "Ann", "show me the last article", "voice", line_id=7))
    assert s._follow["identity"] == "user-1" and s._follow["replies"] is True
    s._consider("user-1", "Ann", "Yes.", 8, 0.0)  # "yes" is an answer here
    assert s._questions.get_nowait().text == "Yes."
    # once: the window closed with that reply
    s._consider("user-1", "Ann", "And the one before?", 9, 0.0)
    assert s._questions.empty()


async def test_the_reply_window_is_short_and_for_the_person_asked():
    now = [100.0]
    api = FakeApi()
    api.answer = ["Would you like me to open it?"]
    s = _session(api)
    s._clock = lambda: now[0]
    await s._answer(Question("user-1", "Ann", "show me the last article", "voice"))
    now[0] += sessmod.REPLY_WINDOW_S + 0.5
    s._consider("user-1", "Ann", "Yes please.", 8, 0.0)
    assert s._questions.empty()
    # somebody else in the window: not a reply, and the window closes
    await s._answer(Question("user-1", "Ann", "show me the last article", "voice"))
    s._consider("user-2", "Bob", "Yes, open it.", 9, 0.0)
    s._consider("user-1", "Ann", "Yes.", 10, 0.0)
    assert s._questions.empty() and s._follow is None


async def test_name_with_yes_answers_its_question_but_not_out_of_the_blue():
    api = FakeApi()
    api.answer = ["Would you like me to open it for you?"]
    s = _session(api)
    s._consider("user-1", "Ann", "Chatbot, yes.", 1, 0.0)
    assert s._questions.empty()  # it asked nothing: "yes" is not a question
    await s._answer(Question("user-1", "Ann", "show me the last article", "voice"))
    s._follow = None  # the window passed; the name still answers its question
    s._consider("user-1", "Ann", "Chatbot, yes.", 2, 0.0)
    assert s._questions.get_nowait().text == "yes."
    s._consider("user-2", "Bob", "Chatbot, yes.", 3, 0.0)  # it asked Ann, not Bob
    assert s._questions.empty()


async def test_the_first_meeting_of_2026_12_31_gets_one_answer_per_name():
    """The transcript that showed the 30 s window: only the named questions are answered."""
    api = FakeApi()
    s = _session(api)
    said = [
        ("Hey Chatbot, can you give me the last knowledge?", True),
        ("They're useful.", False),
        ("Can you just transcribe what I'm saying here right now? I would like to talk about a beautiful day.", False),
        ("A day where the sun keeps shining and the trees are green.", False),
        ("What is the weather forecast for Brussels?", False),
        ("Hey Chatbot, can you tell me at which frequencies Wi-Fi 7 operates?", True),
        ("If I just sing a song, can you sing along? Hello, hello, hello, hello.", False),
        ("You're funny.", False),
    ]
    answered = []
    for i, (text, named) in enumerate(said):
        s._consider("user-1", "Stephane", text, 100 + i, 0.0)
        while not s._questions.empty():
            q = s._questions.get_nowait()
            answered.append(q.text)
            await s._answer(q)
    assert len(answered) == 2 and all("Chatbot" not in a for a in answered)
    assert answered[1].startswith("can you tell me at which frequencies")


# ─── live text and the orb's state (data channel) ────────────────────────


class FakeLocal:
    def __init__(self):
        self.sent: list[tuple[dict, list, str]] = []

    async def publish_data(self, payload, *, reliable=True, destination_identities=(), topic=""):
        self.sent.append((json.loads(payload), list(destination_identities), topic))


class FakeRoom:
    def __init__(self):
        self.local_participant = FakeLocal()


class FakeTier2:
    up = True

    def __init__(self, texts):
        self.texts = list(texts)
        self.calls: list[str | None] = []

    async def transcribe(self, data, prompt, *, timeout, language="en", priority=None, **kw):
        self.calls.append(priority)
        await asyncio.sleep(0)
        return {"text": self.texts.pop(0) if self.texts else "", "repetition": False}


class LiveCons:
    def __init__(self, identity="user-1", sid="TR1"):
        self.identity, self.name, self.track_sid = identity, "Ann", sid
        self.segmenter = None


def _live_session(tier2, api=None):
    s = _session(api or FakeApi())
    s.services.tier2 = tier2
    s._room, s.connected = FakeRoom(), True
    s.participants = {"user-1": "Ann", "user-2": "Bob"}
    return s


async def _drain(s, n=20):
    for _ in range(n):
        await asyncio.sleep(0)
    while not s._outbox.empty():
        payload = s._outbox.get_nowait()
        await s._room.local_participant.publish_data(payload, topic=sessmod.LIVE_TOPIC,
                                                     destination_identities=sorted(s.participants))


async def test_live_text_while_speaking_then_the_final_line_replaces_it(monkeypatch):
    from agent.vad import Progress, Utterance

    monkeypatch.setattr(sessmod, "encode_opus", lambda a: b"ogg")
    tier2 = FakeTier2(["Chatbot what is", "Chatbot what is the budget"])
    api = FakeApi()
    s = _live_session(tier2, api)
    c = LiveCons()
    s._on_progress(c, Progress(audio=np.zeros(16000, np.float32), start_sample=4800, speech_ms=700))
    s._on_progress(c, Progress(audio=np.zeros(24000, np.float32), start_sample=4800, speech_ms=1400))  # waits
    await _drain(s)
    sent = s._room.local_participant.sent
    partials = [m for m, _d, _t in sent if m["type"] == "partial"]
    assert [p["text"] for p in partials] == ["Chatbot what is", "Chatbot what is the budget"]
    assert all(p["identity"] == "user-1" and p["name"] == "Ann" and p["v"] == 1 for p in partials)
    assert {p["uid"] for p in partials} == {partials[0]["uid"]} and [p["seq"] for p in partials] == [1, 2]
    assert tier2.calls == ["interim", "interim"]
    # only the meeting's people, on the live topic
    assert all(d == ["user-1", "user-2"] and t == sessmod.LIVE_TOPIC for _m, d, t in sent)
    # the utterance closes: its line is posted under the same id, and the live text gives way to it
    tier2.texts = ["Chatbot, what is the budget?"]
    utt = Utterance(audio=np.zeros(32000, np.float32), start_sample=4800, end_sample=36800, speech_ms=1800)
    s._on_utterance(c, utt, 0.0, 2.0)
    await _drain(s, 40)
    line = [b for m, p, b in api.calls if p == "/lines"][0]
    assert line["utt_id"] == partials[0]["uid"]
    finals = [m for m, _d, _t in sent if m["type"] == "final"]
    assert finals == [{"v": 1, "type": "final", "uid": partials[0]["uid"], "line_id": 101}]


async def test_live_words_stay_when_the_final_recognition_finds_nothing(monkeypatch):
    from agent.vad import Progress, Utterance

    monkeypatch.setattr(sessmod, "encode_opus", lambda a: b"ogg")
    api = FakeApi()
    s = _live_session(FakeTier2(["Good morning everyone"]), api)
    c = LiveCons()
    s._on_progress(c, Progress(audio=np.zeros(16000, np.float32), start_sample=0, speech_ms=700))
    await _drain(s)
    uid = s._room.local_participant.sent[-1][0]["uid"]
    s.services.tier2.texts = [""]  # the final recognition hears nothing
    s._on_utterance(c, Utterance(audio=np.zeros(16000, np.float32), start_sample=0, end_sample=16000, speech_ms=700),
                    0.0, 1.0)
    await _drain(s, 40)
    lines = [b for _m, p, b in api.calls if p == "/lines"]
    assert [(b["text"], b["stt"], b["utt_id"]) for b in lines] == [("Good morning everyone", "live", uid)]
    final = s._room.local_participant.sent[-1][0]
    assert final["type"] == "final" and final["uid"] == uid and isinstance(final["line_id"], int)
    assert s.live_kept == 1 and s.health()["live_kept"] == 1


async def test_live_words_win_over_a_known_hallucination(monkeypatch):
    from agent.vad import Progress, Utterance

    monkeypatch.setattr(sessmod, "encode_opus", lambda a: b"ogg")
    api = FakeApi()
    s = _live_session(FakeTier2(["Thank you so much Bob"]), api)
    c = LiveCons()
    s._on_progress(c, Progress(audio=np.zeros(16000, np.float32), start_sample=0, speech_ms=700))
    await _drain(s)
    s.services.tier2.texts = ["Thank you."]  # on the blocklist (Whisper says it on silence)
    s._on_utterance(c, Utterance(audio=np.zeros(16000, np.float32), start_sample=0, end_sample=16000, speech_ms=700),
                    0.0, 1.0)
    await _drain(s, 40)
    assert [b["text"] for _m, p, b in api.calls if p == "/lines"] == ["Thank you so much Bob"]


async def test_nothing_shown_and_nothing_heard_keeps_nothing_and_tier_1_shows_no_live_text(monkeypatch):
    from agent.vad import Progress, Utterance

    monkeypatch.setattr(sessmod, "encode_opus", lambda a: b"ogg")
    api = FakeApi()
    s = _live_session(FakeTier2([""]), api)
    s._on_utterance(LiveCons(), Utterance(audio=np.zeros(16000, np.float32), start_sample=0, end_sample=16000,
                                          speech_ms=700), 0.0, 1.0)
    await _drain(s, 40)
    assert [p for _m, p, _b in api.calls if p == "/lines"] == []
    assert s._room.local_participant.sent == []
    # tier 2 down: no live text at all (tier 1 is too slow on turn)
    s2 = _live_session(FakeTier2(["hello there"]))
    s2.services.tier2.up = False
    s2._on_progress(LiveCons(), Progress(audio=np.zeros(16000, np.float32), start_sample=0, speech_ms=700))
    await _drain(s2)
    assert s2._room.local_participant.sent == []


async def test_live_words_of_its_own_voice_go(monkeypatch):
    """Heard back through someone's speakers, the assistant's own answer is
    no person's line: the live text (if any slipped through) goes."""
    from agent.vad import Progress, Utterance

    monkeypatch.setattr(sessmod, "encode_opus", lambda a: b"ogg")
    api = FakeApi()
    sp = FakeSpeaker()
    s = _live_session(FakeTier2(["The budget"]), api)
    s.speaker = sp
    c = LiveCons()
    s._on_progress(c, Progress(audio=np.zeros(16000, np.float32), start_sample=0, speech_ms=700))
    await _drain(s)
    uid = s._room.local_participant.sent[-1][0]["uid"]
    sp.said.append((1, "The budget is approved and Maria sends the minutes."))
    s.services.tier2.texts = ["The budget is approved and Maria sends the minutes."]
    s._on_utterance(c, Utterance(audio=np.zeros(16000, np.float32), start_sample=0, end_sample=16000, speech_ms=700),
                    0.0, 1.0)
    await _drain(s, 40)
    assert [p for _m, p, _b in api.calls if p == "/lines"] == []
    assert s._room.local_participant.sent[-1][0] == {"v": 1, "type": "final", "uid": uid, "line_id": None}


async def test_live_text_skips_its_own_voice(monkeypatch):
    from agent.vad import Progress

    monkeypatch.setattr(sessmod, "encode_opus", lambda a: b"ogg")
    sp = FakeSpeaker()
    sp.said.append((1, "The budget is approved and Maria sends the minutes."))
    s = _live_session(FakeTier2(["The budget is approved and Maria sends"]))
    s.speaker = sp
    s._on_progress(LiveCons(), Progress(audio=np.zeros(16000, np.float32), start_sample=0, speech_ms=700))
    await _drain(s)
    assert s._room.local_participant.sent == []


def test_orb_state_follows_what_the_assistant_does():
    sp = FakeSpeaker()
    s = _session(speaker=sp)
    assert s._orb_state() == ("idle", None)
    s._recognising = 1
    assert s._orb_state() == ("transcribing", None)
    s.consumers = {"TR1": Cons("user-2", True)}
    assert s._orb_state() == ("listening", "user-2")
    s._questions.put_nowait(Question("user-1", "Ann", "what is the budget?", "voice"))
    assert s._orb_state() == ("thinking", None)
    sp._busy = True
    assert s._orb_state() == ("speaking", None)


async def test_state_is_sent_on_change_and_as_a_heartbeat(monkeypatch):
    monkeypatch.setattr(sessmod, "STATE_TICK_S", 0.001)
    monkeypatch.setattr(sessmod, "STATE_HEARTBEAT_S", 3600)
    s = _live_session(FakeTier2([]))
    task = asyncio.create_task(s._state_loop())
    await asyncio.sleep(0.02)
    s._recognising = 1
    await asyncio.sleep(0.02)
    s._recognising = 0
    await asyncio.sleep(0.02)
    task.cancel()
    await _drain(s)
    states = [m["state"] for m, _d, _t in s._room.local_participant.sent if m["type"] == "state"]
    assert states == ["idle", "transcribing", "idle"]
