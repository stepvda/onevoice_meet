"""The downloadable text transcript (END-2, A-18): every chat row of the
meeting, oldest first, read in batches so a long meeting is complete."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models import ChatMessage, Meeting

BATCH = 2000


def _zone(tz: str | None):
    if tz:
        try:
            return ZoneInfo(tz)
        except Exception:  # noqa: BLE001 — unknown zone: UTC
            pass
    return timezone.utc


def _label(row: ChatMessage) -> str:
    kind = row.kind or "chat"
    if kind == "transcript":
        return f"{row.sender_name}"
    if kind == "assistant":
        return f"{row.sender_name}"
    if kind == "notice":
        return "Notice"
    return f"{row.sender_name} (chat)"


def render_transcript(m: Meeting, db: Session, tz: str | None = None) -> str:
    zone = _zone(tz)
    zname = getattr(zone, "key", "UTC")
    now = datetime.now(timezone.utc).astimezone(zone)
    lines = [
        f"Meeting: {m.display_title}",
        f"Meeting link: {m.room_name}",
        f"Transcript downloaded: {now:%Y-%m-%d %H:%M} ({zname})",
        "Spoken lines show the speaker's name; typed messages are marked (chat).",
        "Lines corrected by the assistant appear in their corrected wording.",
        "",
    ]
    last_id = 0
    last_day = None
    while True:
        rows = (
            db.query(ChatMessage)
            .filter(ChatMessage.meeting_id == m.id, ChatMessage.id > last_id)
            .order_by(ChatMessage.id.asc())
            .limit(BATCH)
            .all()
        )
        if not rows:
            break
        for r in rows:
            last_id = r.id
            sent = r.sent_at if r.sent_at.tzinfo else r.sent_at.replace(tzinfo=timezone.utc)
            local = sent.astimezone(zone)
            if local.date() != last_day:
                last_day = local.date()
                lines.append(f"── {local:%A %d %B %Y} ──")
            text = (r.message or "").strip()
            if r.attachment_name:
                text = (text + " " if text else "") + f"[file: {r.attachment_name}]"
            if (r.kind or "chat") == "assistant":
                try:
                    meta = json.loads(r.meta_json or "{}")
                except ValueError:
                    meta = {}
                for c in meta.get("cards") or []:
                    if isinstance(c, dict) and c.get("title"):
                        text += f"\n    [card: {c.get('type')} — {c.get('title')}]"
            if not text:
                continue
            body = text.replace("\n", "\n    ")
            lines.append(f"[{local:%H:%M:%S}] {_label(r)}: {body}")
    if len(lines) == 6:
        lines.append("(The chat is empty.)")
    return "\n".join(lines) + "\n"
