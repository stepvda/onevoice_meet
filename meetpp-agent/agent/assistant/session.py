"""The AI assistant as a meeting participant (docs/AI_ASSISTANT.md §Agent).

* Joins visibly under its own identity and name (INV-5), publishes one
  microphone track (its voice) and subscribes to every participant's
  microphone (TRA-1: everyone is transcribed, no consent filter — the
  notice says so, TRA-12/14).
* Per track: the same supervised consumer and Silero segmenter as Meet++.
  Each utterance is recognised by meetpp-speech (Whisper large-v3-turbo,
  tier 2) first, by the local small model when tier 2 is busy or down, and
  posted as a transcript line under the speaker's name.
* Addressed (LIS-2..4, LIS-6): the wake name at the start or end of an
  utterance. Without the name only a reply to a question it just asked that
  person ("Would you like me to open it?" — not "Anything else?"), within
  REPLY_WINDOW_S of the end of its speech and while nobody else talks, or
  the words after the name alone ("Chatbot?" → "Yes?"). Typed questions come
  from meeting-api. The name with nothing after it, or with a pointer back
  ("there was a question for you"), takes the same person's earlier words of
  the last minute as the question; a question that stops on "the", "and"…
  waits MERGE_WAIT_S for the rest of the sentence.
* Live (docs/AI_ASSISTANT.md §Live): while a person speaks, their words so
  far are recognised every LIVE_EVERY_MS (tier 2 interim priority: only on
  free capacity, never queued) and sent to the meeting's people over the data
  channel (topic LIVE_TOPIC), then replaced by the final line. The same
  channel carries the assistant's state for the orb: listening, transcribing,
  thinking, speaking or idle.
* End of turn and speculation (docs/AI_ASSISTANT_LATENCY.md, phase 2): at a
  PAUSE_MS pause, Smart Turn (turn.py) reads the utterance. Finished closes it
  at SHORT_END_MS of silence, unfinished waits LONG_END_MS for the rest. A
  likely-finished pause is recognised at once (the text is reused when the
  utterance closes there), and when that text is a question for the
  assistant, the answer starts before the question is known to be over: it
  is spoken only after the final text matches (confirmed), else cancelled.
* While the answer is not ready, a pre-synthesised "One moment." after
  ACK_AFTER_S, and "Let me look that up." when it searches (once each).
* Answer: meeting-api's /ask streams speakable text; sentences are
  synthesised (Kokoro am_michael by default) and played while the next is
  synthesised (ANS-3).
* Barge-in (LIS-5): someone talks for START_MS while it speaks → it stops
  for everyone at once and forgets the queued speech. The full answer still
  lands in the chat (meeting-api runs it to the end).
* Own voice (LIS-8): it never subscribes to its own track; text that repeats
  what it just said is dropped as echo.
* Self-correction (TRA-6..10): after each line, meeting-api's local model
  proposes fixes for recent lines; each is checked against that line's audio
  (a biased second recognition pass, background priority) and only then
  applied. Line audio stays in memory for AUDIO_KEEP_S and is never written
  to disk (END-4).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx
import numpy as np

from .. import config
from ..audio_store import encode_opus
from ..consumer import TrackConsumer, livekit_pcm
from ..poster import dumps, sign_request
from ..stt import STTResult, blocklist_match, tail_text
from ..tier2 import Tier2Busy, Tier2Client, Tier2Error, build_tier2_prompt, degenerate_reason
from ..worker import STTWorker, WorkItem
from . import turn as turn_mod
from . import wake
from .speech import SentenceChunker, Speaker, wav_to_pcm

log = logging.getLogger("meetpp.assistant")

# Without the name: a reply to a question the assistant just asked the same
# person, within this long of the end of its speech, while nobody else talks.
# (2026-12-31: a 30 s window after every answer, renewed by each answer, made
# it answer everything said near it.)
REPLY_WINDOW_S = 10.0
# "Chatbot, yes." still answers the question it asked this long ago.
ASKED_BACK_S = 120.0
PAUSE_MS = 300
SHORT_END_MS = 500
LONG_END_MS = 2000
MERGE_WAIT_S = 2.0
POINTER_BACK_S = 60.0
ACK_AFTER_S = 0.7
SPEC_START_WAIT_S = 10.0
# Self-correction gives way to questions (it shares the model), and runs at
# most this often; its window (correction.py, 60 s) still covers every line.
CORRECTION_EVERY_S = 30.0
# A question that ends on one of these is not finished (C3).
CONTINUATION = frozenset(
    "and or but the a an of to for with from by into my your our their his her its these those "
    "if because than um uh er erm which whose".split()
)
_POINTER_BACK = re.compile(
    r"^(?:(?:so|well|hey|ok|okay|and)\s+)?(?:"
    r"there (?:was|is) (?:a |one )?question(?: for you)?"
    r"|(?:can you |could you |would you |please )?answer (?:that|this|it|the question|my question|me)"
    r"|(?:did you )?(?:hear|get) (?:that|me|the question|my question)"
    r"|what i (?:just )?(?:asked|said)"
    r"|(?:i|we) (?:just )?asked you(?: something| a question)?"
    r"|you were asked(?: something| a question)?"
    r"|(?:the|my) question"
    r")\b"
)
# Said to it, but not a question: nothing to answer.
NOT_A_QUESTION = {
    "stop", "stop talking", "stop it", "be quiet", "quiet", "shut up", "enough", "thanks", "thank you",
    "thank you very much", "ok", "okay", "ok thanks", "okay thanks", "never mind", "nevermind", "cancel",
    "that's all", "that is all", "got it", "great", "perfect", "fine", "no", "yes", "sorry",
}
# Replies to its own question: these are answers, not "nothing to answer".
YES_NO = frozenset({
    "yes", "no", "yes please", "no thanks", "no thank you", "sure", "ok", "okay", "please", "please do",
    "go ahead", "do it", "yeah", "yep", "nope", "not now", "yes do it", "ok go ahead", "okay go ahead",
})
# The last sentence of an answer that only offers more help: no reply expected.
_CLOSING_OFFER = re.compile(
    r"\b(?:anything|something) else\b|\belse (?:i|you|we) (?:can|could|would|should)\b|\bhelp (?:you )?with\b"
    r"|\btalk about\b|\bkeep going\b|\bany (?:other |more )?questions\b|\bmove on\b",
    re.IGNORECASE,
)
TIER2_BUDGET_S = 4.0
LIVE_TOPIC = "meet-assistant-live"
LIVE_EVERY_MS = 700
LIVE_BUDGET_S = 2.0
STATE_TICK_S = 0.1
STATE_HEARTBEAT_S = 5.0
AUDIO_KEEP_S = 180.0
CONTEXT_REFRESH_S = 60.0
BARGE_POLL_S = 0.03
STATUS_HEARTBEAT_S = 30.0
ASK_TIMEOUT_S = 900.0
RECONNECT_BACKOFF_S = (1.0, 2.0, 5.0, 10.0, 20.0)
IGNORED_PREFIXES = ("ai-assistant-", "meetpp-", "composite-", "egress-", "EG_", "viewer-", "playback", "recorder")


def ends_open(text: str) -> bool:
    """The words stop mid-sentence: "go and find the flaws in the"."""
    t = (text or "").rstrip()
    if t.endswith(("...", "…", ",", "-", "–", "—")):
        return True
    toks = wake.tokens(t)
    return bool(toks) and toks[-1] in CONTINUATION


def asks_back(answer: str) -> bool:
    """The answer ends on a question for the asker ("Would you like me to
    open it?"), not on a closing offer ("Anything else I can help with?")."""
    t = (answer or "").strip()
    if not t.endswith("?"):
        return False
    last = re.split(r"(?<=[.!?])\s+", t)[-1]
    return not _CLOSING_OFFER.search(last)


def points_back(text: str) -> bool:
    """"there was a question for you", "answer that": the question is earlier."""
    toks = wake.tokens(text)
    return 0 < len(toks) <= 7 and bool(_POINTER_BACK.match(" ".join(toks)))


def same_words(a: str, b: str) -> bool:
    return wake.tokens(a) == wake.tokens(b)


def _is_standard(p) -> bool:
    k = getattr(p, "kind", 0)
    return k == 0 or str(k).upper().endswith("STANDARD")


def _is_mic(pub) -> bool:
    s = getattr(pub, "source", None)
    return s == 2 or str(s).upper().endswith("MICROPHONE")


# ─── meeting-api (internal, signed) ───────────────────────────────────────


class AssistantApi:
    def __init__(self, client: httpx.AsyncClient, base_url: str, secret: str, aid: str) -> None:
        self.client = client
        self.base = f"{base_url.rstrip('/')}/api/v1/internal/assistant/{aid}"
        self.secret = secret

    def _req(self, method: str, path: str, body: Any = None, timeout: float = 10.0) -> httpx.Request:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        return self.client.build_request(
            method, f"{self.base}{path}", content=dumps(body) if body is not None else b"", headers=headers, timeout=timeout
        )

    async def call(self, method: str, path: str, body: Any = None, timeout: float = 10.0) -> dict | None:
        try:
            r = await self.client.send(sign_request(self.secret, self._req(method, path, body, timeout)))
        except httpx.HTTPError as exc:
            log.warning("ASSISTANT api %s %s failed: %s", method, path, type(exc).__name__)
            return None
        if r.status_code == 410:
            raise SessionGone()
        if r.status_code >= 400:
            log.info("ASSISTANT api %s %s → %d %s", method, path, r.status_code, (r.text or "")[:120])
            return None
        return r.json() if r.content else {}

    async def ask(self, body: dict):
        """Yield the /ask stream's events."""
        req = self._req("POST", "/ask", body, timeout=ASK_TIMEOUT_S)
        req.headers["Accept"] = "text/event-stream"
        r = await self.client.send(sign_request(self.secret, req), stream=True)
        try:
            if r.status_code == 410:
                raise SessionGone()
            if r.status_code >= 400:
                raise RuntimeError(f"ask → {r.status_code}")
            async for line in r.aiter_lines():
                if line.startswith("data:"):
                    try:
                        yield json.loads(line[5:].strip())
                    except ValueError:
                        continue
        finally:
            await r.aclose()


class SessionGone(RuntimeError):
    """meeting-api ended this assistant session."""


# ─── session ──────────────────────────────────────────────────────────────


@dataclass
class Question:
    identity: str
    name: str
    text: str
    source: str  # "voice" | "chat"
    message_id: int | None = None
    line_id: int | None = None
    at: float = field(default_factory=time.monotonic)  # when the question was complete
    speech_end: float | None = None  # when its speech ended (monotonic), for the timing
    stt_ms: int | None = None  # utterance closed → text known
    spec: dict | None = None  # the speculative answer it confirms


@dataclass
class AssistantServices:
    http: httpx.AsyncClient
    worker: STTWorker | None
    vad: Any
    tier2: Tier2Client | None
    meeting_api_url: str = config.MEETING_API_URL
    secret: str = config.INTERNAL_SECRET
    room_factory: Callable[[], Any] | None = None
    stream_factory: Callable = livekit_pcm
    offload: Callable | None = None
    ws_url_override: str = config.LIVEKIT_WS_URL_INTERNAL
    clock: Callable[[], float] = time.monotonic
    language: str = config.ASSISTANT_LANGUAGE
    turn: Any = None  # turn.SmartTurn, or None: the silence alone ends a turn


class AssistantSession:
    def __init__(
        self,
        aid: str,
        *,
        room: str,
        ws_url: str,
        token: str,
        identity: str,
        display_name: str,
        wake_name: str,
        inviter_identity: str,
        services: AssistantServices,
        tts_engine: str = "kokoro",
        tts_voice: str = "am_michael",
        correction: bool = True,
        meeting_title: str = "",
        api: AssistantApi | None = None,
        speaker: Speaker | None = None,
        speculate: bool = config.ASSISTANT_SPECULATE,
        ack_phrase: str = config.ASSISTANT_ACK_PHRASE,
        tool_phrase: str = config.ASSISTANT_TOOL_PHRASE,
        live_text: bool = config.ASSISTANT_LIVE_TEXT,
    ) -> None:
        self.aid = aid
        self.room_name = room
        self.ws_url = ws_url
        self.token = token
        self.identity = identity
        self.display_name = display_name
        self.wake_name = wake_name
        self.inviter_identity = inviter_identity
        self.services = services
        self.tts_engine = tts_engine
        self.tts_voice = tts_voice
        self.correction = correction
        self.meeting_title = meeting_title
        self._clock = services.clock
        self.api = api or AssistantApi(services.http, services.meeting_api_url, services.secret, aid)
        self.speaker = speaker or Speaker(synth=self._synth, on_first_audio=self._on_first_audio)
        self.glossary = ", ".join(x for x in (meeting_title, wake_name) if x)
        self.participants: dict[str, str] = {}

        self._room = None
        self.connected = False
        self.closed = False
        self.failed: str | None = None
        self.consumers: dict[str, TrackConsumer] = {}
        self._tasks: set[asyncio.Task] = set()
        self._questions: asyncio.Queue[Question] = asyncio.Queue()
        self._answer_task: asyncio.Task | None = None
        self._current: dict | None = None  # {"message_id", "question", "first_audio", "interrupted"}
        self._follow: dict | None = None  # {"identity", "until", "opened", "replies"}
        self._asked: dict | None = None  # {"identity", "at"}: its last answer asked them something
        self._last_human: tuple[str, float] | None = None
        self._line_order: asyncio.Lock = asyncio.Lock()
        self._lines: deque[dict] = deque(maxlen=400)  # {"id", "identity", "text", "t_end", "audio", "at"}
        self._transcript = ""
        self._correcting = False
        self._last_correction = float("-inf")
        self.speculate = speculate
        # "|" separates phrases that take turns ("One moment.|Let me see.").
        self._phrases = {k: [x.strip() for x in (v or "").split("|") if x.strip()]
                         for k, v in (("ack", ack_phrase), ("tool", tool_phrase))}
        self._fillers: dict[str, list[tuple[np.ndarray, int, str]]] = {}
        self._filler_turn: dict[str, int] = {}
        self._spec: dict | None = None  # the speculative answer in flight
        self._spec_stt: dict[str, dict] = {}  # track sid → recognition started at a pause
        self._pending: dict | None = None  # a half sentence waiting for the rest
        self._answered_upto = float("-inf")  # lines before this were asked already
        self.live_text = live_text
        self._live: dict[str, dict] = {}  # track sid → the open utterance's live text
        self._recognising = 0
        self._outbox: asyncio.Queue[bytes] = asyncio.Queue()
        self.live_sent = 0
        # metrics
        self.lines_posted = 0
        self.answers = 0
        self.interruptions = 0
        self.echo_dropped = 0
        self.live_kept = 0  # lines whose final recognition failed: the live words were kept
        self.corrections = 0
        self.speculative = 0
        self.speculative_used = 0
        self.question_to_speech_ms: list[int] = []
        self.speech_end_to_speech_ms: list[int] = []

    # ── lifecycle ─────────────────────────────────────────────────────────
    async def start(self) -> None:
        room = (self.services.room_factory or _default_room)()
        self._bind(room)
        url = self.services.ws_url_override or self.ws_url
        opts = _room_options()
        connect = asyncio.ensure_future(room.connect(url, self.token, options=opts) if opts else room.connect(url, self.token))
        await asyncio.shield(connect)
        self._room = room
        self.connected = True
        await self.speaker.publish(room)
        self.speaker.start()
        self._sync_room()
        self._spawn(self._answer_loop())
        self._spawn(self._barge_loop())
        self._spawn(self._context_loop())
        self._spawn(self._prepare_fillers())
        self._spawn(self._outbox_loop())
        self._spawn(self._state_loop())
        log.info("ASSISTANT join aid=%s room=%s identity=%s tts=%s/%s", self.aid, self.room_name, self.identity, self.tts_engine, self.tts_voice)

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.speaker.interrupt()
        if self._spec is not None:
            self._drop_spec(self._spec)
        if self._pending is not None:
            self._pending["handle"].cancel()
            self._pending = None
        if self._answer_task is not None:
            self._answer_task.cancel()
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*(c.stop(flush=False) for c in self.consumers.values()), return_exceptions=True)
        self.consumers.clear()
        await self.speaker.close()
        self._lines.clear()  # no audio outlives the session
        room, self._room = self._room, None
        if room is not None:
            try:
                await room.disconnect()
            except Exception:  # noqa: BLE001
                pass
        log.info("ASSISTANT leave aid=%s answers=%d interruptions=%d lines=%d", self.aid, self.answers, self.interruptions, self.lines_posted)

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    def health(self) -> dict:
        def p50(xs: list[int]) -> int | None:
            return sorted(xs)[len(xs) // 2] if xs else None

        return {
            "assistant_id": self.aid,
            "room": self.room_name,
            "connected": self.connected,
            "speaking": self.speaker.busy,
            "consumers": len(self.consumers),
            "lines": self.lines_posted,
            "answers": self.answers,
            "interruptions": self.interruptions,
            "echo_dropped": self.echo_dropped,
            "corrections": self.corrections,
            "first_audio_ms_p50": p50(self.speaker.first_audio_ms),
            "synth_ms_p50": p50(self.speaker.synth_ms),
            "question_to_speech_ms_p50": p50(self.question_to_speech_ms),
            "speech_end_to_speech_ms_p50": p50(self.speech_end_to_speech_ms),
            "speculative": self.speculative,
            "speculative_used": self.speculative_used,
            "live_sent": self.live_sent,
            "live_kept": self.live_kept,
            "smart_turn_ms_p50": p50(getattr(self.services.turn, "ms", None) or []),
            "failed": self.failed,
        }

    # ── room ──────────────────────────────────────────────────────────────
    def _bind(self, room) -> None:
        def guard(fn):
            def handler(*args):
                if self.closed:
                    return
                try:
                    fn(*args)
                except Exception:  # noqa: BLE001
                    log.exception("ASSISTANT aid=%s handler %s failed", self.aid, fn.__name__)

            return handler

        room.on("participant_connected", guard(self._on_participant_connected))
        room.on("participant_disconnected", guard(self._on_participant_disconnected))
        room.on("track_published", guard(lambda pub, p: self._reconcile_pub(pub, p)))
        room.on("track_unpublished", guard(lambda pub, p: self._stop_consumer(pub.sid)))
        room.on("track_subscribed", guard(self._on_track_subscribed))
        room.on("track_unsubscribed", guard(lambda track, pub, p: self._stop_consumer(pub.sid)))
        room.on("reconnected", guard(lambda *a: self._sync_room()))
        room.on("disconnected", lambda *a: self._on_disconnected(room))

    def _human(self, p) -> bool:
        ident = getattr(p, "identity", "") or ""
        return _is_standard(p) and ident != self.identity and not ident.startswith(IGNORED_PREFIXES)

    def _sync_room(self) -> None:
        room = self._room
        if room is None:
            return
        for p in list(room.remote_participants.values()):
            if self._human(p):
                self.participants[p.identity] = p.name or p.identity
            for pub in list(p.track_publications.values()):
                self._reconcile_pub(pub, p)

    def _reconcile_pub(self, pub, p) -> None:
        if not (_is_mic(pub) and self._human(p)) or self.closed:
            return
        if not getattr(pub, "subscribed", False):
            pub.set_subscribed(True)
        elif getattr(pub, "track", None) is not None and pub.sid not in self.consumers:
            self._start_consumer(pub.track, pub, p)

    def _on_participant_connected(self, p) -> None:
        if self._human(p):
            self.participants[p.identity] = p.name or p.identity

    def _on_participant_disconnected(self, p) -> None:
        for sid, c in list(self.consumers.items()):
            if c.identity == p.identity:
                self._stop_consumer(sid)
        self.participants.pop(p.identity, None)

    def _on_track_subscribed(self, track, pub, p) -> None:
        if _is_mic(pub) and self._human(p):
            self._start_consumer(track, pub, p)

    def _on_disconnected(self, room) -> None:
        if room is not self._room or self.closed:
            return
        self.connected = False
        self._spawn(self._reconnect())

    async def _reconnect(self) -> None:
        for delay in RECONNECT_BACKOFF_S:
            await asyncio.sleep(delay)
            if self.closed:
                return
            try:
                await asyncio.gather(*(c.stop(flush=False) for c in self.consumers.values()), return_exceptions=True)
                self.consumers.clear()
                room = (self.services.room_factory or _default_room)()
                self._bind(room)
                url = self.services.ws_url_override or self.ws_url
                opts = _room_options()
                await (room.connect(url, self.token, options=opts) if opts else room.connect(url, self.token))
                self._room = room
                self.connected = True
                self.speaker.source = None
                await self.speaker.publish(room)
                self._sync_room()
                log.warning("ASSISTANT aid=%s reconnected", self.aid)
                return
            except Exception as exc:  # noqa: BLE001
                log.warning("ASSISTANT aid=%s reconnect failed: %s", self.aid, exc)
        self.failed = "could not reconnect to the meeting"
        try:
            await self.api.call("POST", "/status", {"state": "failed", "error": self.failed})
        except SessionGone:
            pass

    def _start_consumer(self, track, pub, p) -> None:
        if pub.sid in self.consumers or self.closed:
            return
        c = TrackConsumer(
            track_sid=pub.sid,
            identity=p.identity,
            name=p.name or p.identity,
            track=track,
            stream_factory=self.services.stream_factory,
            vad_factory=self.services.vad.new_stream,
            on_utterance=self._on_utterance,
            clock=self._clock,
            offload=self.services.offload,
            # Without Smart Turn nothing tells a final pause from any other:
            # no pause hook (and no speculation), the 800 ms decides.
            pause_ms=PAUSE_MS if self.services.turn is not None else 0,
            on_pause=self._on_pause,
            progress_ms=LIVE_EVERY_MS if self.live_text else 0,
            on_progress=self._on_progress,
        )
        self.consumers[pub.sid] = c
        c.start()

    def _stop_consumer(self, track_sid: str) -> None:
        self._spec_stt.pop(track_sid, None)
        st = self._live.pop(track_sid, None)
        if st is not None and st["seq"]:
            self._publish({"type": "final", "uid": st["uid"], "line_id": None})
        c = self.consumers.pop(track_sid, None)
        if c is not None:
            self._spawn(c.stop(flush=True))

    # ── barge-in (LIS-5) ──────────────────────────────────────────────────
    async def _barge_loop(self) -> None:
        while not self.closed:
            await asyncio.sleep(BARGE_POLL_S)
            if not self.speaker.busy or self._current is None:
                continue
            who = self._talking_now()
            if who is not None:
                self.interrupt(who)

    def _talking_now(self) -> str | None:
        """A participant whose segmenter has opened an utterance: at least
        START_MS (250 ms) of speech, so a cough, a click or a short noise
        does not count."""
        for c in self.consumers.values():
            seg = c.segmenter
            if seg is not None and seg.in_speech:
                return c.identity
        return None

    def interrupt(self, by: str | None) -> None:
        cur = self._current
        if not self.speaker.interrupt():
            return
        self.interruptions += 1
        if cur is not None and not cur.get("interrupted"):
            cur["interrupted"] = True
            self._spawn(self._speech_state(cur, "interrupted"))
        # Talking over it is not talking to it (people talk to each other):
        # no window without the name.
        self._follow = None
        log.info("ASSISTANT aid=%s interrupted by %s", self.aid, by)

    # ── utterances → recognition → line ───────────────────────────────────
    def _on_utterance(self, c: TrackConsumer, utt, t_start: float, t_end: float) -> None:
        if self.closed:
            return
        uid = uuid.uuid4().hex
        live = self._live.pop(c.track_sid, None)
        shown, shown_text = False, ""
        if live is not None and live["start"] == getattr(utt, "start_sample", None):
            uid, shown, shown_text = live["uid"], live["seq"] > 0, live["text"]
        elif live is not None and live["seq"]:
            self._publish({"type": "final", "uid": live["uid"], "line_id": None})
        done_at = self._clock()
        # When the speech ended: the closing silence's start, in the
        # monotonic clock (bounded: a test or a clock jump gives nonsense).
        speech_end = done_at
        ss = getattr(utt, "silence_start", None)
        if ss is not None:
            ended_wall = t_end - (utt.end_sample - ss) / 16000.0
            speech_end = min(done_at, max(done_at - 3.0, done_at - (time.time() - ended_wall)))
        # The recognition started at this utterance's final pause, if the
        # audio is the same (no speech after it): its text is the line's.
        rec = self._spec_stt.pop(c.track_sid, None)
        early = None
        if (rec is not None and rec["start"] == getattr(utt, "start_sample", None) and rec["silence"] == ss
                and rec["n"] == len(utt.audio)):
            early = rec["task"]
        self._spawn(self._recognise(c.identity, c.name, utt.audio, t_start, t_end, uid, done_at,
                                    speech_end=speech_end, early=early, shown=shown, shown_text=shown_text))

    async def _recognise(self, identity: str, name: str, audio: np.ndarray, t_start: float, t_end: float, uid: str,
                         done_at: float, speech_end: float | None = None, early: asyncio.Future | None = None,
                         shown: bool = False, shown_text: str = "") -> None:
        self._recognising += 1
        line_id = None
        try:
            line_id = await self._recognise_line(identity, name, audio, t_start, t_end, uid, done_at, speech_end, early,
                                                 shown_text)
        finally:
            self._recognising -= 1
            if shown:  # its live text gives way to the line (or goes: nothing was said)
                self._publish({"type": "final", "uid": uid, "line_id": line_id})

    async def _recognise_line(self, identity, name, audio, t_start, t_end, uid, done_at, speech_end, early,
                              shown_text: str = "") -> int | None:
        text = stt = ""
        if early is not None:
            try:
                text, stt = await early
            except Exception:  # noqa: BLE001 — recognise it the usual way
                text = ""
        if not text:
            text, stt = await self._transcribe(identity, name, audio, t_start, t_end, uid)
        stt_ms = max(0, int((self._clock() - done_at) * 1000))
        if not text or blocklist_match(text):
            if not shown_text:
                return None
            # Everyone saw these words while they were said: they stay. The
            # final recognition found nothing usable (dropped, degenerate, a
            # known hallucination); the live guess, checked the same way
            # when shown, heard them.
            text, stt = shown_text, "live"
            self.live_kept += 1
        if wake.is_echo(text, self.speaker.recent_texts()):
            self.echo_dropped += 1
            return None
        async with self._line_order:
            try:
                res = await self.api.call(
                    "POST", "/lines",
                    {"identity": identity, "name": name, "text": text, "t_start": t_start, "t_end": t_end,
                     "stt": stt, "utt_id": uid, "lang": self.services.language, "at": t_start},
                )
            except SessionGone:
                return None
        line_id = (res or {}).get("id")
        self.lines_posted += 1
        self._transcript = tail_text(f"{self._transcript} {text}", 1000)
        if line_id:
            self._lines.append({"id": line_id, "identity": identity, "text": text, "t_end": t_end,
                                "audio": audio, "at": self._clock()})
            self._prune_audio()
        self._consider(identity, name, text, line_id, done_at, speech_end=speech_end, stt_ms=stt_ms)
        if line_id and self.correction and self._may_correct():
            self._spawn(self._correct(line_id))
        return line_id if isinstance(line_id, int) else None

    def _may_correct(self) -> bool:
        """Not while a question waits or is answered, and at most every
        CORRECTION_EVERY_S (it shares the model with the answers)."""
        if (self._correcting or self._current is not None or self._spec is not None or self._pending is not None
                or not self._questions.empty()):
            return False
        now = self._clock()
        if now - self._last_correction < CORRECTION_EVERY_S:
            return False
        self._last_correction = now
        return True

    # ── end of turn, speculation (phase 2) ────────────────────────────────
    def _on_pause(self, c: TrackConsumer, pause, silence_wall: float) -> None:
        if self.closed:
            return
        self._spawn(self._pause_turn(c, pause))

    @staticmethod
    def _still_paused(c: TrackConsumer, seg, pause) -> bool:
        return seg is not None and c.segmenter is seg and getattr(seg, "pause_start", None) == pause.silence_start

    async def _pause_turn(self, c: TrackConsumer, pause) -> None:
        seg = c.segmenter
        old = self._spec
        if old is not None and old["track"] == c.track_sid and old["silence"] != pause.silence_start:
            self._drop_spec(old)  # the speaker went on after that guess
        turn = self.services.turn
        if turn is None:
            return
        p = await asyncio.to_thread(turn.probability, pause.audio)
        if p is None or not self._still_paused(c, seg, pause):
            return  # no verdict, or the speaker went on: the 800 ms default stays
        if p < turn_mod.INCOMPLETE:
            seg.set_end_silence(LONG_END_MS, pause.silence_start)  # wait for the rest of the sentence
            return
        if p >= turn_mod.COMPLETE:
            seg.set_end_silence(SHORT_END_MS, pause.silence_start)
        tier2 = self.services.tier2
        if not self.speculate or tier2 is None or not tier2.up:
            return
        # Tier 2 only: a guess is not worth turn's CPU (the close recognises it anyway).
        task = asyncio.ensure_future(
            self._transcribe(c.identity, c.name, pause.audio, 0.0, 0.0, uuid.uuid4().hex, tier1=False))
        rec = {"start": pause.start_sample, "silence": pause.silence_start, "n": len(pause.audio), "task": task}
        self._spec_stt[c.track_sid] = rec
        try:
            text, _stt = await task
        except Exception:  # noqa: BLE001
            return
        if not text or self._spec_stt.get(c.track_sid) is not rec:
            return  # already closed (its line uses this text) or replaced by a later pause
        live = self._live_state(c, pause.start_sample)
        if live is not None:
            self._show_live(c, live, text)
        if ends_open(text):
            if self._still_paused(c, seg, pause):
                seg.set_end_silence(LONG_END_MS, pause.silence_start)
            return
        self._maybe_speculate(c, pause, text)

    def _would_address(self, identity: str, text: str) -> str | None:
        """The question in `text` if it were said now — no side effects."""
        now = self._clock()
        m = wake.match_wake_name(text, self.wake_name)
        if m.matched:
            q = wake.strip_wake_name(text, m)
            replies = self._was_asked(identity, now)
        else:
            if not self._in_window(identity, now, self._last_human):
                return None
            q, replies = text, bool(self._follow.get("replies"))
        toks = wake.tokens(q)
        norm = " ".join(toks)
        if replies and norm in YES_NO:
            return q
        if len(toks) < 2 or norm in NOT_A_QUESTION or ends_open(q) or points_back(q):
            return None
        return q

    def _was_asked(self, identity: str, now: float) -> bool:
        a = self._asked
        return a is not None and a["identity"] == identity and now - a["at"] <= ASKED_BACK_S

    def _in_window(self, identity: str, now: float, last: tuple[str, float] | None) -> bool:
        """`identity` may speak to it without the name now (`last`: who spoke before)."""
        f = self._follow
        if f is None or now > f["until"] or f["identity"] != identity:
            return False
        opened = f.get("opened", f["until"] - REPLY_WINDOW_S)
        return not (last is not None and last[0] != identity and last[1] >= opened)

    def _maybe_speculate(self, c: TrackConsumer, pause, text: str) -> None:
        if (self._spec is not None or self._current is not None or self._pending is not None
                or not self._questions.empty() or self.closed):
            return
        q = self._would_address(c.identity, text)
        if q is None:
            return
        spec = {"identity": c.identity, "name": c.name, "text": q, "track": c.track_sid, "silence": pause.silence_start,
                "spec_id": None, "cancelled": False, "events": asyncio.Queue(), "t0": self._clock()}
        body = {"identity": c.identity, "name": c.name, "text": q, "source": "voice", "speculative": True}
        spec["reader"] = self._spawn(self._spec_reader(spec, body))
        self._spec = spec
        self.speculative += 1

    async def _spec_reader(self, spec: dict, body: dict) -> None:
        """Buffer the speculative answer's events; nothing is spoken from here."""
        try:
            async for ev in self.api.ask(body):
                if ev.get("type") == "start":
                    spec["spec_id"] = ev.get("spec_id")
                    if spec["cancelled"]:
                        if spec["spec_id"]:
                            self._spawn(self._cancel_remote(spec["spec_id"]))
                        return
                spec["events"].put_nowait(ev)
                if ev.get("type") == "done":
                    return
        except SessionGone:
            return
        except Exception as exc:  # noqa: BLE001 — the question is asked the usual way
            log.info("ASSISTANT aid=%s speculative answer failed: %s", self.aid, type(exc).__name__)
        finally:
            spec["events"].put_nowait({"type": "_end"})

    def _drop_spec(self, spec: dict) -> None:
        spec["cancelled"] = True
        if self._spec is spec:
            self._spec = None
        if spec.get("spec_id"):
            self._spawn(self._cancel_remote(spec["spec_id"]))
            reader = spec.get("reader")
            if reader is not None and not reader.done():
                reader.cancel()
        # (no id yet: the reader cancels it when the start event arrives)

    async def _cancel_remote(self, spec_id: str) -> None:
        try:
            await self.api.call("POST", f"/answers/spec/{spec_id}/cancel", {})
        except SessionGone:
            pass

    async def _transcribe(self, identity, name, audio, t_start, t_end, uid, tier1: bool = True) -> tuple[str, str]:
        dur = len(audio) / 16000.0
        tier2 = self.services.tier2
        if tier2 is not None and tier2.up:
            try:
                data = await asyncio.to_thread(encode_opus, audio)
                prompt = build_tier2_prompt(self.glossary, tail_text(self._transcript, 300))
                res = await tier2.transcribe(data, prompt, timeout=TIER2_BUDGET_S, language=self.services.language)
                text = (res.get("text") or "").strip()
                if text and not degenerate_reason(text, dur, bool(res.get("repetition"))):
                    return text, "tier2"
            except (Tier2Busy, Tier2Error) as exc:
                log.info("ASSISTANT aid=%s tier 2 → tier 1 (%s)", self.aid, exc)
        worker = self.services.worker
        if worker is None or not tier1:
            return "", ""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()

        def on_result(item: WorkItem, r: STTResult) -> None:
            if not fut.done():
                fut.set_result("" if r.dropped else (r.text or "").strip())

        def on_drop(item: WorkItem, reason: str) -> None:
            if not fut.done():
                fut.set_result("")

        worker.submit(WorkItem(
            session_id=self.aid, utterance_id=uid, identity=identity, name=name, audio=audio,
            t_start=t_start, t_end=t_end, on_result=on_result, on_drop=on_drop,
            prompt_fn=lambda: (self.glossary + " " + tail_text(self._transcript, 200)).strip() or None,
        ))
        try:
            return await asyncio.wait_for(fut, 60.0), "tier1"
        except asyncio.TimeoutError:
            return "", ""

    def _prune_audio(self) -> None:
        now = self._clock()
        for ln in self._lines:
            if ln.get("audio") is not None and now - ln["at"] > AUDIO_KEEP_S:
                ln["audio"] = None

    # ── live text and state (data channel) ────────────────────────────────
    def _live_state(self, c: TrackConsumer, start_sample: int) -> dict | None:
        """The live text of the utterance that starts at `start_sample` (new if needed)."""
        if not self.live_text or self.closed:
            return None
        st = self._live.get(c.track_sid)
        if st is None or st["start"] != start_sample:
            if st is not None and st["seq"]:
                self._publish({"type": "final", "uid": st["uid"], "line_id": None})
            st = {"start": start_sample, "uid": uuid.uuid4().hex, "seq": 0, "text": "", "busy": False, "next": None}
            self._live[c.track_sid] = st
        return st

    def _on_progress(self, c: TrackConsumer, prog) -> None:
        tier2 = self.services.tier2
        if tier2 is None or not tier2.up:
            return  # tier 1 is too slow for live text on turn's CPUs
        st = self._live_state(c, prog.start_sample)
        if st is None:
            return
        if st["busy"]:
            st["next"] = prog  # the newest audio goes next; older ones are dropped
            return
        st["busy"] = True
        self._spawn(self._live_guess(c, st, prog))

    async def _live_guess(self, c: TrackConsumer, st: dict, prog) -> None:
        try:
            while prog is not None:
                text = await self._guess_text(prog.audio)
                if self._live.get(c.track_sid) is not st:
                    return  # the utterance closed: its line takes over
                if text:
                    self._show_live(c, st, text)
                prog, st["next"] = st["next"], None
        finally:
            st["busy"] = False

    async def _guess_text(self, audio: np.ndarray) -> str:
        tier2 = self.services.tier2
        if tier2 is None or not tier2.up:
            return ""
        try:
            data = await asyncio.to_thread(encode_opus, audio)
            prompt = build_tier2_prompt(self.glossary, tail_text(self._transcript, 300))
            res = await tier2.transcribe(data, prompt, timeout=LIVE_BUDGET_S, language=self.services.language,
                                         priority="interim")
        except (Tier2Busy, Tier2Error):
            return ""
        text = (res.get("text") or "").strip()
        if not text or degenerate_reason(text, len(audio) / 16000.0, bool(res.get("repetition"))):
            return ""
        return text

    def _show_live(self, c: TrackConsumer, st: dict, text: str) -> None:
        if text == st["text"] or blocklist_match(text) or wake.is_echo(text, self.speaker.recent_texts()):
            return
        st["text"] = text
        st["seq"] += 1
        self._publish({"type": "partial", "uid": st["uid"], "identity": c.identity, "name": c.name,
                       "text": text, "seq": st["seq"]})

    def _publish(self, msg: dict) -> None:
        """To the meeting's people only (the chat's readers: no viewers, no
        recorders), in order, over the room's data channel."""
        if self.closed or not self.live_text:
            return
        self._outbox.put_nowait(json.dumps({"v": 1, **msg}, separators=(",", ":")).encode())

    async def _outbox_loop(self) -> None:
        while not self.closed:
            payload = await self._outbox.get()
            room, dest = self._room, sorted(self.participants)
            if room is None or not self.connected or not dest:
                continue
            try:
                await room.local_participant.publish_data(payload, reliable=True, topic=LIVE_TOPIC,
                                                          destination_identities=dest)
                self.live_sent += 1
            except Exception as exc:  # noqa: BLE001 — live text is a nicety
                log.debug("ASSISTANT aid=%s live send failed: %s", self.aid, exc)

    def _orb_state(self) -> tuple[str, str | None]:
        if self.speaker.busy:
            return "speaking", None
        if self._current is not None or self._pending is not None or not self._questions.empty():
            return "thinking", None
        who = self._talking_now()
        if who is not None:
            return "listening", who
        if self._recognising:
            return "transcribing", None
        return "idle", None

    async def _state_loop(self) -> None:
        """The orb's state: on every change (checked every STATE_TICK_S), and
        every STATE_HEARTBEAT_S for people who just came in."""
        last, sent = None, float("-inf")
        while not self.closed:
            await asyncio.sleep(STATE_TICK_S)
            if not self.connected:
                continue
            state, now = self._orb_state(), self._clock()
            if state != last or now - sent >= STATE_HEARTBEAT_S:
                self._publish({"type": "state", "state": state[0], "speaker": state[1]})
                last, sent = state, now

    # ── being addressed ───────────────────────────────────────────────────
    def _consider(self, identity: str, name: str, text: str, line_id: int | None, done_at: float,
                  speech_end: float | None = None, stt_ms: int | None = None) -> None:
        try:
            self._consider_line(identity, name, text, line_id, done_at, speech_end, stt_ms)
        finally:
            spec = self._spec
            if spec is not None and spec["identity"] == identity:
                self._drop_spec(spec)  # this person's turn ended with other words than the guess

    def _consider_line(self, identity, name, text, line_id, done_at, speech_end, stt_ms) -> None:
        now = self._clock()
        timing = {"line_id": line_id, "at": done_at, "speech_end": speech_end, "stt_ms": stt_ms}
        pend = self._pending
        if pend is not None and pend["q"].identity == identity:
            # C3: the rest of a half sentence.
            self._pending = None
            pend["handle"].cancel()
            m = wake.match_wake_name(text, self.wake_name)
            rest = wake.strip_wake_name(text, m) if m.matched else text
            q = pend["q"]
            q.text = f"{q.text.rstrip(' .…-–—')} {rest.strip()}".strip()
            q.line_id, q.at, q.speech_end, q.stt_ms = line_id or q.line_id, done_at, speech_end, stt_ms
            self._last_human = (identity, now)
            self._submit(q, merged=pend["merged"] + 1)
            return
        m = wake.match_wake_name(text, self.wake_name)
        if m.matched:
            q = wake.strip_wake_name(text, m)
            self._last_human = (identity, now)
            if self.speaker.busy:
                self.interrupt(identity)  # asked again by name: the new question wins
            empty = not q or len(wake.tokens(q)) == 0
            if empty or points_back(q):
                # C2: "Chatbot?" after a question, or "there was a question
                # for you": the question is what this person said before.
                earlier = self._earlier_words(identity, line_id, now, need_question=empty)
                if earlier:
                    self._follow = None
                    self._submit(Question(identity, name, earlier, "voice", **timing))
                    return
                if empty:
                    self._follow = {"identity": identity, "until": now + REPLY_WINDOW_S, "opened": now,
                                    "replies": False}
                    self._spawn(self._say_short("Yes?"))
                    return
            norm = " ".join(wake.tokens(q))
            if norm in NOT_A_QUESTION and not (norm in YES_NO and self._was_asked(identity, now)):
                self._follow = None
                return
            self._follow = None
            self._submit(Question(identity, name, q, "voice", **timing))
            return
        f = self._follow
        last = self._last_human
        self._last_human = (identity, now)
        if f is None:
            return
        if not self._in_window(identity, now, last):
            self._follow = None  # over, or somebody else talks (LIS-6: cross-talk, not a reply)
            return
        self._follow = None
        norm = " ".join(wake.tokens(text))
        if norm in NOT_A_QUESTION and not (f.get("replies") and norm in YES_NO):
            return
        self._submit(Question(identity, name, text, "voice", **timing))

    def _earlier_words(self, identity: str, line_id: int | None, now: float, need_question: bool = False) -> str:
        """This person's last unanswered lines of the past POINTER_BACK_S (up to 3)."""
        picked: list[str] = []
        for ln in reversed(self._lines):
            if now - ln["at"] > POINTER_BACK_S or ln["at"] <= self._answered_upto:
                break
            if ln["id"] == line_id or ln["identity"] != identity:
                continue
            picked.append(ln["text"])
            if len(picked) == 3:
                break
        if not picked:
            return ""
        picked.reverse()
        if need_question and not picked[-1].rstrip().endswith("?"):
            return ""
        return " ".join(picked)

    def _submit(self, q: Question, merged: int = 0) -> None:
        """Ask it — or, when it stops mid-sentence, wait a moment for the rest."""
        if q.source == "voice" and merged < 2 and ends_open(q.text):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                self._pending = {"q": q, "merged": merged, "handle": loop.call_later(MERGE_WAIT_S, self._flush_pending)}
                return
        self._dispatch(q)

    def _flush_pending(self) -> None:
        pend, self._pending = self._pending, None
        if pend is not None and not self.closed:
            self._dispatch(pend["q"])

    def _dispatch(self, q: Question) -> None:
        spec = self._spec
        if spec is not None:
            if spec["identity"] == q.identity and same_words(spec["text"], q.text) and not spec["cancelled"]:
                self._spec = None
                q.spec = spec  # _answer confirms it and speaks what it already has
            else:
                self._drop_spec(spec)
        self._answered_upto = self._clock()
        self._questions.put_nowait(q)

    def typed_question(self, payload: dict) -> None:
        self._questions.put_nowait(Question(
            identity=str(payload.get("identity") or ""), name=str(payload.get("name") or ""),
            text=str(payload.get("text") or ""), source="chat", message_id=payload.get("message_id"),
        ))

    async def _say_short(self, text: str) -> None:
        gen = self.speaker.new_generation()
        self.speaker.say(gen, text)

    # ── answering ─────────────────────────────────────────────────────────
    async def _answer_loop(self) -> None:
        while not self.closed:
            q = await self._questions.get()
            self._answer_task = asyncio.create_task(self._answer(q))
            try:
                await self._answer_task
            except asyncio.CancelledError:
                if self.closed:
                    return
            except SessionGone:
                return
            except Exception:  # noqa: BLE001
                log.exception("ASSISTANT aid=%s answer failed", self.aid)

    async def _answer(self, q: Question) -> None:
        if self.speaker.busy:
            await self.speaker.wait_idle(timeout=60.0)
        gen = self.speaker.new_generation()
        chunker = SentenceChunker()
        cur = {"message_id": None, "question": q, "first_audio": None, "interrupted": False, "gen": gen,
               "said": False, "ack": False, "tool": False, "spec": q.spec is not None, "text": "",
               "t_ask": q.spec["t0"] if q.spec is not None else self._clock(), "t_text": None}
        self._current = cur
        self.answers += 1
        ack = self._spawn(self._ack_later(cur)) if q.source == "voice" and self._phrases.get("ack") else None
        try:
            async for ev in self._answer_events(q, cur):
                t = ev.get("type")
                if t == "start":
                    cur["message_id"] = ev.get("message_id")
                elif t == "text" and not cur["interrupted"] and gen == self.speaker.gen:
                    cur["text"] += ev.get("text", "")
                    if cur["t_text"] is None:
                        cur["t_text"] = self._clock()
                    for piece in chunker.push(" " + ev.get("text", "")):
                        cur["said"] = True
                        self.speaker.say(gen, piece, cur["message_id"])
                elif t == "progress" and ev.get("label"):
                    self._filler(cur, "tool")
                elif t == "done":
                    break
                if cur["interrupted"] or gen != self.speaker.gen:
                    break  # meeting-api finishes the answer in the chat on its own
            if not cur["interrupted"] and gen == self.speaker.gen:
                rest = chunker.flush()
                if rest:
                    cur["said"] = True
                    self.speaker.say(gen, rest, cur["message_id"])
                await self.speaker.wait_idle(timeout=600.0)
                if not cur["interrupted"] and cur["message_id"]:
                    await self._speech_state(cur, "done" if cur["first_audio"] else "unavailable")
        finally:
            if ack is not None:
                ack.cancel()
            if self._current is cur:
                self._current = None
            if not cur["interrupted"]:
                # Only a question it asked them may be answered without the name.
                now = self._clock()
                if asks_back(cur["text"]):
                    self._follow = {"identity": q.identity, "until": now + REPLY_WINDOW_S, "opened": now,
                                    "replies": True}
                    self._asked = {"identity": q.identity, "at": now}
                else:
                    self._follow = None
                    self._asked = None
                self._last_human = None

    async def _answer_events(self, q: Question, cur: dict):
        """The answer's events: the speculative run's, once confirmed, or a new ask."""
        spec = q.spec
        if spec is not None:
            confirmed = False
            while True:
                try:
                    ev = await asyncio.wait_for(spec["events"].get(), None if confirmed else SPEC_START_WAIT_S)
                except asyncio.TimeoutError:
                    break
                t = ev.get("type")
                if t == "_end":
                    break
                if t == "start":
                    mid = await self._confirm_spec(spec, q)
                    if mid is None:
                        break
                    confirmed = True
                    self.speculative_used += 1
                    yield {"type": "start", "message_id": mid}
                    continue
                if not confirmed:
                    break
                yield ev
                if t == "done":
                    break
            if confirmed:
                return
            self._drop_spec(spec)
            cur["spec"], cur["t_ask"] = False, self._clock()
        body = {"identity": q.identity, "name": q.name, "text": q.text, "source": q.source,
                "message_id": q.message_id, "line_id": q.line_id}
        async for ev in self.api.ask(body):
            yield ev

    async def _confirm_spec(self, spec: dict, q: Question) -> int | None:
        sid = spec.get("spec_id")
        if not sid or spec["cancelled"]:
            return None
        res = await self.api.call("POST", f"/answers/spec/{sid}/confirm",
                                  {"identity": q.identity, "name": q.name, "text": q.text, "line_id": q.line_id})
        mid = (res or {}).get("message_id")
        return mid if isinstance(mid, int) else None

    # ── fillers (phase 3) ─────────────────────────────────────────────────
    async def _prepare_fillers(self) -> None:
        """Synthesise the fillers once, so they play the moment they are needed."""
        for kind, texts in self._phrases.items():
            for text in texts:
                try:
                    pcm, sr = await self._synth(text)
                    self._fillers.setdefault(kind, []).append((pcm, sr, text))
                except Exception as exc:  # noqa: BLE001 — no filler, no harm
                    log.info("ASSISTANT aid=%s filler %r not synthesised: %s", self.aid, text, exc)

    async def _ack_later(self, cur: dict) -> None:
        q = cur["question"]
        base = q.speech_end if q.speech_end is not None else q.at
        delay = base + ACK_AFTER_S - self._clock()
        if delay > 0:
            await asyncio.sleep(delay)
        self._filler(cur, "ack")

    def _filler(self, cur: dict, kind: str) -> None:
        """At most once per answer each, only before the answer speaks, and
        only for spoken questions (a typed one shows its progress in the chat)."""
        if (cur.get(kind) or cur["said"] or cur["interrupted"] or self._current is not cur
                or cur["question"].source != "voice"
                or cur["gen"] != self.speaker.gen or (kind == "ack" and cur.get("tool"))):
            return
        options = self._fillers.get(kind)
        if not options or not hasattr(self.speaker, "say_pcm"):
            return
        f = options[self._filler_turn.get(kind, 0) % len(options)]
        if self.speaker.say_pcm(cur["gen"], f[0], f[1], f[2]):
            cur[kind] = True
            self._filler_turn[kind] = self._filler_turn.get(kind, 0) + 1

    def _on_first_audio(self, clip, now: float) -> None:
        cur = self._current
        if cur is None or cur["first_audio"] is not None or clip.gen != cur["gen"] or getattr(clip, "filler", False):
            return
        cur["first_audio"] = now
        q = cur["question"]
        ms = int((now - q.at) * 1000)
        self.question_to_speech_ms.append(ms)
        del self.question_to_speech_ms[:-200]
        measures = {
            "first_audio_ms": self.speaker.first_audio_ms[-1] if self.speaker.first_audio_ms else None,
            "question_to_speech_ms": ms,
            "stt_ms": q.stt_ms,
            "ask_to_text_ms": int((cur["t_text"] - cur["t_ask"]) * 1000) if cur.get("t_text") is not None else None,
            "ack": bool(cur.get("ack")),
            "spec": bool(cur.get("spec")),
        }
        if q.speech_end is not None:
            measures["speech_end_to_speech_ms"] = int((now - q.speech_end) * 1000)
            self.speech_end_to_speech_ms.append(measures["speech_end_to_speech_ms"])
            del self.speech_end_to_speech_ms[:-200]
        log.info("ASSISTANT aid=%s first audio %s", self.aid, " ".join(f"{k}={v}" for k, v in measures.items()))
        self._spawn(self._speech_state(cur, "speaking", **measures))

    async def _speech_state(self, cur: dict, state: str, **measures) -> None:
        mid = cur.get("message_id")
        if not mid:
            return
        try:
            await self.api.call("POST", f"/answers/{mid}/speech", {"state": state, **{k: v for k, v in measures.items() if v is not None}})
        except SessionGone:
            pass

    async def _synth(self, text: str) -> tuple[np.ndarray, int]:
        tier2 = self.services.tier2
        if self.tts_engine != "kokoro" or tier2 is None:
            raise RuntimeError(f"tts engine {self.tts_engine!r} is not available")
        data, ctype = await tier2.tts(text, self.tts_voice, fmt="wav")
        if "wav" in ctype or data[:4] == b"RIFF":
            return wav_to_pcm(data)
        from ..audio_store import decode_audio

        pcm = decode_audio(data, 24000)
        return (np.clip(pcm, -1, 1) * 32767).astype(np.int16), 24000

    # ── hints ─────────────────────────────────────────────────────────────
    async def _context_loop(self) -> None:
        while not self.closed:
            try:
                ctx = await self.api.call("GET", "/context")
            except SessionGone:
                return
            if ctx:
                self.glossary = ctx.get("glossary") or self.glossary
                corr = ctx.get("correction") or {}
                self.correction = self.correction and bool(corr.get("enabled", True))
            await asyncio.sleep(CONTEXT_REFRESH_S)

    # ── self-correction (TRA-6..10) ───────────────────────────────────────
    async def _correct(self, line_id: int) -> None:
        self._correcting = True
        try:
            res = await self.api.call(
                "POST", f"/lines/{line_id}/proposals", {"participants": sorted(set(self.participants.values()))[:100]},
                timeout=45.0,
            )
            for p in (res or {}).get("proposals") or []:
                await self._verify_and_apply(p)
        except SessionGone:
            return
        except Exception:  # noqa: BLE001 — a missed correction is harmless
            log.exception("ASSISTANT aid=%s correction failed", self.aid)
        finally:
            self._correcting = False

    async def _verify_and_apply(self, p: dict) -> None:
        line = next((ln for ln in self._lines if ln["id"] == p.get("line_id")), None)
        tier2 = self.services.tier2
        if line is None or line.get("audio") is None or tier2 is None or not tier2.up:
            return  # cannot check against the audio: not applied
        changes = p.get("changes") or []
        bias = " ".join(c.get("to", "") for c in changes)
        prompt = build_tier2_prompt(f"{self.glossary}, {bias}", "")
        try:
            data = await asyncio.to_thread(encode_opus, line["audio"])
            res = await tier2.transcribe(data, prompt, timeout=20.0, language=self.services.language, priority="background")
        except (Tier2Busy, Tier2Error):
            return
        heard = wake.normalize(res.get("text") or "")
        if not supports(heard, changes):
            log.info("ASSISTANT aid=%s correction of line %s not confirmed by the audio", self.aid, line["id"])
            return
        try:
            ok = await self.api.call(
                "POST", f"/lines/{line['id']}/correction",
                {"text": p["text"], "changes": changes, "evidence": "audio"},
            )
        except SessionGone:
            return
        if ok:
            self.corrections += 1
            line["text"] = p["text"]


def supports(heard_norm: str, changes: list[dict]) -> bool:
    """The second, biased recognition pass heard every proposed word, and
    no longer the word it replaces (unless that word is part of the new)."""
    if not changes:
        return False
    padded = f" {heard_norm} "
    for c in changes:
        to, frm = wake.normalize(c.get("to", "")), wake.normalize(c.get("from", ""))
        if not to or f" {to} " not in padded:
            return False
        if frm and frm not in to and f" {frm} " in padded:
            return False
    return True


def _default_room():
    from livekit import rtc

    return rtc.Room()


def _room_options():
    try:
        from livekit import rtc

        return rtc.RoomOptions(auto_subscribe=False, connect_timeout=5.0)
    except Exception:  # noqa: BLE001
        return None
