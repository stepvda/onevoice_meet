"""
Persistent meeting chat — modeled on one.witysk.org's DM (Messages) feature.

Supports markdown content, replies, image attachments, and per-message
reactions. Real-time fan-out: after a write the writer sends a small
"refetch" signal over LiveKit's data channel (the SPA for its own writes,
meeting-api for server-side writes such as the AI assistant's transcript
lines) and readers pull the changes (`GET .../chat/sync`). The DB is the
single source of truth.

Auth model (SEC-3, docs/AI_ASSISTANT.md):
- Every in-meeting read and write needs the caller's LiveKit room token for
  THIS room (`X-Meet-Room-Token`, the token they joined with). The sender's
  identity and name come from that token, never from the request body, so
  nobody can read a room's chat by knowing its name, or post as somebody
  else. Public-page viewers and recorders (read-only tokens) get nothing.
- Attachment files are fetched by `<img src>` / links, which cannot carry a
  header: the history hands out short-lived signed URLs instead.
- The post-meeting transcript view (`GET /v1/meetings/{id}/chat`) is
  owner-only and goes through the JWT path.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.auth import RequireUser
from app.config import settings
from app.db import get_db
from app.models import ChatMessage, ChatReaction, Meeting, WhiteboardShape, WhiteboardStroke
from app.routes.meetings import is_moderator

router = APIRouter(prefix="/v1")

_HISTORY_LIMIT = 1000

# Match onevoice's allowed image types for DM attachments.
_ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

# The 8 reaction emojis the SPA can submit. Reject anything else so we
# don't get arbitrary unicode in the DB.
ALLOWED_REACTIONS = {"😊", "👍", "😂", "😢", "😠", "🤓", "❤️", "👎"}

# Lightweight identity sanity — keep this lenient; LiveKit identities are
# arbitrary strings ("user-123", anonymous "u-7af2…", etc.).
_IDENTITY_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,200}$")

# Signed attachment URLs: valid for at least ATTACH_URL_TTL_S, rounded up to
# the hour so a URL stays the same (and browser-cacheable) for an hour.
ATTACH_URL_TTL_S = 12 * 3600


def _meeting_for_room(room_name: str, db: Session, *, must_be_active: bool) -> Meeting:
    m = db.query(Meeting).filter_by(room_name=room_name).first()
    if not m:
        raise HTTPException(status_code=404, detail="room not found")
    if must_be_active and not m.is_active:
        raise HTTPException(status_code=403, detail="meeting closed")
    return m


def _validate_identity(identity: str) -> None:
    if not _IDENTITY_RE.match(identity):
        raise HTTPException(status_code=400, detail="invalid identity")


# ─── Room-token principal (SEC-3) ──────────────────────────────────────


class ChatPrincipal(BaseModel):
    identity: str
    name: str


# A room token is minted for 6 h (livekit_client.mint_participant_token) and
# LiveKit renews the connection's own copy, not the one the page holds. A
# meeting can run longer, so chat accepts the token up to CHAT_TOKEN_GRACE past
# its expiry; signature, room and identity are still checked. (Before SEC-3
# chat needed no token at all: a long meeting must keep its chat, A-10.)
CHAT_TOKEN_GRACE = timedelta(hours=18)
_chat_verifiers: dict[tuple[str, str], object] = {}


def _chat_verifier():
    from livekit import api as lk_api

    key = (settings.livekit_api_key, settings.livekit_api_secret)
    v = _chat_verifiers.get(key)
    if v is None:
        v = _chat_verifiers[key] = lk_api.TokenVerifier(*key, leeway=CHAT_TOKEN_GRACE)
    return v


def chat_principal(room_name: str, token: str | None) -> ChatPrincipal:
    """The participant behind `X-Meet-Room-Token`, for `room_name` only."""
    from app.meetpp.auth import principal_from_claims

    if not token:
        raise HTTPException(status_code=401, detail="missing X-Meet-Room-Token")
    try:
        claims = _chat_verifier().verify(token)
    except Exception as exc:  # noqa: BLE001 — jose raises several types
        raise HTTPException(status_code=401, detail=f"invalid room token: {exc}") from exc
    principal = principal_from_claims(claims, room_name)
    if principal.read_only:
        raise HTTPException(status_code=403, detail="read-only token")
    _validate_identity(principal.identity)
    return ChatPrincipal(identity=principal.identity, name=(principal.name or principal.identity)[:200])


def require_chat_principal(
    room_name: str,
    x_meet_room_token: Annotated[str | None, Header()] = None,
) -> ChatPrincipal:
    return chat_principal(room_name, x_meet_room_token)


RequireChatPrincipal = Annotated[ChatPrincipal, Depends(require_chat_principal)]


def _attachment_sig(room_name: str, message_id: int, exp: int) -> str:
    key = hashlib.sha256(b"meet-chat-attachment\n" + settings.jwt_secret_key.encode()).digest()
    return hmac.new(key, f"{room_name}\n{message_id}\n{exp}".encode(), hashlib.sha256).hexdigest()[:40]


def signed_attachment_url(room_name: str, message_id: int, now: float | None = None) -> str:
    t = int(now if now is not None else time.time())
    exp = ((t + ATTACH_URL_TTL_S) // 3600 + 1) * 3600
    sig = _attachment_sig(room_name, message_id, exp)
    return f"/api/v1/rooms/{room_name}/chat/{message_id}/attachment?exp={exp}&sig={sig}"


def _meta(msg: ChatMessage) -> dict | None:
    if not msg.meta_json:
        return None
    try:
        v = json.loads(msg.meta_json)
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def public_meta(msg: ChatMessage) -> dict | None:
    """What readers may see of `meta_json` (never anything server-only)."""
    meta = _meta(msg)
    if not meta:
        return None
    meta.pop("internal", None)
    return meta


def _public_meta_with_links(msg: ChatMessage, room_name: str) -> dict | None:
    meta = public_meta(msg)
    if meta and msg.kind == "assistant" and meta.get("cards"):
        from app.assistant.routes import decorate_cards

        meta = decorate_cards(meta, room_name, msg.assistant_session_id)
    return meta


def _serialize(
    msg: ChatMessage, reactions_by_msg: dict[int, list[ChatReaction]], room_name: str
) -> dict:
    return {
        "id": msg.id,
        "sender_identity": msg.sender_identity,
        "sender_name": msg.sender_name,
        "message": msg.message,
        "reply_to_id": msg.reply_to_id,
        "sent_at": msg.sent_at.isoformat() if msg.sent_at else None,
        "pinned_at": msg.pinned_at.isoformat() if msg.pinned_at else None,
        "pinned_by": msg.pinned_by,
        # "chat" for typed messages; "transcript" / "assistant" / "notice"
        # for the AI assistant (absent on rows from before it existed).
        "kind": msg.kind or "chat",
        "meta": _public_meta_with_links(msg, room_name),
        "updated_at": msg.updated_at.isoformat() if msg.updated_at else None,
        "attachment": (
            {
                # Scoped by room_name and signed: an <img> cannot send the
                # room token, and integer ids must not be enumerable.
                "url": signed_attachment_url(room_name, msg.id),
                "type": msg.attachment_type,
                "name": msg.attachment_name,
                "size": msg.attachment_size,
            }
            if msg.attachment_path
            else None
        ),
        "reactions": [
            {
                "emoji": r.emoji,
                "reactor_identity": r.reactor_identity,
                "reactor_name": r.reactor_name,
            }
            for r in reactions_by_msg.get(msg.id, [])
        ],
    }


def serialize_rows(rows: list[ChatMessage], room_name: str, db: Session) -> list[dict]:
    if not rows:
        return []
    ids = [r.id for r in rows]
    by_msg: dict[int, list[ChatReaction]] = {}
    for i in range(0, len(ids), 500):
        for r in db.query(ChatReaction).filter(ChatReaction.message_id.in_(ids[i : i + 500])).all():
            by_msg.setdefault(r.message_id, []).append(r)
    return [_serialize(m, by_msg, room_name) for m in rows]


def _page(meeting_id: str, db: Session, *, before_id: int | None, limit: int) -> tuple[list[ChatMessage], bool]:
    """Newest `limit` messages (older than `before_id`), oldest first, and
    whether older ones exist. Ordered by id: ids grow with sent_at."""
    q = db.query(ChatMessage).filter(ChatMessage.meeting_id == meeting_id)
    if before_id is not None:
        q = q.filter(ChatMessage.id < before_id)
    rows = q.order_by(ChatMessage.id.desc()).limit(limit + 1).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    rows.reverse()
    return rows, has_more


def _history_for_meeting(meeting_id: str, room_name: str, db: Session, before_id: int | None = None) -> list[dict]:
    rows, _ = _page(meeting_id, db, before_id=before_id, limit=_HISTORY_LIMIT)
    return serialize_rows(rows, room_name, db)


def _page_limit(limit: int | None) -> int:
    cap = max(1, int(settings.chat_page_size or _HISTORY_LIMIT))
    return cap if not limit else max(1, min(int(limit), cap))


# ─── Read history ──────────────────────────────────────────────────────


@router.get("/rooms/{room_name}/chat")
def list_chat(
    room_name: str,
    principal: RequireChatPrincipal,
    before_id: int | None = Query(None, ge=1),
    db: Session = Depends(get_db),
) -> list[dict]:
    """The newest 1,000 messages (older ones with `before_id`). Kept for
    compatibility; the SPA uses /chat/history and /chat/sync."""
    m = _meeting_for_room(room_name, db, must_be_active=False)
    return _history_for_meeting(m.id, m.room_name, db, before_id=before_id)


@router.get("/rooms/{room_name}/chat/history")
def chat_history(
    room_name: str,
    principal: RequireChatPrincipal,
    before_id: int | None = Query(None, ge=1),
    limit: int | None = Query(None, ge=1, le=5000),
    db: Session = Depends(get_db),
) -> dict:
    """One page of history (SEC-4): the newest `limit` (≤ 1,000) messages
    older than `before_id`, oldest first. Page back until `has_more` is
    false to get the complete chat and transcript."""
    m = _meeting_for_room(room_name, db, must_be_active=False)
    rows, has_more = _page(m.id, db, before_id=before_id, limit=_page_limit(limit))
    return {
        "messages": serialize_rows(rows, m.room_name, db),
        "has_more": has_more,
        "server_time": datetime.now(timezone.utc).isoformat(),
    }


_SYNC_LIMIT = 500


@router.get("/rooms/{room_name}/chat/sync")
def chat_sync(
    room_name: str,
    principal: RequireChatPrincipal,
    after_id: int = Query(0, ge=0),
    since: str | None = Query(None, max_length=64),
    db: Session = Depends(get_db),
) -> dict:
    """What changed since the reader's last look: new messages (id >
    `after_id`) and edited ones (`updated_at` > `since`, e.g. a corrected
    transcript line or an answer still being written). The reader keeps
    `server_time` as its next `since`; `has_more` means call again."""
    m = _meeting_for_room(room_name, db, must_be_active=False)
    now = datetime.now(timezone.utc)
    conds = [ChatMessage.id > after_id]
    if since:
        try:
            t = datetime.fromisoformat(since)
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            # Two seconds of overlap: a write committed just before `since`
            # but after the reader's query is not missed.
            from datetime import timedelta

            conds.append(ChatMessage.updated_at > t - timedelta(seconds=2))
        except ValueError:
            raise HTTPException(status_code=422, detail="bad since") from None
    rows = (
        db.query(ChatMessage)
        .filter(ChatMessage.meeting_id == m.id, or_(*conds))
        .order_by(ChatMessage.id.asc())
        .limit(_SYNC_LIMIT + 1)
        .all()
    )
    has_more = len(rows) > _SYNC_LIMIT
    rows = rows[:_SYNC_LIMIT]
    return {
        "messages": serialize_rows(rows, m.room_name, db),
        "has_more": has_more,
        "server_time": now.isoformat(),
    }


@router.get("/meetings/{meeting_id}/chat")
def list_chat_for_meeting(
    meeting_id: str,
    user: RequireUser,
    before_id: int | None = Query(None, ge=1),
    db: Session = Depends(get_db),
) -> list[dict]:
    """Owner-only transcript access — used to view a closed meeting's chat
    history from MyMeetings without re-joining the room."""
    m = db.query(Meeting).filter_by(id=meeting_id, owner_user_id=user.sub).first()
    if not m:
        raise HTTPException(status_code=404, detail="meeting not found")
    return _history_for_meeting(m.id, m.room_name, db, before_id=before_id)


@router.get("/rooms/{room_name}/chat/transcript.txt")
def download_transcript(
    room_name: str,
    principal: RequireChatPrincipal,
    tz: str | None = Query(None, max_length=64),
    db: Session = Depends(get_db),
) -> Response:
    """The whole chat — transcript lines with speaker names, typed messages
    and the assistant's answers — as a plain-text file (END-2, A-18). Built
    server-side from every row, so it is complete however long it is.
    Corrected lines appear in their corrected wording (TRA-10)."""
    from app.assistant.transcript import render_transcript

    m = _meeting_for_room(room_name, db, must_be_active=False)
    text = render_transcript(m, db, tz)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    filename = f"meeting-transcript-{m.room_name}-{stamp}.txt"
    return Response(
        content=text.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


# ─── Post messages (text, with optional reply) ─────────────────────────


class ChatMessageIn(BaseModel):
    # Ignored (kept so older clients still validate): the sender is the
    # room token's identity and name.
    sender_identity: str | None = Field(default=None, max_length=200)
    sender_name: str | None = Field(default=None, max_length=200)
    message: str = Field(min_length=1, max_length=8000)
    reply_to_id: int | None = None


def _check_may_post(m: Meeting, identity: str) -> None:
    # Moderation: when participant chat is disabled, only the owner (identity
    # prefix `user-`) may post. Anonymous joiners (identity prefix `anon-`)
    # are rejected at the API layer.
    if not bool(m.allow_participant_chat) and identity.startswith("anon-"):
        raise HTTPException(status_code=403, detail="participant chat is disabled for this meeting")


@router.post("/rooms/{room_name}/chat", status_code=201)
def post_chat(
    room_name: str,
    body: ChatMessageIn,
    principal: RequireChatPrincipal,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict:
    m = _meeting_for_room(room_name, db, must_be_active=True)
    _check_may_post(m, principal.identity)
    if body.reply_to_id is not None:
        parent = db.query(ChatMessage).filter_by(id=body.reply_to_id, meeting_id=m.id).first()
        if not parent:
            raise HTTPException(status_code=404, detail="reply target not found")
    row = ChatMessage(
        meeting_id=m.id,
        sender_identity=principal.identity,
        sender_name=principal.name,
        message=body.message,
        reply_to_id=body.reply_to_id,
        sent_at=datetime.now(timezone.utc),
        kind="chat",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    _after_typed_message(m, row, background, db)
    return _serialize(row, {}, m.room_name)


def _after_typed_message(m: Meeting, row: ChatMessage, background: BackgroundTasks, db: Session) -> None:
    """LIS-4: while the assistant is in the meeting, every typed message is
    a question for it."""
    from app.assistant import service as assistant_service

    sess = assistant_service.live_session(db, m.id)
    if sess is not None and sess.status == "active":
        background.add_task(assistant_service.typed_question, sess.id, row.id)


# ─── Attachment upload (multipart) ─────────────────────────────────────


@router.post("/rooms/{room_name}/chat/attachment", status_code=201)
async def post_chat_attachment(
    room_name: str,
    principal: RequireChatPrincipal,
    background: BackgroundTasks,
    message: str = Form(""),
    reply_to_id: int | None = Form(None),
    file: UploadFile = File(...),
    # Ignored (sender comes from the room token); accepted for old clients.
    sender_identity: str | None = Form(None),
    sender_name: str | None = Form(None),
    db: Session = Depends(get_db),
) -> dict:
    """Attach a file to a chat message. Caption text is optional.

    Without the assistant: images only, CHAT_ATTACHMENT_MAX_BYTES (as
    before). While the assistant is in the meeting: the TI Assistant's file
    types and size limit (CAP-12), and the file goes to the assistant too."""
    from app.assistant import files as assistant_files
    from app.assistant import service as assistant_service

    m = _meeting_for_room(room_name, db, must_be_active=True)
    _check_may_post(m, principal.identity)
    if reply_to_id is not None:
        parent = db.query(ChatMessage).filter_by(id=reply_to_id, meeting_id=m.id).first()
        if not parent:
            raise HTTPException(status_code=404, detail="reply target not found")

    sess = assistant_service.live_session(db, m.id)
    assistant_on = sess is not None and sess.status == "active"
    ct = (file.content_type or "").lower()
    if assistant_on:
        ext = assistant_files.accepted_extension(file.filename or "", ct)
        if not ext:
            raise HTTPException(status_code=415, detail=assistant_files.UNSUPPORTED_DETAIL)
        cap = assistant_files.max_bytes()
    else:
        ext = _ALLOWED_IMAGE_TYPES.get(ct)
        if not ext:
            raise HTTPException(
                status_code=415, detail=f"unsupported content type {ct!r}; use jpeg/png/webp/gif"
            )
        cap = settings.chat_attachment_max_bytes

    Path(settings.chat_attachments_dir).mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex}{ext}"
    target = Path(settings.chat_attachments_dir) / name
    total = 0
    with target.open("wb") as out:
        while chunk := await file.read(1024 * 1024):
            total += len(chunk)
            if total > cap:
                out.close()
                target.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail=f"file exceeds {cap} bytes")
            out.write(chunk)

    row = ChatMessage(
        meeting_id=m.id,
        sender_identity=principal.identity,
        sender_name=principal.name,
        message=(message or "").strip(),
        reply_to_id=reply_to_id,
        attachment_path=str(target),
        attachment_type=ct or "application/octet-stream",
        attachment_name=(file.filename or name)[:200],
        attachment_size=total,
        sent_at=datetime.now(timezone.utc),
        kind="chat",
        assistant_session_id=sess.id if assistant_on else None,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    _after_typed_message(m, row, background, db)
    return _serialize(row, {}, m.room_name)


@router.get("/rooms/{room_name}/chat/{message_id}/attachment")
def get_chat_attachment(
    room_name: str,
    message_id: int,
    exp: int | None = Query(None),
    sig: str | None = Query(None, max_length=64),
    x_meet_room_token: Annotated[str | None, Header()] = None,
    db: Session = Depends(get_db),
) -> FileResponse:
    """Read access to chat attachments: a signed URL from the history (what
    `<img src>` uses) or the room token. Scoped by the parent room, so
    sequential message ids are not enumerable across meetings."""
    if exp is not None and sig:
        if exp < time.time() or not hmac.compare_digest(sig, _attachment_sig(room_name, message_id, exp)):
            raise HTTPException(status_code=403, detail="link expired")
    else:
        chat_principal(room_name, x_meet_room_token)
    m = _meeting_for_room(room_name, db, must_be_active=False)
    msg = (
        db.query(ChatMessage)
        .filter_by(id=message_id, meeting_id=m.id)
        .first()
    )
    if not msg or not msg.attachment_path:
        raise HTTPException(status_code=404, detail="attachment not found")
    p = Path(msg.attachment_path)
    if not p.exists():
        raise HTTPException(status_code=404, detail="attachment file missing")
    is_image = (msg.attachment_type or "").startswith("image/")
    return FileResponse(
        path=str(p),
        media_type=msg.attachment_type or "application/octet-stream",
        filename=None if is_image else (msg.attachment_name or p.name),
        headers={"Cache-Control": "private, max-age=600", "X-Content-Type-Options": "nosniff"},
    )


# ─── Reactions ─────────────────────────────────────────────────────────


class ReactionIn(BaseModel):
    # Ignored: the reactor is the room token's participant.
    reactor_identity: str | None = Field(default=None, max_length=200)
    reactor_name: str | None = Field(default=None, max_length=200)
    emoji: str = Field(min_length=1, max_length=8)


@router.put("/rooms/{room_name}/chat/{message_id}/reaction")
def put_reaction(
    room_name: str,
    message_id: int,
    body: ReactionIn,
    principal: RequireChatPrincipal,
    db: Session = Depends(get_db),
) -> dict:
    """Add or replace a reactor's reaction on a message. One reaction per
    user per message — submitting a different emoji replaces the previous
    one (toggle/swap UX)."""
    m = _meeting_for_room(room_name, db, must_be_active=True)
    if body.emoji not in ALLOWED_REACTIONS:
        raise HTTPException(status_code=400, detail="emoji not allowed")
    msg = db.query(ChatMessage).filter_by(id=message_id, meeting_id=m.id).first()
    if not msg:
        raise HTTPException(status_code=404, detail="message not found")
    # Atomic upsert via INSERT … ON CONFLICT DO UPDATE so double-clicks on
    # the same emoji don't trip the (message_id, reactor_identity) unique
    # constraint and surface as 500.
    stmt = sqlite_insert(ChatReaction).values(
        message_id=msg.id,
        reactor_identity=principal.identity,
        reactor_name=principal.name,
        emoji=body.emoji,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[ChatReaction.message_id, ChatReaction.reactor_identity],
        set_={"emoji": stmt.excluded.emoji, "reactor_name": stmt.excluded.reactor_name},
    )
    db.execute(stmt)
    db.commit()
    return {"ok": True}


@router.delete("/rooms/{room_name}/chat/{message_id}/reaction")
def delete_reaction(
    room_name: str,
    message_id: int,
    principal: RequireChatPrincipal,
    reactor_identity: str | None = None,  # ignored: always the caller's own
    db: Session = Depends(get_db),
) -> dict:
    m = _meeting_for_room(room_name, db, must_be_active=True)
    msg = db.query(ChatMessage).filter_by(id=message_id, meeting_id=m.id).first()
    if not msg:
        raise HTTPException(status_code=404, detail="message not found")
    db.query(ChatReaction).filter_by(
        message_id=msg.id, reactor_identity=principal.identity
    ).delete()
    db.commit()
    return {"ok": True}


# ─── Shared whiteboard (room-scoped) ──────────────────────────────────

_WHITEBOARD_MAX_STROKES = 5000  # safety cap per meeting
# Stroke-cap state cache. A free-draw flick can fire 30+ strokes per second
# per participant; doing `COUNT(*)` on every insert is O(N) per stroke and
# scans the table. We do the count stochastically (~1 in 50 calls) and
# remember which meetings hit the cap so subsequent inserts fast-fail
# without touching the table.
_WHITEBOARD_CAP_CHECK_PROB = 0.02
_whiteboard_at_cap: set[str] = set()


@router.get("/rooms/{room_name}/whiteboard/strokes")
def get_whiteboard_strokes(room_name: str, db: Session = Depends(get_db)) -> list[dict]:
    """Return every stroke / clear packet for this room in insert order.
    Used by clients opening the whiteboard tab to replay state from scratch."""
    m = _meeting_for_room(room_name, db, must_be_active=False)
    rows = (
        db.query(WhiteboardStroke)
        .filter(WhiteboardStroke.meeting_id == m.id)
        .order_by(WhiteboardStroke.id.asc())
        .all()
    )
    out: list[dict] = []
    for r in rows:
        try:
            out.append(json.loads(r.payload_json))
        except ValueError:
            continue
    return out


class StrokeBody(BaseModel):
    packet: dict


@router.post("/rooms/{room_name}/whiteboard/strokes", status_code=201)
def post_whiteboard_stroke(
    room_name: str,
    body: StrokeBody,
    db: Session = Depends(get_db),
) -> dict:
    m = _meeting_for_room(room_name, db, must_be_active=True)
    if m.id in _whiteboard_at_cap:
        raise HTTPException(status_code=413, detail="whiteboard at capacity")
    # Re-check the cap stochastically (~1 in 50 calls). The first call
    # past the cap pays a single COUNT(*) and pins the cache; every
    # subsequent insert short-circuits on the cache above.
    import random
    if random.random() < _WHITEBOARD_CAP_CHECK_PROB:
        n = db.query(WhiteboardStroke).filter_by(meeting_id=m.id).count()
        if n >= _WHITEBOARD_MAX_STROKES:
            _whiteboard_at_cap.add(m.id)
            raise HTTPException(status_code=413, detail="whiteboard at capacity")
    db.add(
        WhiteboardStroke(
            meeting_id=m.id,
            payload_json=json.dumps(body.packet, separators=(",", ":")),
        )
    )
    db.commit()
    return {"ok": True}


@router.delete("/rooms/{room_name}/whiteboard/strokes")
def clear_whiteboard_strokes(room_name: str, db: Session = Depends(get_db)) -> dict:
    """Drop every stroke AND shape for this room. Called when any
    participant hits the Clear board button — the client also broadcasts
    a clear packet so live peers wipe their canvases instantly."""
    m = _meeting_for_room(room_name, db, must_be_active=True)
    db.query(WhiteboardStroke).filter_by(meeting_id=m.id).delete()
    db.query(WhiteboardShape).filter_by(meeting_id=m.id).delete()
    # Reset the at-cap cache — once cleared, room is fresh again.
    _whiteboard_at_cap.discard(m.id)
    db.commit()
    return {"ok": True}


# ─── Shapes (rect / ellipse / text) — addressable by id so they can be
#     moved, resized and edited after creation. ────────────────────────


class ShapeIn(BaseModel):
    kind: str = Field(pattern="^(rect|ellipse|text)$")
    x: float
    y: float
    w: float
    h: float
    color: str = Field(default="#fbbf24", max_length=32)
    stroke_width: int = Field(default=3, ge=1, le=20)
    text: str | None = Field(default=None, max_length=2000)
    font_size: int | None = Field(default=None, ge=8, le=200)


@router.get("/rooms/{room_name}/whiteboard/shapes")
def list_whiteboard_shapes(room_name: str, db: Session = Depends(get_db)) -> list[dict]:
    m = _meeting_for_room(room_name, db, must_be_active=False)
    rows = (
        db.query(WhiteboardShape)
        .filter(WhiteboardShape.meeting_id == m.id)
        .order_by(WhiteboardShape.updated_at.asc())
        .all()
    )
    return [
        {
            "id": r.id,
            "kind": r.kind,
            "x": r.x, "y": r.y, "w": r.w, "h": r.h,
            "color": r.color,
            "stroke_width": r.stroke_width,
            "text": r.text,
            "font_size": r.font_size,
        }
        for r in rows
    ]


@router.put("/rooms/{room_name}/whiteboard/shapes/{shape_id}")
def upsert_whiteboard_shape(
    room_name: str,
    shape_id: str,
    body: ShapeIn,
    db: Session = Depends(get_db),
) -> dict:
    """Idempotent create-or-update by id. The client owns the id (ULID)."""
    m = _meeting_for_room(room_name, db, must_be_active=True)
    if not _IDENTITY_RE.match(shape_id):
        raise HTTPException(status_code=400, detail="invalid shape id")
    # Atomic upsert: clients can fire two writes for the same shape_id
    # almost simultaneously (e.g. text-tool click creates the shape, then a
    # fast text-commit fires before the first PUT has returned). A
    # check-then-act SELECT/INSERT loses that race with a PRIMARY KEY
    # conflict; INSERT ... ON CONFLICT DO UPDATE doesn't.
    payload = dict(
        id=shape_id, meeting_id=m.id, kind=body.kind,
        x=body.x, y=body.y, w=body.w, h=body.h,
        color=body.color, stroke_width=body.stroke_width,
        text=body.text, font_size=body.font_size,
        updated_at=datetime.now(timezone.utc),
    )
    stmt = sqlite_insert(WhiteboardShape).values(**payload)
    stmt = stmt.on_conflict_do_update(
        index_elements=[WhiteboardShape.id],
        set_={k: stmt.excluded[k] for k in payload if k != "id"},
    )
    db.execute(stmt)
    db.commit()
    return {"ok": True}


@router.delete("/rooms/{room_name}/whiteboard/shapes/{shape_id}")
def delete_whiteboard_shape(
    room_name: str,
    shape_id: str,
    db: Session = Depends(get_db),
) -> dict:
    m = _meeting_for_room(room_name, db, must_be_active=True)
    db.query(WhiteboardShape).filter_by(id=shape_id, meeting_id=m.id).delete()
    db.commit()
    return {"ok": True}


# ─── Shared notes (room-scoped, anyone in the room can read/write) ────


@router.get("/rooms/{room_name}/notes")
def get_notes(room_name: str, db: Session = Depends(get_db)) -> dict:
    m = _meeting_for_room(room_name, db, must_be_active=False)
    return {"notes": m.notes or "", "meeting_id": m.id}


class NotesBody(BaseModel):
    notes: str = Field(default="", max_length=100_000)


@router.put("/rooms/{room_name}/notes")
def put_notes(room_name: str, body: NotesBody, db: Session = Depends(get_db)) -> dict:
    m = _meeting_for_room(room_name, db, must_be_active=True)
    m.notes = body.notes
    db.commit()
    return {"ok": True, "length": len(m.notes)}


# ─── Pinned messages (owner-only) ──────────────────────────────────────

class PinBody(BaseModel):
    message_id: int
    pinned: bool


@router.post("/meetings/{meeting_id}/chat/pin")
def set_pin(
    meeting_id: str,
    body: PinBody,
    user: RequireUser,
    db: Session = Depends(get_db),
) -> dict:
    """Owner-only pin/unpin. The SPA polls / refetches chat history after the
    write, so no separate data-channel hint is required — the existing
    refetch signal that fires on every post is enough."""
    m = db.query(Meeting).filter_by(id=meeting_id).first()
    if not m or not is_moderator(m, user.sub):
        raise HTTPException(status_code=404, detail="meeting not found")
    msg = db.query(ChatMessage).filter_by(id=body.message_id, meeting_id=m.id).first()
    if not msg:
        raise HTTPException(status_code=404, detail="message not found")
    if body.pinned:
        msg.pinned_at = datetime.now(timezone.utc)
        msg.pinned_by = user.sub
    else:
        msg.pinned_at = None
        msg.pinned_by = None
    db.commit()
    return {"ok": True, "pinned_at": msg.pinned_at.isoformat() if msg.pinned_at else None}
