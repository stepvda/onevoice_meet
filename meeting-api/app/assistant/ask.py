"""One question → one answer (ANS-1, LIS-*, CAP-*).

The question goes to the TI Assistant's own endpoints with the inviter's
delegated session — its rules, tools, safety and claim checks apply (CAP-13);
nothing here is a second assistant. meeting-api:

  * creates the answer balloon at once ("thinking…") and fills it while the
    answer streams — visible to everyone (ANS-1);
  * runs the stream in the background to its end, so an answer whose SPEECH
    was interrupted is still complete in the chat (LIS-7);
  * hands the agent the speakable text, sentence by sentence, as it arrives
    (ANS-3), without markers, links or Markdown;
  * turns the TI Assistant's markers into cards (cards.py) and follows long
    jobs (compose, collect, video) with progress in the balloon (CAP-10).

Commands typed in the chat: `/compose …` writes a document (Word / PDF
card), `/generate …` an image, `/generate video …` a video.

Speculative answers (docs/AI_ASSISTANT_LATENCY.md, phase 2): the agent may
start an answer at a pause in the question, before it knows the question is
over. That run has no chat balloon and is never spoken until the agent
confirms it with the final question; a cancelled or expired one closes its
One Voice stream and leaves nothing behind.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field

import httpx

from app.assistant import cards, notify, onevoice
from app.assistant import delegation as deleg
from app.assistant import service as svc
from app.config import settings
from app.db import SessionLocal
from app.models import AssistantSession, ChatMessage, Meeting

log = logging.getLogger("app.assistant")

SAVE_EVERY_S = 0.35
#: The transcript sent with each question, newest lines first (about 60k tokens at most). One Voice
#: cuts it to what the model in use reads in a spoken answer's time (services/meet_voice
#: transcript_room, Qwen4 proposal NEW-08): deploy that platform change BEFORE this one.
CONTEXT_CHARS = 240000
HISTORY_TURNS = 12
JOB_POLL_S = 5.0
JOB_MAX_S = 4 * 3600.0
SPEC_TTL_S = 30.0
_BOUNDARY = re.compile(r"(?:\n|[.!?](?=\s)|[,;:](?=\s))")

SPOKEN_ERROR = {
    "gone": "My connection to TI One Voice has ended, so I have to leave the meeting.",
    "down": "I can't reach the TI Assistant right now. Please try again in a moment.",
    "local": "That function needs a model that is not available on our own servers right now.",
}


@dataclass
class AnswerRun:
    aid: str
    row_id: int | None
    room: str
    question: dict
    raw: str = ""
    display: str = ""
    cards: list = field(default_factory=list)
    status: str = "thinking"
    progress: dict | None = None
    error: str | None = None
    speech: str | None = None
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    spoken_upto: int = 0
    last_save: float = 0.0
    task: asyncio.Task | None = None
    # A speculative run until the agent confirms it (row_id stays None).
    spec_id: str | None = None
    # Timing (monotonic): start, One Voice's first byte, first answer text.
    t0: float = field(default_factory=time.monotonic)
    t_first_byte: float | None = None
    t_first_text: float | None = None


_runs: dict[int, AnswerRun] = {}
_specs: dict[str, AnswerRun] = {}


# ─── request body ─────────────────────────────────────────────────────────


def _meeting_context(db, sess: AssistantSession, m: Meeting, participants: list[str], first: bool = True) -> str:
    rows = (
        db.query(ChatMessage)
        .filter(ChatMessage.meeting_id == m.id, ChatMessage.kind == "transcript")
        .order_by(ChatMessage.id.desc())
        .limit(8000)
        .all()
    )
    lines: list[str] = []
    size = 0
    for r in rows:
        line = f"{r.sender_name}: {r.message}"
        size += len(line) + 1
        if size > CONTEXT_CHARS:
            break
        lines.append(line)
    lines.reverse()
    who = ", ".join(participants) if participants else "unknown"
    return (
        "MEETING CONTEXT — you are taking part in a live TI One Voice web meeting "
        f"(meet.witysk.org) titled \"{m.display_title}\", as the participant "
        f"\"{settings.assistant_display_name}\" (people call you \"{settings.assistant_wake_name}\"). "
        f"{sess.inviter_name or 'The inviter'} invited you; you work with their TI One Voice account. "
        "Everyone in the meeting hears your spoken answer and reads it in the chat, including guests "
        "without a TI One Voice account. Several people talk; the transcript below says who said what "
        "(most recent last). Answer the question put to you now, using the transcript as context. "
        "Speak naturally and briefly — your answer is read aloud — and answer in English. "
        + (
            "This is your first answer in this meeting: a short hello is fine. "
            if first
            else "You have already answered in this meeting: do not greet anyone or start with a name, "
            "start with the answer itself. "
        )
        + "The name before the question says who asked it, not whom to greet. "
        "When the question points back (\"answer that\", \"there was a question for you\", "
        "\"what I just asked\"), the question meant is the asker's last words in the transcript. "
        "When someone asks for a length (\"five minutes\", \"in detail\", \"a long summary\"), speak for that "
        "long — about 130 words a minute — instead of briefly. Never say that you will look something up "
        "unless you do it in this answer. "
        "Stop when the answer is complete: do not end with a question or an offer of more help "
        "(\"Would you like…?\", \"Anything else?\"); ask a question only when you cannot answer without "
        "the person's choice. People say your name to talk to you, so most of what is said in the meeting "
        "is not for you. You cannot open, play or show anything on people's screens: do not offer to; "
        "when asked to open something, give its link in the answer.\n"
        f"Participants: {who}\n\nTRANSCRIPT SO FAR:\n" + ("\n".join(lines) if lines else "(nothing said yet)")
    )


def _history(db, aid: str) -> list[dict]:
    rows = (
        db.query(ChatMessage)
        .filter(ChatMessage.assistant_session_id == aid, ChatMessage.kind == "assistant")
        .order_by(ChatMessage.id.desc())
        .limit(HISTORY_TURNS)
        .all()
    )
    out: list[dict] = []
    for r in reversed(rows):
        try:
            meta = json.loads(r.meta_json or "{}")
        except ValueError:
            meta = {}
        q = (meta.get("question") or {}).get("prompt")
        if not q or not r.message or meta.get("status") not in ("done", "interrupted"):
            continue
        out += [{"role": "user", "content": q[:4000]}, {"role": "assistant", "content": r.message[:6000]}]
    return out


async def _conversation_id(aid: str, title: str) -> int | None:
    rt = svc._rt(aid)
    if rt.get("conversation_id"):
        return rt["conversation_id"]
    try:
        res = await onevoice.request_json(aid, "POST", "chatbot/conversations", json_body={"title": f"Meeting: {title}"[:120]})
        cid = (res or {}).get("id")
        if isinstance(cid, int):
            rt["conversation_id"] = cid
            return cid
    except onevoice.DelegationGone:
        raise
    except Exception as exc:  # noqa: BLE001
        log.info("assistant %s: no working conversation (%s); continuing without", aid, exc)
    return None


def _prompt(q: dict) -> str:
    how = "said in the meeting" if q.get("source") == "voice" else "typed in the meeting chat"
    return f"{q.get('name') or 'A participant'} ({how}): {q.get('text', '').strip()}"


_COMPOSE = re.compile(r"^\s*/compose\b\s*", re.I)
_GENERATE = re.compile(r"^\s*/generate\b\s*", re.I)
_VIDEO = re.compile(r"^\s*(?:a\s+)?video\b\s*", re.I)


def route(text: str) -> tuple[str, str]:
    """(mode, cleaned text): chat | compose | image | video."""
    if _COMPOSE.match(text or ""):
        return "compose", _COMPOSE.sub("", text, count=1)
    if _GENERATE.match(text or ""):
        rest = _GENERATE.sub("", text, count=1)
        if _VIDEO.match(rest):
            return "video", rest
        return "image", rest
    return "chat", text


# ─── lifecycle of one answer ──────────────────────────────────────────────


def _question_meta(question: dict) -> dict:
    return {
        "text": (question.get("text") or "")[:2000],
        "name": question.get("name"),
        "identity": question.get("identity"),
        "source": question.get("source") or "chat",
        "message_id": question.get("message_id"),
        "prompt": _prompt(question)[:4000],
    }


def _add_balloon(db, sess: AssistantSession, question: dict, status: str = "thinking") -> int:
    reply_to = question.get("message_id") if question.get("source") != "voice" else None
    if reply_to is not None and db.get(ChatMessage, reply_to) is None:
        reply_to = None
    meta = {"status": status, "cards": [], "question": _question_meta(question)}
    return svc.add_row(db, sess, kind="assistant", text="", meta=meta, reply_to_id=reply_to).id


def start_answer(aid: str, question: dict, *, speculative: bool = False) -> AnswerRun:
    db = SessionLocal()
    try:
        sess = db.get(AssistantSession, aid)
        if sess is None or sess.status != "active":
            raise LookupError("assistant not active")
        row_id = None if speculative else _add_balloon(db, sess, question)
        run = AnswerRun(aid=aid, row_id=row_id, room=sess.room_name, question=question)
    finally:
        db.close()
    if speculative:
        run.spec_id = uuid.uuid4().hex
        _specs[run.spec_id] = run
        asyncio.get_running_loop().call_later(SPEC_TTL_S, _expire_spec, run.spec_id)
    else:
        _runs[run.row_id] = run
    run.task = asyncio.create_task(_drive(run))
    return run


def confirm_spec(aid: str, spec_id: str, question: dict) -> AnswerRun | None:
    """The question really ended as the speculative run guessed: give the
    run its chat balloon (filled with what it has so far) and keep it."""
    run = _specs.get(spec_id)
    if run is None or run.aid != aid:
        return None
    db = SessionLocal()
    try:
        sess = db.get(AssistantSession, aid)
        if sess is None or sess.status != "active":
            return None
        _specs.pop(spec_id, None)
        # The final question carries the transcript line the spoken text came from.
        run.question = {**run.question, **{k: v for k, v in question.items() if v is not None}}
        run.row_id = _add_balloon(db, sess, run.question, status=run.status)
    finally:
        db.close()
    if run.task is not None and not run.task.done():
        _runs[run.row_id] = run
    _save(run, force=True)
    log.info("ASSISTANT speculative id=%s answer=%d confirmed after %d ms", aid, run.row_id, _ms(run, time.monotonic()))
    return run


def cancel_spec(aid: str, spec_id: str, why: str = "cancelled") -> bool:
    run = _specs.get(spec_id)
    if run is None or run.aid != aid:
        return False
    _specs.pop(spec_id, None)
    if run.task is not None and not run.task.done():
        run.task.cancel()  # closes the One Voice stream, so the model stops too
    log.info("ASSISTANT speculative id=%s %s after %d ms", aid, why, _ms(run, time.monotonic()))
    return True


def _expire_spec(spec_id: str) -> None:
    run = _specs.get(spec_id)
    if run is not None:
        cancel_spec(run.aid, spec_id, "expired")


def _ms(run: AnswerRun, t: float | None) -> int | None:
    return None if t is None else int((t - run.t0) * 1000)


def _save(run: AnswerRun, *, force: bool = False) -> None:
    now = time.monotonic()
    if not force and now - run.last_save < SAVE_EVERY_S:
        return
    run.last_save = now
    run.display, run.cards = cards.parse(run.raw)
    if run.row_id is None:
        return  # speculative: no balloon until the agent confirms it
    db = SessionLocal()
    try:
        row = db.get(ChatMessage, run.row_id)
        if row is None:
            return
        try:
            meta = json.loads(row.meta_json or "{}")
        except ValueError:
            meta = {}
        meta.update(
            status=run.status,
            cards=run.cards,
            progress=run.progress,
            error=run.error,
        )
        if run.speech:
            meta["speech"] = run.speech
        row.message = run.display
        row.meta_json = json.dumps(meta, separators=(",", ":"))
        row.updated_at = svc.utcnow()
        db.commit()
    finally:
        db.close()
    notify.chat_changed(run.room)


def _emit(run: AnswerRun, event: dict) -> None:
    run.queue.put_nowait(event)


def _feed_speech(run: AnswerRun, final: bool = False) -> None:
    """Pass the agent the newly complete, speakable part of the answer."""
    safe = len(run.raw) if final else cards.safe_prefix_len(run.raw)
    display, _ = cards.parse(run.raw[:safe])
    if final:
        cut = len(display)
    else:
        cut = -1
        for mt in _BOUNDARY.finditer(display, run.spoken_upto):
            cut = mt.end()
        if cut <= run.spoken_upto:
            return
    piece = display[run.spoken_upto:cut]
    run.spoken_upto = cut
    text = cards.speakable(piece)
    if text.strip():
        _emit(run, {"type": "text", "text": text})


def _progress(run: AnswerRun, label: str | None, **extra) -> None:
    run.progress = {"label": label, **extra} if label else None
    _emit(run, {"type": "progress", "label": label})


async def _drive(run: AnswerRun) -> None:
    q = run.question
    mode, text = route(q.get("text") or "")
    try:
        db = SessionLocal()
        try:
            sess = db.get(AssistantSession, run.aid)
            m = db.get(Meeting, sess.meeting_id)
            participants = await _participant_names(sess.room_name)
            history = _history(db, run.aid)
            context = _meeting_context(db, sess, m, participants, first=not history)
            title = m.display_title
        finally:
            db.close()
        conv = await _conversation_id(run.aid, title)
        attachments = svc.recent_attachment_ids(run.aid)
        if mode == "chat":
            body = {
                "message": _prompt(q),
                "conversation_history": history,
                "document_context": context,
                "attachment_document_ids": attachments,
                "voice_mode": True,
                "map_pins": True,
                "vision_events": True,
                "conversation_id": conv,
                "client_timezone": settings.assistant_timezone,
            }
            await _consume(run, "chatbot/chat/stream", body)
        elif mode == "compose":
            # One Voice reads the "/compose" command itself and, with no
            # length picker, picks the length from the request.
            body = {
                "message": (q.get("text") or "").strip(),
                "conversation_history": history,
                "document_context": context,
                "attachment_document_ids": attachments,
                "conversation_id": conv,
                "compose_drafts": True,
                "vision_events": True,
                "client_timezone": settings.assistant_timezone,
            }
            _progress(run, "Writing the document…")
            await _consume(run, "chatbot/compose/stream", body)
        elif mode == "image":
            body = {"message": text, "conversation_id": conv}
            if attachments:
                body["source_document_id"] = attachments[-1]
            _progress(run, "Drawing the picture…")
            await _consume(run, "chatbot/generate-image/stream", body)
        else:
            body = {"message": text, "conversation_id": conv, "source_document_ids": attachments[-4:]}
            _progress(run, "Planning the video…")
            await _consume(run, "chatbot/generate-video/stream", body)
        await _run_converts(run)
        if run.status in ("thinking", "streaming"):
            run.status = "done"
        if run.progress and run.status == "done" and not run.progress.get("background"):
            run.progress = None
    except asyncio.CancelledError:
        run.status = "cancelled"  # a speculative answer the question did not need
        raise
    except onevoice.DelegationGone:
        run.status, run.error = "error", "gone"
        run.raw = (run.raw + "\n\n" if run.raw else "") + SPOKEN_ERROR["gone"]
        _emit(run, {"type": "text", "text": SPOKEN_ERROR["gone"]})
        asyncio.create_task(svc.stop(run.aid, "delegation_ended"))
    except Exception as exc:  # noqa: BLE001 — every failure is told, not hidden
        log.warning("assistant %s: answer %d failed: %s", run.aid, run.row_id, exc)
        run.status, run.error = "error", "down"
        if not run.raw.strip():
            run.raw = SPOKEN_ERROR["down"]
            _emit(run, {"type": "text", "text": SPOKEN_ERROR["down"]})
    finally:
        if run.status not in ("error", "cancelled"):
            _feed_speech(run, final=True)
        _save(run, force=True)
        _emit(run, {"type": "done", "message_id": run.row_id, "status": run.status})
        if run.row_id is not None:
            _runs.pop(run.row_id, None)
        # Phase 0 timing, in the log next to the agent's `ASSISTANT latency`.
        log.info(
            "ASSISTANT timing id=%s answer=%s spec=%s mode=%s first_byte_ms=%s first_text_ms=%s total_ms=%s chars=%d status=%s",
            run.aid, run.row_id, "yes" if run.spec_id else "no", mode, _ms(run, run.t_first_byte),
            _ms(run, run.t_first_text), _ms(run, time.monotonic()), len(run.display or run.raw), run.status,
        )


_CONVERT_RE = re.compile(r"\[CONVERT_TO_(DOCX|PDF|MD):(\d+)\]")


async def _run_converts(run: AnswerRun) -> None:
    """The TI Assistant page converts a document when its answer carries a
    convert marker; the meeting does the same and shows the new document as
    a card."""
    for mt in list(_CONVERT_RE.finditer(run.raw))[:3]:
        target, src = mt.group(1).lower(), int(mt.group(2))
        try:
            res = await onevoice.request_json(
                run.aid, "POST", f"chatbot/convert-to-{target}", json_body={"source_doc_id": src}, timeout=300.0
            )
            title = str((res or {}).get("title") or f"Converted to {target.upper()}").replace("]", ")")
            repl = f"[PREVIEW_DOC:documents:{int(res['doc_id'])}:{title}]"
        except onevoice.DelegationGone:
            raise
        except Exception as exc:  # noqa: BLE001
            log.info("assistant %s: conversion to %s failed: %s", run.aid, target, exc)
            repl = f"(The conversion to {target.upper()} failed.)"
        run.raw = run.raw.replace(mt.group(0), repl, 1)


async def _consume(run: AnswerRun, path: str, body: dict) -> None:
    def first_byte() -> None:
        if run.t_first_byte is None:
            run.t_first_byte = time.monotonic()

    async for ev in onevoice.stream_events(run.aid, path, body, on_first_byte=first_byte):
        if isinstance(ev, str):
            if run.t_first_text is None:
                run.t_first_text = time.monotonic()
            if run.status == "thinking":
                run.status = "streaming"
                _progress(run, None)
            run.raw += ev
            _feed_speech(run)
            _save(run)
            continue
        if not isinstance(ev, dict):
            continue
        et = ev.get("type")
        if et in ("tool_progress", "vision_progress"):
            if ev.get("state") == "done":
                _progress(run, None)
            else:
                _progress(run, ev.get("label") or "Looking it up…")
        elif et == "text" and isinstance(ev.get("text"), str):  # compose sections
            if run.status == "thinking":
                run.status = "streaming"
            run.raw += ev["text"]
        elif et == "section_start" and ev.get("title"):
            run.raw += f"\n\n## {ev['title']}\n\n"
            _progress(run, f"Writing: {ev['title']}")
        elif et == "draft_ready":
            run.raw += "\n\n[COMPOSE_DRAFT]" + json.dumps(
                {"id": ev.get("draft_id"), "title": ev.get("title"), "expires_at": ev.get("expires_at")}
            )
            _progress(run, None)
            _emit(run, {"type": "text", "text": f"The document {ev.get('title') or ''} is ready in the chat."})
        elif et == "draft_saved":
            run.raw += "\n\n[SAVED_DOC]" + json.dumps({"id": ev.get("doc_id"), "title": ev.get("title"), "kind": "document"})
        elif et == "image":
            run.raw += "\n\n[GENERATED_IMAGE]" + json.dumps({k: ev.get(k) for k in ("id", "prompt", "expires_at")})
            _progress(run, None)
            _emit(run, {"type": "text", "text": "Here is the picture."})
        elif et == "video":
            run.raw += "\n\n[GENERATED_VIDEO]" + json.dumps({k: ev.get(k) for k in ("id", "prompt", "expires_at")})
            _progress(run, "Rendering the video…", background=True, job={"kind": "video", "id": ev.get("id")})
            _emit(run, {"type": "text", "text": "I've started the video; it will appear in the chat when it's ready."})
            asyncio.create_task(_follow_video(run.aid, run.row_id, run.room, str(ev.get("id"))))
        elif et == "reply" and isinstance(ev.get("text"), str):
            run.raw += ev["text"]
            _feed_speech(run)
        elif et == "progress":
            _progress(run, {"drawing": "Drawing the picture…"}.get(ev.get("stage"), "Working on it…"))
        elif et == "collect_started":
            job = ev.get("task_id")
            _progress(run, "Collecting the data in the background…", background=True, job={"kind": "collect", "id": job})
            if job:
                asyncio.create_task(_follow_collect(run.aid, run.row_id, run.room, str(job)))
        elif et == "compose_started" and ev.get("task_id"):
            _progress(run, "Writing the document in the background…", background=True, job={"kind": "compose", "id": ev["task_id"]})
            asyncio.create_task(_follow_compose(run.aid, run.row_id, run.room, str(ev["task_id"])))
        elif et == "error":
            run.status, run.error = "error", str(ev.get("message") or "error")[:300]
            msg = ev.get("message") or SPOKEN_ERROR["down"]
            run.raw += ("\n\n" if run.raw else "") + str(msg)
            _emit(run, {"type": "text", "text": str(msg)})
        _save(run)


async def _participant_names(room: str) -> list[str]:
    from livekit import api as lk_api

    from app.livekit_client import livekit_api

    lk = livekit_api()
    try:
        res = await lk.room.list_participants(lk_api.ListParticipantsRequest(room=room))
        return [
            p.name or p.identity
            for p in res.participants
            if not p.identity.startswith(("ai-assistant-", "meetpp-", "composite-", "egress-", "viewer-", "playback"))
        ]
    except Exception:  # noqa: BLE001
        return []
    finally:
        await lk.aclose()


# ─── long jobs: progress in the balloon, result as a card (CAP-10) ────────


def _patch_row(row_id: int, room: str, fn) -> None:
    db = SessionLocal()
    try:
        row = db.get(ChatMessage, row_id)
        if row is None:
            return
        try:
            meta = json.loads(row.meta_json or "{}")
        except ValueError:
            meta = {}
        fn(row, meta)
        row.meta_json = json.dumps(meta, separators=(",", ":"))
        row.updated_at = svc.utcnow()
        db.commit()
    finally:
        db.close()
    notify.chat_changed(room)


async def _follow_video(aid: str, row_id: int, room: str, video_id: str) -> None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < JOB_MAX_S:
        await asyncio.sleep(JOB_POLL_S * 2)
        try:
            v = await onevoice.request_json(aid, "GET", f"chatbot/generated-videos/{video_id}", timeout=20.0)
        except Exception:  # noqa: BLE001 — the assistant left or One Voice blinked
            if svc.live_session_id(aid) is None:
                return
            continue
        status = str((v or {}).get("status") or "")
        pct = (v or {}).get("progress")
        if status in ("draft", "saved"):
            _patch_row(row_id, room, lambda r, m: m.update(progress=None, video_status=status))
            return
        if status in ("failed", "cancelled", "expired"):
            _patch_row(row_id, room, lambda r, m: m.update(progress={"label": "The video could not be made."}, video_status=status))
            return
        if isinstance(pct, (int, float)):
            frac = pct if pct <= 1 else pct / 100.0
            label = f"Rendering the video… {int(round(frac * 100))}%"
        else:
            label = "Rendering the video…"
        _patch_row(row_id, room, lambda r, m, label=label: m.update(progress={"label": label, "background": True}))


async def _follow_collect(aid: str, row_id: int, room: str, job_id: str) -> None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < JOB_MAX_S:
        await asyncio.sleep(JOB_POLL_S)
        try:
            j = await onevoice.request_json(aid, "GET", f"chatbot/collect/{job_id}", timeout=20.0) or {}
        except Exception:  # noqa: BLE001
            if svc.live_session_id(aid) is None:
                return
            continue
        state = str(j.get("state") or "")
        found = j.get("found")
        doc_id = j.get("doc_id")
        if state in ("done", "failed") or (doc_id and state != "running"):
            def fin(r, m, doc_id=doc_id, title=j.get("title")):
                m["progress"] = None if doc_id else {"label": "Collecting the data failed."}
                if doc_id:
                    m.setdefault("cards", []).append({"type": "data_file", "id": doc_id, "title": title or "Collected data"})
            _patch_row(row_id, room, fin)
            return
        left = j.get("remaining_s")
        label = f"Collecting the data… {found or 0} found" + (
            f", about {int(left // 60) + 1} min left" if isinstance(left, (int, float)) else ""
        )
        _patch_row(row_id, room, lambda r, m, label=label: m.update(progress={"label": label, "background": True}))


async def _follow_compose(aid: str, row_id: int, room: str, run_id: str) -> None:
    """A writing run the chat started by itself: follow its replay stream."""
    try:
        d = deleg.get(aid)
        if d is None:
            return
        await onevoice._ensure_fresh(d)
        target = onevoice.url(f"chatbot/compose/runs/{run_id}/stream?since=0")
        async with onevoice._client(httpx.Timeout(JOB_MAX_S, connect=10.0, read=300.0)) as c:
            async with c.stream("GET", target, headers=onevoice._headers(d, "GET", target, {"Accept": "text/event-stream"})) as r:
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        ev = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    if isinstance(ev, dict) and ev.get("type") == "section_start":
                        _patch_row(row_id, room, lambda r_, m, t=ev.get("title"): m.update(progress={"label": f"Writing: {t}", "background": True}))
                    if isinstance(ev, dict) and ev.get("type") == "draft_ready":
                        def fin(r_, m, ev=ev):
                            m["progress"] = None
                            m.setdefault("cards", []).append({"type": "draft", "id": ev.get("draft_id"), "title": ev.get("title")})
                        _patch_row(row_id, room, fin)
                        return
    except Exception as exc:  # noqa: BLE001
        log.info("assistant %s: compose follow-up ended: %s", aid, exc)
        _patch_row(row_id, room, lambda r_, m: m.update(progress=None))


# ─── speech state from the agent ──────────────────────────────────────────


def speech_state(row_id: int, room: str, state: str) -> None:
    run = _runs.get(row_id)
    if run is not None:
        run.speech = state
    _patch_row(row_id, room, lambda r, m: m.update(speech=state))


async def speech_events(run: AnswerRun):
    """The agent's view of one answer: text pieces, progress, done."""
    # The queue keeps everything the answer said, also when the agent
    # starts reading after a fast answer already finished.
    q = run.queue
    while True:
        ev = await q.get()
        yield ev
        if ev.get("type") == "done":
            return
