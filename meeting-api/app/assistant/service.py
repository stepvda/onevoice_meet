"""Assistant lifecycle (docs/AI_ASSISTANT.md §Lifecycle).

  prepare   the signed-in inviter clicks "Invite AI assistant": a pending row
            and a fresh DPoP key; its thumbprint goes back to the browser.
  activate  the browser hands over the delegated token One Voice minted for
            that key (through the SSO iframe, same-origin on one.witysk.org);
            meeting-api checks it, keeps it in memory, and the agent joins.
  stop      the inviter or the host removes it, the inviter leaves (INV-6),
            the switch is turned off, or the delegation ends: the agent
            leaves, the delegation is revoked, the indicator goes off. The
            transcript stays in the chat.
  purge     End meeting deletes the transcript and everything kept for
            recognition (END-4).
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy.orm import Session
from ulid import ULID

from app.assistant import delegation as deleg
from app.assistant import notify, onevoice
from app.assistant.agent import client as agent_client
from app.config import settings
from app.db import SessionLocal
from app.models import AssistantSession, ChatMessage, ChatReaction, Meeting

log = logging.getLogger("app.assistant")

LIVE_STATUSES = ("pending", "starting", "active", "stopping")
IDENTITY_PREFIX = "ai-assistant-"
RECONCILE_S = 20.0
INVITER_ABSENT_CHECKS = 2
AGENT_RESTARTS = 3
ATTACH_CONTEXT_S = 600.0

NOTICE_JOINED = (
    "An AI assistant ({name}) has joined this meeting and is listening. Everything that is said is "
    "transcribed into this chat for everyone in the meeting, and kept until the meeting is ended. "
    "There is no opt-out: if you do not want to be transcribed, stay muted or leave the meeting. "
    'Say "{wake}" to ask it something, or type in the chat.'
)
END_REASONS = {
    "removed": "removed by {by}",
    "inviter_left": "{inviter} left the meeting",
    "disabled": "the assistant was switched off",
    "delegation_ended": "the connection to TI One Voice ended",
    "agent_failed": "the meeting agent stopped working",
    "time_limit": "it reached its time limit",
    "restart": "Meet was restarted",
    "meeting_ended": "the meeting ended",
}

# Per-session runtime state that is not worth a column.
_runtime: dict[str, dict] = {}


def _rt(aid: str) -> dict:
    return _runtime.setdefault(aid, {"absent": 0, "restarts": 0, "attachments": [], "utt": {}, "conversation_id": None})


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ─── gates ────────────────────────────────────────────────────────────────


def feature_on() -> bool:
    return bool(settings.assistant_enabled)


def allowed_for(m: Meeting) -> bool:
    if not feature_on():
        return False
    pilots = settings.assistant_pilot_owner_subs or []
    return not pilots or m.owner_user_id in pilots


def live_session(db: Session, meeting_id: str) -> AssistantSession | None:
    return (
        db.query(AssistantSession)
        .filter(AssistantSession.meeting_id == meeting_id, AssistantSession.status.in_(LIVE_STATUSES))
        .order_by(AssistantSession.created_at.desc())
        .first()
    )


def sub_of_identity(identity: str | None) -> str | None:
    return identity[5:] if identity and identity.startswith("user-") else None


def room_state(sess: AssistantSession) -> dict:
    return {
        "id": sess.id,
        "status": sess.status,
        "identity": sess.identity,
        "name": settings.assistant_display_name,
        "wake_name": settings.assistant_wake_name,
        "inviter_identity": sess.inviter_identity,
        "inviter_name": sess.inviter_name,
        "since": (_aware(sess.started_at) or _aware(sess.created_at)).isoformat(),
    }


def public_status(db: Session, m: Meeting) -> dict:
    sess = live_session(db, m.id)
    return {
        "enabled": allowed_for(m),
        "active": bool(sess and sess.status in ("starting", "active")),
        "session": room_state(sess) if sess and sess.status in ("starting", "active", "stopping") else None,
        "notice": notice_text(),
        # END-2: the End dialog offers the transcript download when the
        # assistant was in this meeting at any point (its rows stay until End).
        "had_assistant": db.query(AssistantSession.id).filter_by(meeting_id=m.id).first() is not None,
    }


def notice_text() -> str:
    return NOTICE_JOINED.format(name=settings.assistant_display_name, wake=settings.assistant_wake_name)


# ─── chat rows ────────────────────────────────────────────────────────────


def add_row(
    db: Session,
    sess: AssistantSession,
    *,
    kind: str,
    text: str,
    sender_identity: str | None = None,
    sender_name: str | None = None,
    meta: dict | None = None,
    reply_to_id: int | None = None,
    sent_at: datetime | None = None,
) -> ChatMessage:
    row = ChatMessage(
        meeting_id=sess.meeting_id,
        sender_identity=sender_identity or sess.identity,
        sender_name=(sender_name or settings.assistant_display_name)[:200],
        message=text,
        reply_to_id=reply_to_id,
        sent_at=sent_at or utcnow(),
        kind=kind,
        meta_json=json.dumps(meta, separators=(",", ":")) if meta else None,
        updated_at=utcnow(),
        assistant_session_id=sess.id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    notify.chat_changed(sess.room_name)
    return row


def notice(db: Session, sess: AssistantSession, text: str, *, level: str = "info") -> ChatMessage:
    return add_row(db, sess, kind="notice", text=text, meta={"level": level})


def notice_by_id(aid: str, text: str, level: str = "info") -> None:
    db = SessionLocal()
    try:
        sess = db.get(AssistantSession, aid)
        if sess is not None:
            notice(db, sess, text, level=level)
    finally:
        db.close()


# ─── prepare / activate ───────────────────────────────────────────────────


def _expire_pending(db: Session, m: Meeting) -> None:
    cutoff = utcnow() - timedelta(seconds=settings.assistant_pending_timeout_seconds)
    for row in (
        db.query(AssistantSession)
        .filter(AssistantSession.meeting_id == m.id, AssistantSession.status == "pending")
        .all()
    ):
        if _aware(row.created_at) < cutoff:
            row.status = "failed"
            row.ended_at = utcnow()
            row.end_reason = "invite_timeout"
            deleg.drop(row.id)
    db.commit()


def prepare(db: Session, m: Meeting, identity: str, name: str, user) -> dict:
    """INV-1..4: only a participant signed in through TI One Voice SSO, in
    this meeting under that account, can invite."""
    if not allowed_for(m):
        raise HTTPException(status_code=404, detail="the AI assistant is not available in this meeting")
    if not m.is_active:
        raise HTTPException(status_code=403, detail="meeting closed")
    if user is None or user.kind != "sso":
        raise HTTPException(
            status_code=403,
            detail="Only a participant signed in with TI One Voice can invite the AI assistant.",
        )
    if identity != f"user-{user.sub}":
        raise HTTPException(
            status_code=403,
            detail="Rejoin the meeting with your TI One Voice account to invite the AI assistant.",
        )
    _expire_pending(db, m)
    live = live_session(db, m.id)
    if live is not None:
        if live.status == "pending" and live.inviter_identity == identity:
            deleg.drop(live.id)
            live.status = "failed"
            live.end_reason = "superseded"
            live.ended_at = utcnow()
            db.commit()
        else:
            raise HTTPException(status_code=409, detail="The AI assistant is already in this meeting.")
    aid = str(ULID())
    sess = AssistantSession(
        id=aid,
        meeting_id=m.id,
        room_name=m.room_name,
        status="pending",
        inviter_sub=str(user.sub),
        inviter_identity=identity,
        inviter_name=(name or "")[:200],
        identity=f"{IDENTITY_PREFIX}{aid.lower()}",
    )
    db.add(sess)
    db.commit()
    d = deleg.create(aid)
    from app.assistant import request_key

    return {
        "assistant_id": aid,
        "dpop_jkt": d.jkt,
        "room": m.room_name,
        "meeting_title": m.display_title,
        "audience": onevoice.DELEGATION_AUDIENCE,
        "expires_in": settings.assistant_pending_timeout_seconds,
        # What the browser hands to One Voice: signed here, so One Voice binds
        # the token to this key only (request_key.py).
        "request": request_key.sign_request(
            sub=str(user.sub), room=m.room_name, meeting_title=m.display_title,
            jkt=d.jkt, assistant_id=aid, inviter_identity=identity,
        ),
    }


def _agent_payload(sess: AssistantSession, m: Meeting) -> dict:
    from app.livekit_client import mint_assistant_token

    return {
        "assistant_id": sess.id,
        "room": m.room_name,
        "ws_url": settings.meetpp_agent_ws_url,
        "token": mint_assistant_token(
            room_name=m.room_name,
            identity=sess.identity,
            display_name=settings.assistant_display_name,
            ttl_hours=max(1, int(settings.assistant_max_hours) + 1),
        ),
        "identity": sess.identity,
        "display_name": settings.assistant_display_name,
        "wake_name": settings.assistant_wake_name,
        "inviter_identity": sess.inviter_identity,
        "meeting_title": m.display_title,
        "tts": {"engine": settings.assistant_tts_engine, "voice": settings.assistant_tts_voice},
        "correction": bool(settings.assistant_correction_enabled),
    }


async def activate(db: Session, m: Meeting, aid: str, token: str, identity: str) -> dict:
    sess = db.get(AssistantSession, aid)
    if sess is None or sess.meeting_id != m.id or sess.status != "pending":
        raise HTTPException(status_code=404, detail="invite expired — click Invite AI assistant again")
    if sess.inviter_identity != identity:
        raise HTTPException(status_code=403, detail="only the inviter can complete the invite")
    d = deleg.get(aid)
    if d is None:
        raise HTTPException(status_code=410, detail="invite expired — click Invite AI assistant again")
    try:
        claims = onevoice.verify_delegated_token(
            token, expected_sub=sess.inviter_sub, expected_room=m.room_name, expected_jkt=d.jkt
        )
    except ValueError as exc:
        log.warning("assistant %s: delegated token refused: %s", aid, exc)
        raise HTTPException(status_code=401, detail=f"TI One Voice session not accepted: {exc}") from None
    deleg.attach(aid, token, float(claims["exp"]), str(claims["did"]), sess.inviter_sub)
    sess.delegation_id = str(claims["did"])
    sess.status = "starting"
    db.commit()
    await notify.set_room_state(m.room_name, room_state(sess))

    ok, why = await agent_client.start(_agent_payload(sess, m))
    if not ok:
        sess.status = "failed"
        sess.last_error = (why or "")[:300]
        sess.ended_at = utcnow()
        sess.end_reason = "agent_failed"
        db.commit()
        dd = deleg.drop(aid)
        if dd is not None:
            await onevoice.revoke(dd)
        await notify.set_room_state(m.room_name, None)
        raise HTTPException(status_code=502, detail=f"The AI assistant could not join: {why}")
    sess.status = "active"
    sess.started_at = utcnow()
    db.commit()
    await notify.set_room_state(m.room_name, room_state(sess))
    notice(db, sess, notice_text(), level="joined")
    log.info("ASSISTANT start id=%s meeting=%s inviter=%s", aid, m.id, sess.inviter_identity)
    return room_state(sess)


# ─── stop ─────────────────────────────────────────────────────────────────


async def stop(aid: str, reason: str, by: str | None = None) -> bool:
    db = SessionLocal()
    try:
        sess = db.get(AssistantSession, aid)
        if sess is None or sess.status not in LIVE_STATUSES:
            return False
        was_live = sess.status in ("starting", "active")
        sess.status = "stopping"
        db.commit()
        room = sess.room_name
    finally:
        db.close()
    await agent_client.stop(aid)
    rt = _runtime.pop(aid, {})
    conv = rt.get("conversation_id")
    if conv and deleg.get(aid) is not None:
        # The meeting's working conversation in the inviter's assistant
        # (needed by its background jobs) goes with the assistant.
        try:
            await onevoice.request_json(aid, "DELETE", f"chatbot/conversations/{conv}", timeout=10.0)
        except Exception:  # noqa: BLE001
            pass
    d = deleg.drop(aid)
    if d is not None:
        await onevoice.revoke(d)
    db = SessionLocal()
    try:
        sess = db.get(AssistantSession, aid)
        sess.status = "ended"
        sess.ended_at = utcnow()
        sess.end_reason = reason
        db.commit()
        await notify.set_room_state(room, None)
        if was_live:
            why = END_REASONS.get(reason, reason).format(by=by or "a participant", inviter=sess.inviter_name or "the inviter")
            notice(db, sess, f"The AI assistant has left the meeting ({why}). The transcript stays in this chat.", level="left")
        log.info("ASSISTANT stop id=%s reason=%s", aid, reason)
    finally:
        db.close()
    return True


async def remove(db: Session, m: Meeting, identity: str, name: str) -> bool:
    """Q-2: the inviter and the host (owner / co-hosts) can remove it."""
    from app.routes.meetings import is_moderator

    sess = live_session(db, m.id)
    if sess is None:
        return False
    sub = sub_of_identity(identity)
    if identity != sess.inviter_identity and not (sub and is_moderator(m, sub)):
        raise HTTPException(status_code=403, detail="Only the inviter or the host can remove the AI assistant.")
    return await stop(sess.id, "removed", by=name)


INVITER_GRACE_S = 15.0


async def on_participant_left(room: str, identity: str, grace_s: float | None = None) -> None:
    """INV-6: the inviter left. A reload or a network blip brings them back
    within seconds; only an inviter still away after the grace ends it."""
    db = SessionLocal()
    try:
        m = db.query(Meeting).filter_by(room_name=room).first()
        sess = live_session(db, m.id) if m else None
        if sess is None or sess.inviter_identity != identity:
            return
        aid = sess.id
    finally:
        db.close()
    await asyncio.sleep(INVITER_GRACE_S if grace_s is None else grace_s)
    present = await _present_identities(room)
    if present is not None and identity in present:
        return
    await stop(aid, "inviter_left")


async def stop_for_meeting(meeting_id: str, reason: str) -> bool:
    db = SessionLocal()
    try:
        sess = live_session(db, meeting_id)
        aid = sess.id if sess else None
    finally:
        db.close()
    return await stop(aid, reason) if aid else False


# ─── typed questions & attachments ────────────────────────────────────────


def remember_attachment(aid: str, document_id: int, name: str, kind: str) -> None:
    lst = _rt(aid)["attachments"]
    lst.append({"id": int(document_id), "name": name, "kind": kind, "at": time.time()})
    del lst[:-6]


def recent_attachment_ids(aid: str) -> list[int]:
    now = time.time()
    return [a["id"] for a in _rt(aid)["attachments"] if now - a["at"] < ATTACH_CONTEXT_S][-6:]


async def typed_question(aid: str, message_id: int) -> None:
    from app.assistant import files as afiles

    db = SessionLocal()
    try:
        sess = db.get(AssistantSession, aid)
        row = db.get(ChatMessage, message_id)
        if sess is None or sess.status != "active" or row is None or row.meeting_id != sess.meeting_id:
            return
        text = (row.message or "").strip()
        attach = None
        if row.attachment_path:
            attach = (row.attachment_path, row.attachment_name or "file", row.attachment_type or "")
        identity, name = row.sender_identity, row.sender_name
    finally:
        db.close()
    if attach is not None:
        path, fname, ctype = attach
        try:
            res = await onevoice.upload_context(aid, path, fname, ctype)
            doc_id = res.get("document_id")
            if doc_id:
                remember_attachment(aid, int(doc_id), fname, res.get("kind") or afiles.kind_of(ctype, fname))
        except onevoice.DelegationGone:
            await stop(aid, "delegation_ended")
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("assistant %s: upload of %s failed: %s", aid, fname, exc)
            notice_by_id(aid, f"The assistant could not read {fname}: the TI Assistant did not accept the file.", "error")
        if not text:
            text = f"(shared the file {fname}) Please look at it."
    if not text:
        return
    ok = await agent_client.question(
        aid, {"message_id": message_id, "identity": identity, "name": name, "text": text}
    )
    if not ok:
        notice_by_id(aid, "The assistant did not get that message: the meeting agent is not responding.", "error")


# ─── reconcile ────────────────────────────────────────────────────────────


async def _present_identities(room: str) -> set[str] | None:
    from livekit import api as lk_api

    from app.livekit_client import livekit_api

    lk = livekit_api()
    try:
        res = await lk.room.list_participants(lk_api.ListParticipantsRequest(room=room))
        return {p.identity for p in res.participants}
    except Exception:  # noqa: BLE001
        return None
    finally:
        await lk.aclose()


async def reconcile_once() -> None:
    db = SessionLocal()
    try:
        rows = db.query(AssistantSession).filter(AssistantSession.status.in_(LIVE_STATUSES)).all()
        items = [(r.id, r.status, r.room_name, r.inviter_identity, r.identity, _aware(r.started_at), r.meeting_id) for r in rows]
        meetings = {r.meeting_id: db.get(Meeting, r.meeting_id) for r in rows}
        for r in rows:
            if r.status == "pending" and _aware(r.created_at) < utcnow() - timedelta(seconds=settings.assistant_pending_timeout_seconds):
                r.status, r.ended_at, r.end_reason = "failed", utcnow(), "invite_timeout"
                deleg.drop(r.id)
        db.commit()
    finally:
        db.close()
    health = None
    for aid, status, room, inviter, ident, started, meeting_id in items:
        if status != "active":
            continue
        m = meetings.get(meeting_id)
        if m is None or not m.is_active:
            await stop(aid, "meeting_ended")
            continue
        if not allowed_for(m):
            await stop(aid, "disabled")
            continue
        if started and utcnow() - started > timedelta(hours=settings.assistant_max_hours):
            await stop(aid, "time_limit")
            continue
        d = deleg.get(aid)
        if d is None or d.token is None:
            await stop(aid, "delegation_ended")
            continue
        if d.seconds_left() < onevoice.RENEW_BEFORE_S + RECONCILE_S:
            try:
                async with d.lock:
                    await onevoice.renew(d)
            except onevoice.DelegationGone:
                await stop(aid, "delegation_ended")
                continue
            except Exception as exc:  # noqa: BLE001
                log.warning("assistant %s: renewal failed (will retry): %s", aid, exc)
        present = await _present_identities(room)
        rt = _rt(aid)
        if present is not None:
            rt["absent"] = 0 if inviter in present else rt["absent"] + 1
            if rt["absent"] >= INVITER_ABSENT_CHECKS:
                await stop(aid, "inviter_left")
                continue
        if health is None:
            health = await agent_client.health() or {}
        running = {s.get("assistant_id") for s in (health.get("assistant_sessions") or []) if isinstance(s, dict)}
        if aid not in running:
            if rt["restarts"] >= AGENT_RESTARTS:
                await stop(aid, "agent_failed")
                continue
            rt["restarts"] += 1
            db = SessionLocal()
            try:
                sess = db.get(AssistantSession, aid)
                payload = _agent_payload(sess, db.get(Meeting, sess.meeting_id))
            finally:
                db.close()
            ok, why = await agent_client.start(payload)
            log.warning("assistant %s: agent lost the session; restart %d ok=%s %s", aid, rt["restarts"], ok, why or "")


async def _reconcile_loop() -> None:
    while True:
        await asyncio.sleep(RECONCILE_S)
        try:
            await reconcile_once()
        except Exception:  # noqa: BLE001
            log.exception("assistant reconcile failed")


_loop_task: asyncio.Task | None = None


async def start() -> None:
    """At startup every live session is over: its delegation (memory only)
    is gone with the old process."""
    global _loop_task
    db = SessionLocal()
    try:
        rows = db.query(AssistantSession).filter(AssistantSession.status.in_(LIVE_STATUSES)).all()
        stale = [(r.id, r.room_name, r.status) for r in rows]
        for r in rows:
            was_live = r.status in ("starting", "active")
            r.status, r.ended_at, r.end_reason = "ended", utcnow(), "restart"
            if was_live:
                db.add(ChatMessage(
                    meeting_id=r.meeting_id, sender_identity=r.identity, sender_name=settings.assistant_display_name,
                    message="The AI assistant has left the meeting (Meet was restarted). The transcript stays in this chat.",
                    sent_at=utcnow(), kind="notice", meta_json=json.dumps({"level": "left"}), updated_at=utcnow(),
                    assistant_session_id=r.id,
                ))
        db.commit()
    finally:
        db.close()
    for aid, room, status in stale:
        if status in ("starting", "active", "stopping"):
            asyncio.create_task(notify.set_room_state(room, None))
            asyncio.create_task(agent_client.stop(aid))
    _loop_task = asyncio.create_task(_reconcile_loop())


async def shutdown() -> None:
    if _loop_task is not None:
        _loop_task.cancel()


# ─── End meeting (END-4) ──────────────────────────────────────────────────


def meeting_has_transcript(db: Session, meeting_id: str) -> bool:
    if db.query(AssistantSession.id).filter(AssistantSession.meeting_id == meeting_id).first():
        return True
    return (
        db.query(ChatMessage.id)
        .filter(ChatMessage.meeting_id == meeting_id, ChatMessage.kind.in_(("transcript", "assistant")))
        .first()
        is not None
    )


def audio_dir(aid: str) -> Path:
    return Path(settings.meetpp_data_dir) / "assistant" / aid


def purge_meeting(db: Session, m: Meeting) -> dict:
    """Delete the chat of a meeting the assistant was in — transcript lines,
    answers, typed questions, attachments — and any audio kept for
    recognition. Permanent: reopening the meeting brings nothing back.
    Meetings without the assistant are untouched (A-10)."""
    if not meeting_has_transcript(db, m.id):
        return {"purged": False}
    rows = db.query(ChatMessage.id, ChatMessage.attachment_path).filter(ChatMessage.meeting_id == m.id).all()
    ids = [r.id for r in rows]
    for path in [r.attachment_path for r in rows if r.attachment_path]:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError as exc:
            log.warning("assistant purge: cannot delete %s: %s", path, exc)
    for i in range(0, len(ids), 500):
        db.query(ChatReaction).filter(ChatReaction.message_id.in_(ids[i : i + 500])).delete(synchronize_session=False)
    # Replies point at other rows of the same meeting: clear, then delete.
    db.query(ChatMessage).filter(ChatMessage.meeting_id == m.id).update({ChatMessage.reply_to_id: None}, synchronize_session=False)
    n = db.query(ChatMessage).filter(ChatMessage.meeting_id == m.id).delete(synchronize_session=False)
    sessions = db.query(AssistantSession).filter(AssistantSession.meeting_id == m.id).all()
    for s in sessions:
        shutil.rmtree(audio_dir(s.id), ignore_errors=True)
    db.commit()
    log.info("ASSISTANT purge meeting=%s messages=%d sessions=%d", m.id, n, len(sessions))
    return {"purged": True, "messages": n}


def live_session_id(aid: str) -> str | None:
    db = SessionLocal()
    try:
        sess = db.get(AssistantSession, aid)
        return sess.id if sess is not None and sess.status in LIVE_STATUSES else None
    finally:
        db.close()
