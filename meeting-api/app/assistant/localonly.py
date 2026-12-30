"""The hard rule of the spec (§2): every AI function of the assistant runs on
our own hardware. A configured AI URL whose host is not in
ASSISTANT_LOCAL_AI_HOSTS is refused, never "tried": the function reports
itself unavailable and the chat says so."""
from __future__ import annotations

from urllib.parse import urlsplit

from app.config import settings


class NotLocal(RuntimeError):
    pass


def is_local(url: str) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    if not host:
        return False
    allowed = {h.strip().lower() for h in settings.assistant_local_ai_hosts if h.strip()}
    return host in allowed


def require_local(url: str, what: str) -> str:
    if not is_local(url):
        raise NotLocal(f"{what}: {urlsplit(url or '').hostname or 'no URL'} is not one of our own AI hosts")
    return url
