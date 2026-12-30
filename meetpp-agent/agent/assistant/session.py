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
  utterance; then, for FOLLOW_UP_S, the same person without the name as long
  as nobody else talks (cross-talk closes the window). Typed questions come
  from meeting-api.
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
from . import wake
from .speech import SentenceChunker, Speaker, wav_to_pcm

log = logging.getLogger("meetpp.assistant")

FOLLOW_UP_S = 10.0
# Said to it, but not a question: nothing to answer.
NOT_A_QUESTION = {
    "stop", "stop talking", "stop it", "be quiet", "quiet", "shut up", "enough", "thanks", "thank you",
    "thank you very much", "ok", "okay", "ok thanks", "okay thanks", "never mind", "nevermind", "cancel",
    "that's all", "that is all", "got it", "great", "perfect", "fine", "no", "yes", "sorry",
}
TIER2_BUDGET_S = 4.0
AUDIO_KEEP_S = 180.0
CONTEXT_REFRESH_S = 60.0
BARGE_POLL_S = 0.03
STATUS_HEARTBEAT_S = 30.0
ASK_TIMEOUT_S = 900.0
RECONNECT_BACKOFF_S = (1.0, 2.0, 5.0, 10.0, 20.0)
IGNORED_PREFIXES = ("ai-assistant-", "meetpp-", "composite-", "egress-", "EG_", "viewer-", "playback", "recorder")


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
        self._follow: dict | None = None  # {"identity", "until"}
        self._last_human: tuple[str, float] | None = None
        self._line_order: asyncio.Lock = asyncio.Lock()
        self._lines: deque[dict] = deque(maxlen=400)  # {"id", "identity", "text", "t_end", "audio", "at"}
        self._transcript = ""
        self._correcting = False
        # metrics
        self.lines_posted = 0
        self.answers = 0
        self.interruptions = 0
        self.echo_dropped = 0
        self.corrections = 0
        self.question_to_speech_ms: list[int] = []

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
        log.info("ASSISTANT join aid=%s room=%s identity=%s tts=%s/%s", self.aid, self.room_name, self.identity, self.tts_engine, self.tts_voice)

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.speaker.interrupt()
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
        )
        self.consumers[pub.sid] = c
        c.start()

    def _stop_consumer(self, track_sid: str) -> None:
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
        # LIS-6: the person who interrupted may go on without the name.
        if by:
            self._follow = {"identity": by, "until": self._clock() + FOLLOW_UP_S}
        log.info("ASSISTANT aid=%s interrupted by %s", self.aid, by)

    # ── utterances → recognition → line ───────────────────────────────────
    def _on_utterance(self, c: TrackConsumer, utt, t_start: float, t_end: float) -> None:
        if self.closed:
            return
        uid = uuid.uuid4().hex
        self._spawn(self._recognise(c.identity, c.name, utt.audio, t_start, t_end, uid, self._clock()))

    async def _recognise(self, identity: str, name: str, audio: np.ndarray, t_start: float, t_end: float, uid: str, done_at: float) -> None:
        text, stt = await self._transcribe(identity, name, audio, t_start, t_end, uid)
        if not text:
            return
        if blocklist_match(text):
            return
        if wake.is_echo(text, self.speaker.recent_texts()):
            self.echo_dropped += 1
            return
        async with self._line_order:
            try:
                res = await self.api.call(
                    "POST", "/lines",
                    {"identity": identity, "name": name, "text": text, "t_start": t_start, "t_end": t_end,
                     "stt": stt, "utt_id": uid, "lang": self.services.language, "at": t_start},
                )
            except SessionGone:
                return
        line_id = (res or {}).get("id")
        self.lines_posted += 1
        self._transcript = tail_text(f"{self._transcript} {text}", 1000)
        if line_id:
            self._lines.append({"id": line_id, "identity": identity, "text": text, "t_end": t_end,
                                "audio": audio, "at": self._clock()})
            self._prune_audio()
        self._consider(identity, name, text, line_id, done_at)
        if line_id and self.correction and not self._correcting:
            self._spawn(self._correct(line_id))

    async def _transcribe(self, identity, name, audio, t_start, t_end, uid) -> tuple[str, str]:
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
        if worker is None:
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

    # ── being addressed ───────────────────────────────────────────────────
    def _consider(self, identity: str, name: str, text: str, line_id: int | None, done_at: float) -> None:
        now = self._clock()
        m = wake.match_wake_name(text, self.wake_name)
        if m.matched:
            q = wake.strip_wake_name(text, m)
            self._last_human = (identity, now)
            if self.speaker.busy:
                self.interrupt(identity)  # asked again by name: the new question wins
            if not q or len(wake.tokens(q)) == 0:
                self._follow = {"identity": identity, "until": now + FOLLOW_UP_S}
                self._spawn(self._say_short("Yes?"))
                return
            if " ".join(wake.tokens(q)) in NOT_A_QUESTION:
                self._follow = None
                return
            self._follow = None
            self._questions.put_nowait(Question(identity, name, q, "voice", line_id=line_id, at=done_at))
            return
        f = self._follow
        last = self._last_human
        self._last_human = (identity, now)
        if f is None or now > f["until"]:
            return
        if identity != f["identity"]:
            # LIS-6: somebody else talks — cross-talk, not a follow-up.
            self._follow = None
            return
        if last is not None and last[0] != identity and last[1] > f["until"] - FOLLOW_UP_S:
            self._follow = None
            return
        self._follow = None
        if " ".join(wake.tokens(text)) in NOT_A_QUESTION:
            return
        self._questions.put_nowait(Question(identity, name, text, "voice", line_id=line_id, at=done_at))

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
        cur = {"message_id": None, "question": q, "first_audio": None, "interrupted": False, "gen": gen}
        self._current = cur
        self.answers += 1
        body = {"identity": q.identity, "name": q.name, "text": q.text, "source": q.source,
                "message_id": q.message_id, "line_id": q.line_id}
        try:
            async for ev in self.api.ask(body):
                t = ev.get("type")
                if t == "start":
                    cur["message_id"] = ev.get("message_id")
                elif t == "text" and not cur["interrupted"] and gen == self.speaker.gen:
                    for piece in chunker.push(" " + ev.get("text", "")):
                        self.speaker.say(gen, piece, cur["message_id"])
                elif t == "done":
                    break
                if cur["interrupted"] or gen != self.speaker.gen:
                    break  # meeting-api finishes the answer in the chat on its own
            if not cur["interrupted"] and gen == self.speaker.gen:
                rest = chunker.flush()
                if rest:
                    self.speaker.say(gen, rest, cur["message_id"])
                await self.speaker.wait_idle(timeout=600.0)
                if not cur["interrupted"] and cur["message_id"]:
                    await self._speech_state(cur, "done" if cur["first_audio"] else "unavailable")
        finally:
            if self._current is cur:
                self._current = None
            if not cur["interrupted"]:
                # LIS-6: the asker may follow up without the name.
                self._follow = {"identity": q.identity, "until": self._clock() + FOLLOW_UP_S}
                self._last_human = None

    def _on_first_audio(self, clip, now: float) -> None:
        cur = self._current
        if cur is None or cur["first_audio"] is not None or clip.gen != cur["gen"]:
            return
        cur["first_audio"] = now
        q = cur["question"]
        ms = int((now - q.at) * 1000)
        self.question_to_speech_ms.append(ms)
        del self.question_to_speech_ms[:-200]
        self._spawn(self._speech_state(cur, "speaking", first_audio_ms=self.speaker.first_audio_ms[-1] if self.speaker.first_audio_ms else None, question_to_speech_ms=ms))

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
