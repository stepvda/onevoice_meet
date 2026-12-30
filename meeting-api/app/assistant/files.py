"""Files people give the assistant (CAP-1, CAP-2, CAP-12): the TI Assistant's
own accepted types and its 300 MB limit (react/backend/app/utils/
file_handler.py and routers/chatbot.py upload-context). HTML, XML and SVG
are refused there, so here too."""
from __future__ import annotations

from pathlib import PurePath

MAX_BYTES = 300 * 1024 * 1024

ACCEPTED_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".odt", ".ods", ".odp", ".odg", ".rtf", ".txt", ".md", ".csv", ".json", ".ics",
    ".mp3", ".wav", ".m4a", ".ogg", ".webm", ".mp4", ".mov", ".mkv", ".avi", ".m4v",
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".tif", ".heic", ".zip",
}
REFUSED = {".html", ".htm", ".xml", ".svg", ".xhtml"}
_BY_TYPE = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
    "image/heic": ".heic", "image/bmp": ".bmp", "image/tiff": ".tiff",
    "application/pdf": ".pdf", "text/plain": ".txt", "text/markdown": ".md", "text/csv": ".csv",
    "application/json": ".json", "audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav",
    "audio/mp4": ".m4a", "audio/ogg": ".ogg", "audio/webm": ".webm", "video/mp4": ".mp4",
    "video/quicktime": ".mov", "video/webm": ".webm", "application/zip": ".zip",
}
UNSUPPORTED_DETAIL = "This file type is not supported by the assistant (HTML, XML and SVG are refused)."


def accepted_extension(filename: str, content_type: str) -> str | None:
    ext = PurePath(filename or "").suffix.lower()
    if ext in REFUSED:
        return None
    if ext in ACCEPTED_EXTENSIONS:
        return ext
    return _BY_TYPE.get((content_type or "").lower().split(";")[0].strip())


def max_bytes() -> int:
    return MAX_BYTES


def kind_of(content_type: str, filename: str) -> str:
    ct = (content_type or "").lower()
    ext = PurePath(filename or "").suffix.lower()
    if ct.startswith("image/") or ext in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".tif", ".heic"}:
        return "image"
    if ct.startswith("video/") or ext in {".mp4", ".mov", ".mkv", ".avi", ".m4v"}:
        return "video"
    if ct.startswith("audio/") or ext in {".mp3", ".wav", ".m4a", ".ogg"}:
        return "audio"
    return "document"
