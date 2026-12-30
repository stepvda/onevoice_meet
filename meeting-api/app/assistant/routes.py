"""HTTP surface of the Meet AI assistant (docs/AI_ASSISTANT.md §API).

Public, in the meeting (the caller's LiveKit room token, `X-Meet-Room-Token`):
  GET    /v1/assistant/jwks.json                      meeting-api's delegation-request key
  GET    /v1/rooms/{room}/assistant                   status (also before entry, reduced)
  POST   /v1/rooms/{room}/assistant/prepare           inviter: start an invite (+ SSO JWT)
  POST   /v1/rooms/{room}/assistant/activate          inviter: hand over the delegated token
  DELETE /v1/rooms/{room}/assistant                   inviter or host: remove it (Q-2)
  GET    /v1/rooms/{room}/assistant/files/{aid}/{kind}/{ref}?exp&sig[&fmt]
                                                      a card's file (signed URL, new tab)

Internal, meetpp-agent → meeting-api (HMAC, as Meet++), under /v1:
  GET    /internal/assistant/{aid}/context
  POST   /internal/assistant/{aid}/lines              a transcript line
  PATCH  /internal/assistant/{aid}/lines/{id}         its final recognition (tier 2)
  POST   /internal/assistant/{aid}/lines/{id}/proposals   correction proposals (local model)
  POST   /internal/assistant/{aid}/lines/{id}/correction  a fix the audio confirmed
  POST   /internal/assistant/{aid}/ask                a question → SSE of speakable text
  POST   /internal/assistant/{aid}/answers/{id}/speech    speaking / interrupted / done
  POST   /internal/assistant/{aid}/notice
  POST   /internal/assistant/{aid}/status             agent heartbeat / fatal error
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import time
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.assistant import ask, correction, notify, onevoice
from app.assistant import service as svc
from app.auth import AuthUser, optional_user
from app.config import settings
from app.db import get_db
from app.meetpp.auth import require_internal
from app.models import AssistantSession, ChatMessage, Meeting
from app.routes.chat import ChatPrincipal, chat_principal

log = logging.getLogger("app.assistant")

router = APIRouter()

FILE_URL_TTL_S = 12 * 3600


def _meeting(db: Session, room: str) -> Meeting:
    m = db.query(Meeting).filter_by(room_name=room).first()
    if m is None:
        raise HTTPException(status_code=404, detail="room not found")
    return m


def _principal(room: str, token: str | None) -> ChatPrincipal:
    return chat_principal(room, token)


# ─── public ───────────────────────────────────────────────────────────────


@router.get("/v1/rooms/{room}/assistant")
def assistant_status(
    room: str,
    db: Session = Depends(get_db),
    x_meet_room_token: Annotated[str | None, Header()] = None,
) -> dict:
    """Before entry (no room token) only whether the assistant is in the
    meeting and the notice to show (TRA-14); inside, the full state."""
    m = _meeting(db, room)
    st = svc.public_status(db, m)
    try:
        _principal(room, x_meet_room_token)
        inside = True
    except HTTPException:
        inside = False
    if not inside:
        s = st.get("session") or {}
        return {
            "enabled": st["enabled"],
            "active": st["active"],
            "notice": st["notice"] if st["active"] else None,
            # The id only lets the lobby mark the notice as seen for this
            # session (TRA-14); every assistant URL also needs a signature.
            "session": {"id": s.get("id"), "name": s.get("name"), "inviter_name": s.get("inviter_name")}
            if s
            else None,
        }
    return st


class PrepareOut(BaseModel):
    assistant_id: str
    dpop_jkt: str
    room: str
    meeting_title: str
    audience: str
    expires_in: int
    request: str


@router.get("/v1/assistant/jwks.json")
def assistant_request_jwks() -> dict:
    """The public key One Voice checks a delegation request against."""
    from app.assistant import request_key

    return request_key.jwks()


@router.post("/v1/rooms/{room}/assistant/prepare", response_model=PrepareOut)
def assistant_prepare(
    room: str,
    user: AuthUser | None = Depends(optional_user),
    db: Session = Depends(get_db),
    x_meet_room_token: Annotated[str | None, Header()] = None,
) -> dict:
    p = _principal(room, x_meet_room_token)
    m = _meeting(db, room)
    return svc.prepare(db, m, p.identity, p.name, user)


class ActivateIn(BaseModel):
    assistant_id: str = Field(min_length=10, max_length=40)
    # The delegated token One Voice minted for meeting-api's key. It is kept
    # in meeting-api's memory only, never stored, logged or sent on.
    access_token: str = Field(min_length=20, max_length=8000)


@router.post("/v1/rooms/{room}/assistant/activate")
async def assistant_activate(
    room: str,
    body: ActivateIn,
    db: Session = Depends(get_db),
    x_meet_room_token: Annotated[str | None, Header()] = None,
) -> dict:
    p = _principal(room, x_meet_room_token)
    m = _meeting(db, room)
    return await svc.activate(db, m, body.assistant_id, body.access_token, p.identity)


@router.delete("/v1/rooms/{room}/assistant")
async def assistant_remove(
    room: str,
    db: Session = Depends(get_db),
    x_meet_room_token: Annotated[str | None, Header()] = None,
) -> dict:
    p = _principal(room, x_meet_room_token)
    m = _meeting(db, room)
    return {"removed": await svc.remove(db, m, p.identity, p.name)}


# ─── card files (signed URLs; a new tab carries no room token) ────────────


_KINDS = {"document", "saved_doc", "image", "video", "poster", "draft", "data_file", "wiki"}


def _file_key() -> bytes:
    return hashlib.sha256(b"meet-assistant-file\n" + settings.jwt_secret_key.encode()).digest()


def _file_sig(room: str, aid: str, kind: str, ref: str, fmt: str, exp: int) -> str:
    msg = f"{room}\n{aid}\n{kind}\n{ref}\n{fmt}\n{exp}".encode()
    return hmac.new(_file_key(), msg, hashlib.sha256).hexdigest()[:40]


def file_url(room: str, aid: str, kind: str, ref: str, fmt: str = "", now: float | None = None) -> str:
    t = int(now if now is not None else time.time())
    exp = ((t + FILE_URL_TTL_S) // 3600 + 1) * 3600
    sig = _file_sig(room, aid, kind, ref, fmt, exp)
    q = f"exp={exp}&sig={sig}" + (f"&fmt={fmt}" if fmt else "")
    return f"/api/v1/rooms/{room}/assistant/files/{aid}/{kind}/{ref}?{q}"


def decorate_cards(meta: dict, room: str, aid: str | None) -> dict:
    """Signed links for an answer's cards (called by the chat serializer)."""
    if not aid or not isinstance(meta.get("cards"), list):
        return meta
    out = []
    for c in meta["cards"]:
        if not isinstance(c, dict):
            continue
        c = dict(c)
        t = c.get("type")
        ref = str(c.get("id") or c.get("slug") or "")
        if t == "document" and ref:
            c["url"] = file_url(room, aid, "document", f"{c.get('source', 'documents')}-{ref}")
        elif t == "saved_doc" and ref:
            c["url"] = file_url(room, aid, "saved_doc", ref)
        elif t == "image" and ref:
            c["url"] = file_url(room, aid, "image", ref)
        elif t == "video" and ref:
            c["url"] = file_url(room, aid, "video", ref)
            c["poster_url"] = file_url(room, aid, "poster", ref)
        elif t == "draft" and ref:
            c["docx_url"] = file_url(room, aid, "draft", ref, "docx")
            c["pdf_url"] = file_url(room, aid, "draft", ref, "pdf")
        elif t == "data_file" and ref:
            c["url"] = file_url(room, aid, "data_file", ref)
        elif t == "wiki" and ref:
            c["url"] = file_url(room, aid, "wiki", base64.urlsafe_b64encode(ref.encode()).decode().rstrip("="))
        out.append(c)
    meta["cards"] = out
    return meta


def _one_voice_path(kind: str, ref: str, fmt: str) -> str:
    if kind == "document":
        source, _, did = ref.partition("-")
        if not did.isdigit():
            raise HTTPException(status_code=404)
        return f"knowledge-base/{did}/download" if source == "kb" else f"documents/{did}/download"
    if kind == "saved_doc" and ref.isdigit():
        return f"documents/{ref}/download"
    if kind == "image":
        return f"chatbot/generated-images/{ref}/image"
    if kind == "video":
        return f"chatbot/generated-videos/{ref}/video"
    if kind == "poster":
        return f"chatbot/generated-videos/{ref}/poster"
    if kind == "draft":
        return f"chatbot/compose/drafts/{ref}/docx" if fmt == "docx" else f"chatbot/compose/drafts/{ref}/preview-html"
    if kind == "data_file" and ref.isdigit():
        return f"chatbot/collect/files/{ref}"
    raise HTTPException(status_code=404)


_PASS_HEADERS = ("content-type", "content-length", "content-disposition", "last-modified", "etag")


def _wiki_page(article: dict) -> str:
    from markdown_it import MarkdownIt

    md = MarkdownIt("commonmark", {"html": False, "linkify": False})
    title = html.escape(str(article.get("title") or "Wiki article"))
    body = md.render(str(article.get("body_md") or ""))
    return (
        "<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
        f"<meta name=viewport content='width=device-width,initial-scale=1'><title>{title}</title>"
        "<style>body{font:16px/1.6 system-ui,sans-serif;max-width:46rem;margin:2rem auto;padding:0 1rem;color:#1d1d1f}"
        "h1{font-size:1.8rem;line-height:1.25}img{max-width:100%}pre{white-space:pre-wrap}"
        "footer{margin-top:3rem;color:#6e6e73;font-size:.85rem}</style></head><body>"
        f"<h1>{title}</h1>{body}<footer>TI One Voice wiki, opened from a meeting by the AI assistant.</footer>"
        "</body></html>"
    )


@router.get("/v1/rooms/{room}/assistant/files/{aid}/{kind}/{ref}")
async def assistant_file(
    room: str,
    aid: str,
    kind: str,
    ref: str,
    exp: int = Query(...),
    sig: str = Query(..., max_length=80),
    fmt: str = Query("", max_length=8),
    db: Session = Depends(get_db),
):
    if kind not in _KINDS or len(ref) > 400:
        raise HTTPException(status_code=404)
    if exp < time.time() or not hmac.compare_digest(sig, _file_sig(room, aid, kind, ref, fmt, exp)):
        raise HTTPException(status_code=403, detail="link expired — reopen it from the chat")
    sess = db.get(AssistantSession, aid)
    if sess is None or sess.room_name != room:
        raise HTTPException(status_code=404)
    if sess.status not in ("active", "starting"):
        raise HTTPException(
            status_code=410,
            detail="This file came through the AI assistant, which has left the meeting; it can no longer be opened from here.",
        )
    nosniff = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}
    try:
        if kind == "wiki":
            pad = "=" * (-len(ref) % 4)
            slug = base64.urlsafe_b64decode(ref + pad).decode()
            article = await onevoice.request_json(aid, "GET", f"wiki/articles/{slug}", timeout=20.0)
            return HTMLResponse(
                _wiki_page(article or {}),
                headers={**nosniff, "Content-Security-Policy": "default-src 'none'; img-src https: data:; style-src 'unsafe-inline'"},
            )
        path = _one_voice_path(kind, ref, fmt)
        client, resp = await onevoice.open_download(aid, path)
    except onevoice.DelegationGone:
        raise HTTPException(status_code=410, detail="The AI assistant's connection to TI One Voice has ended.") from None
    except onevoice.OneVoiceError as exc:
        raise HTTPException(status_code=exc.status if exc.status in (404, 409, 410) else 502, detail="not available") from None
    if resp.status_code >= 400:
        status = resp.status_code
        await resp.aclose()
        await client.aclose()
        raise HTTPException(status_code=status if status in (404, 409, 410) else 502, detail="not available")
    headers = {k: v for k, v in resp.headers.items() if k.lower() in _PASS_HEADERS}
    ctype = headers.get("content-type", "")
    # Opened in a new tab: show what a browser shows safely, download the rest.
    if not any(ctype.startswith(t) for t in ("application/pdf", "image/", "video/", "audio/", "text/plain")):
        disp = headers.get("content-disposition", "")
        if not disp.startswith("attachment"):
            headers["content-disposition"] = "attachment" + (disp[disp.find(";"):] if ";" in disp else "")
    if ctype.startswith("text/html"):
        headers["content-type"] = "application/octet-stream"
    headers.update(nosniff)
    headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; media-src 'self'; style-src 'unsafe-inline'"

    async def body():
        try:
            async for chunk in resp.aiter_bytes(65536):
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(body(), status_code=200, headers=headers)


# ─── internal (meetpp-agent) ──────────────────────────────────────────────


internal = APIRouter(prefix="/v1/internal/assistant", dependencies=[Depends(require_internal)])


def _live(db: Session, aid: str) -> AssistantSession:
    sess = db.get(AssistantSession, aid)
    if sess is None or sess.status not in ("starting", "active"):
        raise HTTPException(status_code=410, detail="assistant session is not live")
    return sess


@internal.get("/{aid}/context")
async def internal_context(aid: str, db: Session = Depends(get_db)) -> dict:
    sess = _live(db, aid)
    m = db.get(Meeting, sess.meeting_id)
    names = await ask._participant_names(sess.room_name)
    words = correction.hints(db, sess, names)
    ok, why = correction.available()
    return {
        "assistant_id": aid,
        "meeting_title": m.display_title if m else "",
        "participants": names,
        "hints": words,
        "glossary": correction.hint_prompt(words),
        "wake_name": settings.assistant_wake_name,
        "inviter_identity": sess.inviter_identity,
        "tts": {"engine": settings.assistant_tts_engine, "voice": settings.assistant_tts_voice},
        "correction": {"enabled": ok, "why": why},
    }


class LineIn(BaseModel):
    identity: str = Field(min_length=1, max_length=200)
    name: str = Field(default="", max_length=200)
    text: str = Field(min_length=1, max_length=4000)
    t_start: float | None = None
    t_end: float | None = None
    lang: str | None = Field(default=None, max_length=12)
    stt: str | None = Field(default=None, max_length=40)
    utt_id: str | None = Field(default=None, max_length=60)
    # Wall-clock time the speech started (epoch seconds), for the line's time.
    at: float | None = None


@internal.post("/{aid}/lines")
def internal_line(aid: str, body: LineIn, db: Session = Depends(get_db)) -> dict:
    sess = _live(db, aid)
    sent = datetime.fromtimestamp(body.at, tz=timezone.utc) if body.at else None
    row = svc.add_row(
        db,
        sess,
        kind="transcript",
        text=body.text.strip(),
        sender_identity=body.identity,
        sender_name=body.name or body.identity,
        meta={k: v for k, v in {"t0": body.t_start, "t1": body.t_end, "lang": body.lang, "stt": body.stt, "utt": body.utt_id}.items() if v is not None},
        sent_at=sent,
    )
    return {"id": row.id}


class LinePatch(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    stt: str | None = Field(default=None, max_length=40)
    lang: str | None = Field(default=None, max_length=12)


@internal.patch("/{aid}/lines/{line_id}")
def internal_line_patch(aid: str, line_id: int, body: LinePatch, db: Session = Depends(get_db)) -> dict:
    """The final recognition of the same audio replacing the near-live one.
    Not a correction (no mark): a line that was already corrected keeps its
    text."""
    sess = _live(db, aid)
    row = db.get(ChatMessage, line_id)
    if row is None or row.assistant_session_id != aid or row.kind != "transcript":
        raise HTTPException(status_code=404)
    meta = json.loads(row.meta_json or "{}")
    if meta.get("corrected"):
        return {"id": row.id, "kept": True}
    row.message = body.text.strip()
    if body.stt:
        meta["stt"] = body.stt
    if body.lang:
        meta["lang"] = body.lang
    row.meta_json = json.dumps(meta, separators=(",", ":"))
    row.updated_at = svc.utcnow()
    db.commit()
    notify.chat_changed(sess.room_name)
    return {"id": row.id}


class ProposalsIn(BaseModel):
    participants: list[str] = Field(default_factory=list, max_length=200)


@internal.post("/{aid}/lines/{line_id}/proposals")
async def internal_proposals(aid: str, line_id: int, body: ProposalsIn, db: Session = Depends(get_db)) -> dict:
    _live(db, aid)
    return await correction.propose(db, aid, line_id, body.participants or None)


class CorrectionIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    changes: list[dict] = Field(default_factory=list, max_length=8)
    evidence: str | None = Field(default=None, max_length=40)


@internal.post("/{aid}/lines/{line_id}/correction")
def internal_correction(aid: str, line_id: int, body: CorrectionIn, db: Session = Depends(get_db)) -> dict:
    _live(db, aid)
    res = correction.apply(db, aid, line_id, body.text, body.changes, body.evidence)
    if res is None:
        raise HTTPException(status_code=422, detail="not a recognition fix")
    return res


class AskIn(BaseModel):
    identity: str = Field(min_length=1, max_length=200)
    name: str = Field(default="", max_length=200)
    text: str = Field(min_length=1, max_length=8000)
    source: str = Field(default="voice", pattern="^(voice|chat)$")
    message_id: int | None = None
    # The transcript line the spoken question came from.
    line_id: int | None = None
    # Started at a pause, before the question is known to be over: no chat
    # balloon, and the agent must confirm or cancel it (ask.confirm_spec).
    speculative: bool = False


@internal.post("/{aid}/ask")
async def internal_ask(aid: str, body: AskIn, db: Session = Depends(get_db)):
    """Start the answer (it runs to its end whatever happens to this
    request) and stream its speakable text to the agent:
    data: {"type":"start","message_id":…,"spec_id":…} / {"type":"text","text":…} /
    {"type":"progress","label":…} / {"type":"done","message_id":…,"status":…}"""
    _live(db, aid)
    q = body.model_dump(exclude={"speculative"})
    try:
        run = ask.start_answer(aid, q, speculative=body.speculative)
    except LookupError:
        raise HTTPException(status_code=410, detail="assistant session is not live") from None

    async def events():
        yield f"data: {json.dumps({'type': 'start', 'message_id': run.row_id, 'spec_id': run.spec_id})}\n\n"
        async for ev in ask.speech_events(run):
            yield f"data: {json.dumps(ev)}\n\n"

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    )


class ConfirmIn(BaseModel):
    identity: str = Field(min_length=1, max_length=200)
    name: str = Field(default="", max_length=200)
    text: str = Field(min_length=1, max_length=8000)
    line_id: int | None = None


@internal.post("/{aid}/answers/spec/{spec_id}/confirm")
def internal_spec_confirm(aid: str, spec_id: str, body: ConfirmIn, db: Session = Depends(get_db)) -> dict:
    """The question ended as the speculative answer guessed: keep it. 404 when
    it expired or was cancelled — the agent then asks again."""
    _live(db, aid)
    run = ask.confirm_spec(aid, spec_id, body.model_dump())
    if run is None:
        raise HTTPException(status_code=404, detail="no such speculative answer")
    return {"message_id": run.row_id, "status": run.status}


@internal.post("/{aid}/answers/spec/{spec_id}/cancel")
def internal_spec_cancel(aid: str, spec_id: str) -> dict:
    return {"cancelled": ask.cancel_spec(aid, spec_id)}


class SpeechIn(BaseModel):
    state: str = Field(pattern="^(speaking|interrupted|done|skipped|unavailable)$")
    first_audio_ms: int | None = None
    question_to_speech_ms: int | None = None
    # Phase 0 timing from the agent (docs/AI_ASSISTANT_LATENCY.md):
    # end of the question's speech → first answer audio, recognition time,
    # ask → first text, whether an acknowledgement played, whether the
    # answer was started speculatively.
    speech_end_to_speech_ms: int | None = None
    stt_ms: int | None = None
    ask_to_text_ms: int | None = None
    ack: bool | None = None
    spec: bool | None = None


@internal.post("/{aid}/answers/{message_id}/speech")
def internal_speech(aid: str, message_id: int, body: SpeechIn, db: Session = Depends(get_db)) -> dict:
    sess = db.get(AssistantSession, aid)
    if sess is None:
        raise HTTPException(status_code=404)
    row = db.get(ChatMessage, message_id)
    if row is None or row.assistant_session_id != aid:
        raise HTTPException(status_code=404)
    ask.speech_state(message_id, sess.room_name, body.state)
    if body.first_audio_ms is not None or body.question_to_speech_ms is not None:
        # ANS-3 measurements, in the log (docs/AI_ASSISTANT.md §Latency).
        log.info(
            "ASSISTANT latency id=%s answer=%d first_audio_ms=%s question_to_speech_ms=%s "
            "speech_end_to_speech_ms=%s stt_ms=%s ask_to_text_ms=%s ack=%s spec=%s",
            aid, message_id, body.first_audio_ms, body.question_to_speech_ms, body.speech_end_to_speech_ms,
            body.stt_ms, body.ask_to_text_ms, body.ack, body.spec,
        )
    return {"ok": True}


class NoticeIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    level: str = Field(default="info", pattern="^(info|error|warning)$")


@internal.post("/{aid}/notice")
def internal_notice(aid: str, body: NoticeIn, db: Session = Depends(get_db)) -> dict:
    sess = _live(db, aid)
    row = svc.notice(db, sess, body.text, level=body.level)
    return {"id": row.id}


class StatusIn(BaseModel):
    state: str = Field(pattern="^(running|degraded|failed)$")
    error: str | None = Field(default=None, max_length=300)


@internal.post("/{aid}/status")
async def internal_status(aid: str, body: StatusIn, db: Session = Depends(get_db)) -> JSONResponse:
    sess = db.get(AssistantSession, aid)
    if sess is None:
        raise HTTPException(status_code=404)
    if body.error:
        sess.last_error = body.error[:300]
        db.commit()
    if body.state == "failed" and sess.status in ("starting", "active"):
        await svc.stop(aid, "agent_failed")
    return JSONResponse({"status": sess.status})
