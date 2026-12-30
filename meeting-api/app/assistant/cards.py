"""The TI Assistant's inline answer markers → chat cards, display text and
speakable text.

The TI Assistant writes its cards into the answer text as markers
(react/backend/app/services/chatbot_service.py and friends):

  [WEATHER]{json}[/WEATHER]            weather card
  [MAP_PINS]{json}[/MAP_PINS]          map
  [PREVIEW_DOC:documents|kb:ID:title]  Document Library / Knowledge Base document
  [PREVIEW_WIKI:slug:title]            wiki article
  [PREVIEW_ARTICLE:ID:title] [PREVIEW_WALL:uid:Name] [PREVIEW_PROFILE:uid:user:Name]
  [GENERATED_IMAGE]{json}  [GENERATED_VIDEO]{json}  [COMPOSE_DRAFT]{json}  [SAVED_DOC]{json}
  action markers ([SAVE_CONVERSATION…], [SEND_EMAIL:…], [OPEN_PAGE…], …) that the
  TI Assistant's own page executes.

In a meeting the cards are rendered by the chat panel (CAP-5, CAP-11); action
markers are not executed and are removed (a meeting is not the inviter's
assistant page). Spoken text never contains a marker, a URL or Markdown.
"""
from __future__ import annotations

import json
import re
from urllib.parse import unquote

_JSON_MARKERS = {
    "WEATHER": "weather",
    "MAP_PINS": "map",
    "GENERATED_IMAGE": "image",
    "GENERATED_VIDEO": "video",
    "COMPOSE_DRAFT": "draft",
    "SAVED_DOC": "saved_doc",
}
_CLOSE_TAGS = {"WEATHER": "[/WEATHER]", "MAP_PINS": "[/MAP_PINS]"}
_CONVERT = {"CONVERT_TO_DOCX": "docx", "CONVERT_TO_PDF": "pdf", "CONVERT_TO_MD": "md"}
# Anything else that looks like an action marker: [UPPER_CASE] or [UPPER_CASE:…]
_ACTION_RE = re.compile(r"\[(?:/)?[A-Z][A-Z0-9_]{2,}(?::[^\]\n]{0,2000})?\]")
_OPEN_MARKER_RE = re.compile(r"\[(?:/)?[A-Z][A-Z0-9_]{0,}(?::[^\]\n]{0,2000})?$")
_DECODER = json.JSONDecoder()


def _decode_json_after(text: str, start: int) -> tuple[dict | None, int]:
    i = start
    while i < len(text) and text[i] in " \t":
        i += 1
    if i >= len(text) or text[i] != "{":
        return None, start
    try:
        obj, end = _DECODER.raw_decode(text, i)
    except ValueError:
        return None, start
    return (obj if isinstance(obj, dict) else None), end


def _colon_fields(inner: str, n: int) -> list[str]:
    parts = inner.split(":", n - 1)
    return [unquote(p) for p in parts] + [""] * (n - len(parts))


def parse(raw: str) -> tuple[str, list[dict]]:
    """Display text (markers removed) and the cards, in order of appearance."""
    out: list[str] = []
    cards: list[dict] = []
    i = 0
    n = len(raw)
    while i < n:
        j = raw.find("[", i)
        if j < 0:
            out.append(raw[i:])
            break
        out.append(raw[i:j])
        k = raw.find("]", j)
        if k < 0:
            out.append(raw[j:])
            break
        tag = raw[j + 1 : k]
        name, _, inner = tag.partition(":")
        if name in _JSON_MARKERS and not inner:
            obj, end = _decode_json_after(raw, k + 1)
            if obj is not None:
                close = _CLOSE_TAGS.get(name)
                if close and raw.startswith(close, end):
                    end += len(close)
                card = {"type": _JSON_MARKERS[name], "data": obj}
                if name == "MAP_PINS":
                    # The TI Assistant's map plots members (signatories) at
                    # their locations, shown to members who chose to be
                    # visible to members. A meeting has guests: only the
                    # summary reaches the meeting, never a pin.
                    card = {"type": "map", "data": {k: obj.get(k) for k in ("desc", "total", "shown") if k in obj}}
                if name in ("GENERATED_IMAGE", "GENERATED_VIDEO", "COMPOSE_DRAFT", "SAVED_DOC"):
                    card = {"type": _JSON_MARKERS[name], **{k2: obj.get(k2) for k2 in ("id", "title", "prompt", "kind", "expires_at") if obj.get(k2) is not None}}
                cards.append(card)
                i = end
                continue
        if name == "PREVIEW_DOC" and inner:
            source, doc_id, title = _colon_fields(inner, 3)
            if source in ("documents", "kb") and doc_id.isdigit():
                cards.append({"type": "document", "source": source, "id": int(doc_id), "title": title or "Document"})
                i = k + 1
                continue
        if name == "PREVIEW_WIKI" and inner:
            slug, title = _colon_fields(inner, 2)
            if re.fullmatch(r"[A-Za-z0-9._~%\-]{1,300}", slug):
                cards.append({"type": "wiki", "slug": slug, "title": title or slug})
                i = k + 1
                continue
        if name in ("PREVIEW_ARTICLE", "PREVIEW_WALL", "PREVIEW_PROFILE") and inner:
            fields = _colon_fields(inner, 3 if name == "PREVIEW_PROFILE" else 2)
            ident = fields[0]
            title = fields[-1] or fields[0]
            if ident.isdigit():
                path = {
                    "PREVIEW_ARTICLE": f"/articles/{ident}",
                    "PREVIEW_WALL": f"/wall/{ident}",
                    "PREVIEW_PROFILE": f"/profile/{fields[1] or ident}",
                }[name]
                cards.append({"type": "link", "title": title, "url": f"https://one.witysk.org{path}"})
                i = k + 1
                continue
        if name in _CONVERT and inner.strip().isdigit():
            cards.append({"type": "convert", "target": _CONVERT[name], "source_doc_id": int(inner.strip())})
            i = k + 1
            continue
        if _ACTION_RE.fullmatch(raw[j : k + 1]):
            i = k + 1  # an action of the TI Assistant page: not in a meeting
            continue
        out.append(raw[j : k + 1])
        i = k + 1
    text = "".join(out)
    text = re.sub(r"(?<=\S) {2,}(?=\S)", " ", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, cards


def safe_prefix_len(raw: str) -> int:
    """How much of a growing answer can be spoken now: everything before a
    marker or Markdown link that is still being written."""
    cut = len(raw)
    j = raw.rfind("[")
    if j >= 0 and "]" not in raw[j:]:
        cut = j
    else:
        # A JSON marker whose JSON is still incomplete.
        for name in _JSON_MARKERS:
            m = raw.rfind(f"[{name}]")
            if m >= 0:
                obj, end = _decode_json_after(raw, m + len(name) + 2)
                if obj is None:
                    cut = min(cut, m)
    # A Markdown link [text](url) still waiting for its ")".
    k = raw.rfind("](")
    if k >= 0 and ")" not in raw[k:]:
        b = raw.rfind("[", 0, k)
        cut = min(cut, b if b >= 0 else k)
    return cut


_MD_LINK = re.compile(r"\[([^\]]*)\]\((?:[^)\s]+)\)")
_URL = re.compile(r"https?://\S+")
_CODE_BLOCK = re.compile(r"```.*?(```|$)", re.S)


def speakable(text: str) -> str:
    """Display text → what the voice says: no Markdown, links, code, tables."""
    t = _CODE_BLOCK.sub(" ", text)
    t = _MD_LINK.sub(r"\1", t)
    t = _URL.sub(" ", t)
    lines = []
    for line in t.splitlines():
        s = line.strip()
        if s.startswith("|") or re.fullmatch(r"[-:| ]{3,}", s or "x"):
            continue  # tables are read on screen
        s = re.sub(r"^#{1,6}\s*", "", s)
        s = re.sub(r"^[-*+]\s+", "", s)
        s = re.sub(r"^\d+[.)]\s+", "", s)
        lines.append(s)
    t = "\n".join(lines)
    t = re.sub(r"(\*\*|__|\*|_|`|~~)", "", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    return t


def strip_open_marker_tail(text: str) -> str:
    return _OPEN_MARKER_RE.sub("", text)
