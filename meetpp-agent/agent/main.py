"""meetpp-agent HTTP API (contract §6.1). Docker-internal, no auth.

  POST   /sessions                 start a session (joins the room)
  PATCH  /sessions/{sid}           accepted_identities / paused / glossary
  POST   /sessions/{sid}/finalize  stop capture, drain, tier-2 final pass
  DELETE /sessions/{sid}           leave the room (no final pass)
  POST   /tts                      announcement clip via tier 2 (cached)
  GET    /health

  The AI assistant (docs/AI_ASSISTANT.md), a visible participant:
  POST   /assistant/sessions                 join the room as the assistant
  POST   /assistant/sessions/{aid}/questions a typed question from the chat
  POST   /assistant/sessions/{aid}/stop-speaking
  DELETE /assistant/sessions/{aid}           leave the room
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import FastAPI, HTTPException, Path
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from . import config
from .metrics import r
from .poster import InternalApi
from .session import AgentSession, Services
from .stt import STTEngine
from .tier2 import Tier2Client
from .tts import DEFAULT_VOICE, TTSCache, TTSUnavailable
from .vad import load_vad
from .worker import STTWorker
from .assistant.session import AssistantServices, AssistantSession

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("meetpp.agent")

# meeting-api session ids are ULIDs (Crockford base32). The id names a
# directory under MEETPP_DATA_DIR and goes into signed meeting-api URLs, so
# nothing else (e.g. "../..") is accepted.
SESSION_ID_RE = r"^[0-9A-HJKMNP-TV-Z]{26}$"
START_TIMEOUT_S = 20.0
REAP_INTERVAL_S = 30.0


class State:
    services: Services | None = None
    engine: STTEngine | None = None
    worker: STTWorker | None = None
    http: httpx.AsyncClient | None = None
    tts: TTSCache | None = None
    sessions: dict[str, AgentSession] = {}
    assistants: dict[str, AssistantSession] = {}
    tier2: Tier2Client | None = None
    closing: set[asyncio.Task] = set()
    load_task: asyncio.Task | None = None
    reap_task: asyncio.Task | None = None


state = State()


@asynccontextmanager
async def lifespan(app: FastAPI):
    loop = asyncio.get_running_loop()
    vad = load_vad(config.SILERO_VAD_MODEL)
    engine = STTEngine()
    worker = STTWorker(engine, dispatch=loop.call_soon_threadsafe)
    worker.start()
    # Model loading is slow and blocking: keep it off the event loop.
    state.load_task = asyncio.create_task(asyncio.to_thread(engine.load))
    http = httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), limits=httpx.Limits(max_connections=20))
    tier2 = None
    if config.SPEECH_URL:
        tier2 = Tier2Client(config.SPEECH_URL, config.SPEECH_SECRET, http)
        tier2.start()
    if not config.INTERNAL_SECRET:
        log.error("MEETPP_INTERNAL_SECRET is not set: meeting-api will reject every post")
    state.engine, state.worker, state.http = engine, worker, http
    state.services = Services(
        api=InternalApi(http, config.MEETING_API_URL, config.INTERNAL_SECRET),
        worker=worker,
        vad=vad,
        tier2=tier2,
        data_dir=config.DATA_DIR,
    )
    state.tts = TTSCache(config.DATA_DIR, tier2)
    state.tier2 = tier2
    log.info(
        "meetpp-agent up: stt=%s/%s threads=%d vad=%s tier2=%s data_dir=%s",
        engine.primary,
        engine.degrade,
        engine.threads,
        vad.kind,
        config.SPEECH_URL or "off",
        config.DATA_DIR,
    )
    state.reap_task = asyncio.create_task(_reap_loop())
    try:
        yield
    finally:
        state.reap_task.cancel()
        for a in list(state.assistants.values()):
            try:
                await asyncio.wait_for(a.close(), 10)
            except Exception:  # noqa: BLE001
                pass
        for s in list(state.sessions.values()):
            try:
                await asyncio.wait_for(s.close(), 30)
            except Exception:  # noqa: BLE001
                pass
        if tier2 is not None:
            await tier2.stop()
        worker.stop()
        await http.aclose()


app = FastAPI(title="meetpp-agent", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


class StartBody(BaseModel):
    session_id: str = Field(pattern=SESSION_ID_RE)
    room: str
    ws_url: str
    token: str
    language: str = "en"
    glossary: str = ""
    accepted_identities: list[str] = Field(default_factory=list)
    paused: bool = False


class PatchBody(BaseModel):
    accepted_identities: list[str] | None = None
    paused: bool | None = None
    glossary: str | None = None


class TtsBody(BaseModel):
    text: str
    voice: str = DEFAULT_VOICE


SessionId = Annotated[str, Path(pattern=SESSION_ID_RE)]


def _get(sid: str) -> AgentSession:
    s = state.sessions.get(sid)
    if s is None:
        raise HTTPException(status_code=404, detail="session not found")
    return s


def _close_in_background(s: AgentSession) -> None:
    s.mark_closing()  # before the 204: meeting-api removes <sid>/ right after it
    task = asyncio.create_task(s.close())
    state.closing.add(task)
    task.add_done_callback(state.closing.discard)


def reap_sessions() -> list[str]:
    """Retire sessions no DELETE will come for (gave up, or stopped long ago)."""
    retired = []
    for sid, s in list(state.sessions.items()):
        why = s.retire_reason()
        if why:
            log.warning("MEETPP_SESSION sid=%s retired without DELETE: %s", sid, why)
            state.sessions.pop(sid, None)
            _close_in_background(s)
            retired.append(sid)
    return retired


async def _reap_loop() -> None:
    while True:
        await asyncio.sleep(REAP_INTERVAL_S)
        try:
            reap_sessions()
        except Exception:  # noqa: BLE001
            log.exception("MEETPP_SESSION reaper failed")


@app.post("/sessions", status_code=201)
async def start_session(body: StartBody) -> dict:
    if body.session_id in state.sessions:
        raise HTTPException(status_code=409, detail="session already exists")
    if body.language and body.language != config.LANGUAGE:
        log.warning("session %s asked for language=%s; Release 1.1 is English only", body.session_id, body.language)
    session = AgentSession(
        body.session_id,
        body.room,
        body.ws_url,
        body.token,
        services=state.services,
        glossary=body.glossary,
        accepted=body.accepted_identities,
        paused=body.paused,
    )
    state.sessions[body.session_id] = session  # reserve against a concurrent duplicate
    try:
        # Safe to time out: the session never cancels a pending Room.connect.
        await asyncio.wait_for(session.start(), START_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        state.sessions.pop(body.session_id, None)
        log.exception("MEETPP_SESSION sid=%s start failed", body.session_id)
        try:
            await session.close()
        except Exception:  # noqa: BLE001
            pass
        raise HTTPException(status_code=502, detail=f"could not join room: {exc}") from exc
    return {"ok": True, "session_id": body.session_id}


@app.patch("/sessions/{sid}")
async def patch_session(sid: SessionId, body: PatchBody) -> dict:
    s = _get(sid)
    if body.glossary is not None:
        s.set_glossary(body.glossary)
    if body.paused is not None:
        s.set_paused(body.paused)
    if body.accepted_identities is not None:
        s.set_accepted(body.accepted_identities)
    return {"ok": True}


@app.post("/sessions/{sid}/finalize", status_code=202)
async def finalize_session(sid: SessionId) -> dict:
    s = _get(sid)
    return {"ok": True, "final_pass": s.finalize()}


@app.delete("/sessions/{sid}", status_code=204, response_class=Response)
async def delete_session(sid: SessionId) -> Response:
    s = state.sessions.pop(sid, None)
    if s is not None:
        _close_in_background(s)
    return Response(status_code=204)


@app.post("/tts")
async def tts(body: TtsBody):
    if not body.text.strip():
        raise HTTPException(status_code=422, detail="empty text")
    try:
        return await state.tts.get(body.text, body.voice or DEFAULT_VOICE)
    except TTSUnavailable as exc:
        return JSONResponse(status_code=503, content={"detail": f"tts unavailable: {exc}"})


# ─── AI assistant ──────────────────────────────────────────────────────────

ASSISTANT_ID_RE = SESSION_ID_RE
AssistantId = Annotated[str, Path(pattern=ASSISTANT_ID_RE)]


class AssistantTts(BaseModel):
    engine: str = "kokoro"
    voice: str = DEFAULT_VOICE


class AssistantStart(BaseModel):
    assistant_id: str = Field(pattern=ASSISTANT_ID_RE)
    room: str
    ws_url: str
    token: str
    identity: str = Field(pattern=r"^ai-assistant-[0-9a-z]{26}$")
    display_name: str = "AI assistant"
    wake_name: str = "Chatbot"
    inviter_identity: str = ""
    meeting_title: str = ""
    tts: AssistantTts = Field(default_factory=AssistantTts)
    correction: bool = True


class AssistantQuestion(BaseModel):
    message_id: int | None = None
    identity: str = ""
    name: str = ""
    text: str = Field(min_length=1, max_length=8000)


_turn_detector: list = []  # loaded once, at the first assistant (Smart Turn, ~9 MB)


async def _smart_turn():
    if not _turn_detector:
        from .assistant import turn as turn_mod

        _turn_detector.append(await asyncio.to_thread(turn_mod.load))
    return _turn_detector[0]


def _assistant_services(turn=None) -> AssistantServices:
    services = state.services
    return AssistantServices(
        http=state.http,
        worker=state.worker,
        vad=services.vad,
        tier2=state.tier2,
        offload=services.offload,
        turn=turn,
    )


@app.post("/assistant/sessions", status_code=201)
async def start_assistant(body: AssistantStart) -> dict:
    """One assistant per meeting (Q-3): a second start for the same id is a
    no-op (meeting-api's restart after a lost session sends a new one)."""
    existing = state.assistants.get(body.assistant_id)
    if existing is not None and not existing.closed and existing.failed is None:
        return {"ok": True, "assistant_id": body.assistant_id, "existing": True}
    for other in [a for a in state.assistants.values() if a.room_name == body.room and a.aid != body.assistant_id]:
        state.assistants.pop(other.aid, None)
        await other.close()
    a = AssistantSession(
        body.assistant_id,
        room=body.room,
        ws_url=body.ws_url,
        token=body.token,
        identity=body.identity,
        display_name=body.display_name,
        wake_name=body.wake_name,
        inviter_identity=body.inviter_identity,
        services=_assistant_services(await _smart_turn()),
        tts_engine=body.tts.engine,
        tts_voice=body.tts.voice,
        correction=body.correction,
        meeting_title=body.meeting_title,
    )
    state.assistants[body.assistant_id] = a
    try:
        await asyncio.wait_for(a.start(), START_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        state.assistants.pop(body.assistant_id, None)
        log.exception("ASSISTANT aid=%s start failed", body.assistant_id)
        try:
            await a.close()
        except Exception:  # noqa: BLE001
            pass
        raise HTTPException(status_code=502, detail=f"could not join room: {exc}") from exc
    return {"ok": True, "assistant_id": body.assistant_id}


def _assistant(aid: str) -> AssistantSession:
    a = state.assistants.get(aid)
    if a is None or a.closed:
        raise HTTPException(status_code=404, detail="assistant not found")
    return a


@app.post("/assistant/sessions/{aid}/questions", status_code=202)
async def assistant_question(aid: AssistantId, body: AssistantQuestion) -> dict:
    _assistant(aid).typed_question(body.model_dump())
    return {"ok": True}


@app.post("/assistant/sessions/{aid}/stop-speaking")
async def assistant_stop_speaking(aid: AssistantId) -> dict:
    _assistant(aid).interrupt(None)
    return {"ok": True}


@app.delete("/assistant/sessions/{aid}", status_code=204, response_class=Response)
async def stop_assistant(aid: AssistantId) -> Response:
    a = state.assistants.pop(aid, None)
    if a is not None:
        task = asyncio.create_task(a.close())
        state.closing.add(task)
        task.add_done_callback(state.closing.discard)
    return Response(status_code=204)


@app.get("/health")
async def health() -> dict:
    engine, worker, services = state.engine, state.worker, state.services
    tier2 = services.tier2 if services else None
    return {
        "ok": bool(engine and engine.ready.is_set()),
        "sessions": [s.health() for s in state.sessions.values()],
        "model": engine.model_for(worker.degraded) if engine and worker else config.STT_MODEL,
        "models_loaded": engine.loaded if engine else [],
        "model_error": engine.load_error if engine else None,
        "degraded": bool(worker and worker.degraded),
        "vad": services.vad.kind if services else "energy",
        "rtf_p50": r(services.rtf.percentile(50)) if services else None,
        "backlog_s": round(worker.backlog_s(), 1) if worker else 0.0,
        "tier2": "off" if tier2 is None else tier2.state,
        "assistant_sessions": [a.health() for a in state.assistants.values() if not a.closed and a.failed is None],
    }
