"""Transcript self-correction (TRA-6..11).

When a new line arrives, the lines before it — the last five, or the last
minute, whichever reaches further back — are read again together with it.
The local model (One Voice AI gateway; never a cloud model) proposes fixes
for *recognition* errors only: a misheard name, a wrong homophone, a split
or merged word. It does not rephrase, summarise, translate or fix grammar.

A proposal is not applied here. It goes back to the agent, which checks it
against the audio (a second recognition pass over that line's audio, biased
towards the proposed words); only a fix the audio supports is applied
(`apply`). Nothing waits for any of this: lines are shown at once and
corrected in place later.

Recognition hints (TRA-11): the meeting title, participants' names, words
typed in the chat, and the Meet++ glossary when Meet++ runs.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
import time
from datetime import timedelta

import httpx
from sqlalchemy.orm import Session

from app.assistant import localonly, notify
from app.assistant import service as svc
from app.config import settings
from app.models import AssistantSession, ChatMessage, Meeting

log = logging.getLogger("app.assistant")

WINDOW_LINES = 5
WINDOW_S = 60.0
MAX_CHANGES = 4
MIN_WORD_SIMILARITY = 0.6
MAX_CORRECTIONS_PER_LINE = 3
LLM_TIMEOUT_S = 30.0

SYSTEM = """You fix speech-recognition errors in a live meeting transcript.

You get recent transcript lines (numbered, with the speaker) and hint words: the meeting title, the
participants' names and terms used in the meeting. Later lines give context for earlier ones.

Fix ONLY words the recogniser evidently misheard: a name or term that should be one of the hint words,
a wrong homophone, a word split in two or two words merged, a number heard wrongly when the context makes
the right one certain. Keep the speaker's own wording, grammar, filler words and language. Never rephrase,
shorten, summarise, translate, add punctuation for style, or fix grammar. If unsure, change nothing.
Most lines need no change: an empty list is the usual answer.

Reply with one JSON object: {"corrections": [{"line": <number>, "from": "<exact words in that line>",
"to": "<replacement>", "why": "<few words>"}]}. "from" must be copied exactly from the line and be as
short as possible (the misheard word or words only)."""


# ─── configuration ────────────────────────────────────────────────────────


def llm_target() -> tuple[str, str, str]:
    """(base_url, api_key, model) for corrections. Raises NotLocal when the
    configured endpoint is not on our own hardware (spec §2)."""
    base = settings.assistant_llm_base_url or settings.llm_base_url
    key = settings.assistant_llm_api_key or settings.llm_api_key
    model = settings.assistant_llm_model or settings.llm_model
    localonly.require_local(base, "transcript correction")
    if not key or not model:
        raise localonly.NotLocal("transcript correction: no local model configured")
    return base.rstrip("/"), key, model


def available() -> tuple[bool, str | None]:
    if not settings.assistant_correction_enabled:
        return False, "switched off"
    try:
        llm_target()
    except localonly.NotLocal as exc:
        return False, str(exc)
    return True, None


# ─── hints ────────────────────────────────────────────────────────────────


_TERM = re.compile(r"\b(?:[A-Z][\w'’-]{2,}|[A-Z]{2,}[\w-]*|\w*\d\w*)\b")


def hints(db: Session, sess: AssistantSession, participant_names: list[str] | None = None) -> list[str]:
    m = db.get(Meeting, sess.meeting_id)
    out: list[str] = []

    def add(w: str | None) -> None:
        w = re.sub(r"\s+", " ", (w or "")).strip()
        if w and len(w) <= 80 and w not in out:
            out.append(w)

    if m is not None:
        add(m.display_title)
    for n in participant_names or []:
        add(n)
    add(settings.assistant_wake_name)
    senders = (
        db.query(ChatMessage.sender_name)
        .filter(ChatMessage.meeting_id == sess.meeting_id, ChatMessage.kind.in_(("chat", "transcript")))
        .distinct()
        .limit(60)
        .all()
    )
    for (n,) in senders:
        add(n)
    typed = (
        db.query(ChatMessage.message)
        .filter(ChatMessage.meeting_id == sess.meeting_id, ChatMessage.kind == "chat")
        .order_by(ChatMessage.id.desc())
        .limit(80)
        .all()
    )
    for (t,) in typed:
        for w in _TERM.findall(t or ""):
            add(w)
    try:
        from app.meetpp import runtime as mrt
        from app.meetpp.models import MeetppSession

        ms = (
            db.query(MeetppSession)
            .filter(MeetppSession.meeting_id == sess.meeting_id, MeetppSession.status.in_(("running", "paused")))
            .first()
        )
        if ms is not None:
            for w in mrt.glossary(db, ms).split(","):
                add(w)
    except Exception:  # noqa: BLE001 — hints are a bonus
        pass
    return out[:120]


def hint_prompt(words: list[str], limit: int = 600) -> str:
    """The prose glossary handed to Whisper (initial prompt)."""
    s = ", ".join(words)
    return s[:limit].rsplit(",", 1)[0] if len(s) > limit else s


# ─── window & proposal ────────────────────────────────────────────────────


def window(db: Session, aid: str, line_id: int) -> list[ChatMessage]:
    target = db.get(ChatMessage, line_id)
    if target is None or target.assistant_session_id != aid or target.kind != "transcript":
        return []
    before = (
        db.query(ChatMessage)
        .filter(
            ChatMessage.assistant_session_id == aid,
            ChatMessage.kind == "transcript",
            ChatMessage.id < line_id,
        )
        .order_by(ChatMessage.id.desc())
        .limit(40)
        .all()
    )
    cutoff = svc._aware(target.sent_at) - timedelta(seconds=WINDOW_S)
    keep: list[ChatMessage] = []
    for i, r in enumerate(before):
        if i < WINDOW_LINES or svc._aware(r.sent_at) >= cutoff:
            keep.append(r)
        else:
            break
    keep.reverse()
    return keep + [target]


def words(s: str) -> list[str]:
    return re.findall(r"[\w'’-]+", (s or "").lower())


def acceptable(original: str, corrected: str) -> bool:
    """A recognition fix changes few words; anything bigger is a rewrite."""
    if not corrected.strip() or corrected == original:
        return False
    a, b = words(original), words(corrected)
    if not a:
        return False
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    if sm.ratio() < MIN_WORD_SIMILARITY:
        return False
    changed = sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal")
    return changed <= max(3, len(a) // 3)


def _apply_change(text: str, frm: str, to: str) -> str | None:
    if not frm or frm == to:
        return None
    i = text.find(frm)
    if i < 0:
        low = text.lower().find(frm.lower())
        if low < 0:
            return None
        i = low
    return text[:i] + to + text[i + len(frm) :]


async def _complete(messages: list[dict]) -> str:
    base, key, model = llm_target()
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": 600,
        "response_format": {"type": "json_object"},
        "stream": False,
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(LLM_TIMEOUT_S, connect=5.0)) as c:
        r = await c.post(
            f"{base}/chat/completions",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                # Self-correction is background work: the gateway runs it in
                # the batch lane, which gives way to questions and answers.
                "X-OVAI-Lane": "batch",
            },
            json=payload,
        )
        r.raise_for_status()
        data = r.json()
    return ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""


def _meta(row: ChatMessage) -> dict:
    try:
        v = json.loads(row.meta_json or "{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


async def propose(db: Session, aid: str, line_id: int, participant_names: list[str] | None = None) -> dict:
    """Proposed fixes for the lines around `line_id`, for the agent to check
    against the audio. {"proposals": [{line_id, text, changes, why}], "hints": [...]}"""
    ok, why = available()
    if not ok:
        return {"proposals": [], "hints": [], "unavailable": why}
    sess = db.get(AssistantSession, aid)
    if sess is None:
        return {"proposals": [], "hints": []}
    rows = window(db, aid, line_id)
    if not rows:
        return {"proposals": [], "hints": []}
    hint_words = hints(db, sess, participant_names)
    numbered = "\n".join(f"{i + 1}. {r.sender_name}: {r.message}" for i, r in enumerate(rows))
    user = f"Hint words: {', '.join(hint_words) or '(none)'}\n\nTranscript lines:\n{numbered}"
    t0 = time.monotonic()
    try:
        raw = await _complete([{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}])
        from app.meetpp.llm import parse_json

        parsed = parse_json(raw)
    except localonly.NotLocal as exc:
        return {"proposals": [], "hints": hint_words, "unavailable": str(exc)}
    except Exception as exc:  # noqa: BLE001 — a missed correction is harmless
        log.info("assistant %s: correction proposal failed: %s", aid, type(exc).__name__)
        return {"proposals": [], "hints": hint_words, "error": type(exc).__name__}
    by_line: dict[int, dict] = {}
    for c in (parsed.get("corrections") or [])[: MAX_CHANGES * 2]:
        if not isinstance(c, dict):
            continue
        try:
            idx = int(c.get("line")) - 1
        except (TypeError, ValueError):
            continue
        if not 0 <= idx < len(rows):
            continue
        row = rows[idx]
        if len(_meta(row).get("corrected", {}).get("changes", [])) >= MAX_CORRECTIONS_PER_LINE:
            continue
        frm, to = str(c.get("from") or "").strip(), str(c.get("to") or "").strip()
        cur = by_line.get(row.id, {"line_id": row.id, "text": row.message, "changes": [], "why": []})
        new = _apply_change(cur["text"], frm, to)
        if new is None or len(cur["changes"]) >= MAX_CHANGES:
            continue
        cur["text"] = new
        cur["changes"].append({"from": frm, "to": to})
        cur["why"].append(str(c.get("why") or "")[:80])
        by_line[row.id] = cur
    proposals = [p for p in by_line.values() if acceptable(db.get(ChatMessage, p["line_id"]).message, p["text"])]
    log.info(
        "assistant %s: correction window=%d proposals=%d in %d ms",
        aid, len(rows), len(proposals), int((time.monotonic() - t0) * 1000),
    )
    return {"proposals": proposals, "hints": hint_words}


# ─── apply (after the agent checked the audio) ────────────────────────────


def apply(db: Session, aid: str, line_id: int, text: str, changes: list[dict], evidence: str | None) -> dict | None:
    """Correct one transcript line in place, for everyone (TRA-6, TRA-9).
    The first recognised text is kept as `meta.corrected.original` (the
    "corrected" mark shows it). Refused when the change is not a small
    recognition fix."""
    row = db.get(ChatMessage, line_id)
    if row is None or row.assistant_session_id != aid or row.kind != "transcript":
        return None
    meta = _meta(row)
    corr = meta.get("corrected") or {}
    original = corr.get("original") or row.message
    if not acceptable(original, text) and not acceptable(row.message, text):
        return None
    if len(corr.get("changes", [])) >= MAX_CORRECTIONS_PER_LINE:
        return None
    corr["original"] = original
    corr.setdefault("changes", []).extend(
        {"from": str(c.get("from", ""))[:200], "to": str(c.get("to", ""))[:200]} for c in changes[:MAX_CHANGES]
    )
    corr["at"] = svc.utcnow().isoformat()
    corr["checked"] = (evidence or "audio")[:40]
    meta["corrected"] = corr
    row.message = text
    row.meta_json = json.dumps(meta, separators=(",", ":"))
    row.updated_at = svc.utcnow()
    db.commit()
    sess = db.get(AssistantSession, aid)
    if sess is not None:
        notify.chat_changed(sess.room_name)
    return {"id": row.id, "message": row.message, "corrected": corr}
