"""Server-to-server calls to TI One Voice with the inviter's delegated
session (SEC-2).

Every request carries the delegated token (`Authorization: Bearer`) and a
fresh DPoP proof signed by meeting-api's per-session key (`DPoP`), the way
One Voice's native apps call it. The token is renewed before it expires and
revoked when the assistant leaves. Nothing here logs a token or a proof.

One Voice endpoints used (react/backend/app/routers, all under /api):
  meet-assistant/delegations/{id}/renew, DELETE meet-assistant/delegations/{id}
  chatbot/chat/stream (SSE), chatbot/compose/stream, chatbot/generate-image/stream,
  chatbot/generate-video/stream, chatbot/upload-context,
  documents/{id}/download, knowledge-base/{id}/download, wiki/articles/{slug},
  chatbot/compose/drafts/{id}/docx|preview-html, chatbot/generated-images/{id}/image,
  chatbot/generated-videos/{id}/video|poster, chatbot/collect/files/{id}
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from jose import JWTError, jwt

from app.assistant import delegation as deleg
from app.config import settings

log = logging.getLogger("app.assistant")

DELEGATION_AUDIENCE = "meet-assistant"
TOKEN_TYPE = "meet_assistant"
RENEW_BEFORE_S = 180.0
USER_AGENT = "meet-assistant/1.0 (meeting-api; +https://meet.witysk.org)"


class OneVoiceError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class DelegationGone(OneVoiceError):
    """The delegated session ended (revoked, expired, assistant left)."""


def base_url() -> str:
    return settings.onevoice_api_url.rstrip("/")


def url(path: str) -> str:
    return f"{base_url()}/api/{path.lstrip('/')}"


# ─── token verification (activate) ────────────────────────────────────────


def verify_delegated_token(token: str, *, expected_sub: str, expected_room: str, expected_jkt: str) -> dict:
    """Check the token the inviter's browser handed over before meeting-api
    relies on it: One Voice's ES256 signature (its JWKS), our audience, the
    inviter, this room and OUR key. Raises ValueError with a short reason."""
    from app.auth import _onevoice_jwks, _pick_jwk

    try:
        header = jwt.get_unverified_header(token)
    except JWTError as exc:
        raise ValueError("unreadable token") from exc
    if header.get("alg") != "ES256":
        raise ValueError("token must be ES256")
    jwk = _pick_jwk(_onevoice_jwks(), header.get("kid"))
    if jwk is None:
        raise ValueError("no One Voice key for this token")
    try:
        claims = jwt.decode(
            token,
            jwk,
            algorithms=["ES256"],
            audience=DELEGATION_AUDIENCE,
            options={"leeway": 30, "require_exp": True, "require_aud": True},
        )
    except JWTError as exc:
        raise ValueError(f"token rejected: {exc}") from exc
    if claims.get("type") != TOKEN_TYPE:
        raise ValueError("not a meet-assistant token")
    if str(claims.get("sub")) != str(expected_sub):
        raise ValueError("token is for another user")
    if claims.get("room") != expected_room:
        raise ValueError("token is for another meeting")
    if ((claims.get("cnf") or {}).get("jkt")) != expected_jkt:
        raise ValueError("token is not bound to this assistant's key")
    if not claims.get("did"):
        raise ValueError("token has no delegation id")
    return claims


# ─── requests ─────────────────────────────────────────────────────────────


def _client(timeout: float | httpx.Timeout = 30.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, headers={"User-Agent": USER_AGENT}, follow_redirects=False)


def _headers(d: deleg.Delegation, method: str, full_url: str, extra: dict | None = None) -> dict:
    h = {
        "Authorization": f"Bearer {d.token}",
        "DPoP": d.key.proof(method, full_url, d.token),
        "Accept": "application/json, text/event-stream",
    }
    if extra:
        h.update(extra)
    return h


async def _ensure_fresh(d: deleg.Delegation) -> None:
    if d.token is None:
        raise DelegationGone("no delegated session")
    if d.seconds_left() > RENEW_BEFORE_S:
        return
    async with d.lock:
        if d.seconds_left() > RENEW_BEFORE_S:
            return
        await renew(d)


async def renew(d: deleg.Delegation) -> None:
    """Swap the delegated token for a fresh one (same delegation, same key).
    One Voice refuses once the delegation was revoked or reached its cap."""
    if not d.delegation_id or not d.token:
        raise DelegationGone("no delegated session")
    target = url(f"meet-assistant/delegations/{d.delegation_id}/renew")
    async with _client(15.0) as c:
        r = await c.post(target, headers=_headers(d, "POST", target), json={})
    if r.status_code in (401, 403, 404, 410):
        raise DelegationGone(f"renewal refused ({r.status_code})", r.status_code)
    if r.status_code >= 400:
        raise OneVoiceError(f"renewal failed ({r.status_code})", r.status_code)
    data = r.json()
    token = data.get("access_token")
    if not isinstance(token, str) or not token:
        raise OneVoiceError("renewal returned no token")
    d.token = token
    d.token_exp = time.time() + float(data.get("expires_in") or 600)


async def revoke(d: deleg.Delegation) -> bool:
    if not d.delegation_id or not d.token:
        return False
    target = url(f"meet-assistant/delegations/{d.delegation_id}")
    try:
        async with _client(10.0) as c:
            r = await c.delete(target, headers=_headers(d, "DELETE", target))
        return r.status_code < 400 or r.status_code in (401, 404, 410)
    except httpx.HTTPError as exc:
        log.warning("assistant %s: revoke failed: %s", d.assistant_id, type(exc).__name__)
        return False


async def request_json(assistant_id: str, method: str, path: str, *, json_body: Any = None, timeout: float = 60.0) -> Any:
    d = deleg.get(assistant_id)
    if d is None:
        raise DelegationGone("no delegated session")
    await _ensure_fresh(d)
    target = url(path)
    async with _client(timeout) as c:
        r = await c.request(method, target, headers=_headers(d, method, target), json=json_body)
    if r.status_code in (401, 403) and "meet_assistant" in (r.text or ""):
        raise DelegationGone(f"One Voice refused the delegated session ({r.status_code})", r.status_code)
    if r.status_code >= 400:
        raise OneVoiceError(f"One Voice {method} {path.split('?')[0]} → {r.status_code}", r.status_code)
    if not r.content:
        return None
    return r.json()


async def upload_context(assistant_id: str, file_path: str, filename: str, content_type: str) -> dict:
    """Hand a chat attachment to the TI Assistant (`/chatbot/upload-context`),
    as a temporary attachment of the inviter's assistant conversation."""
    d = deleg.get(assistant_id)
    if d is None:
        raise DelegationGone("no delegated session")
    await _ensure_fresh(d)
    target = url("chatbot/upload-context")
    async with _client(httpx.Timeout(600.0, connect=10.0)) as c:
        with open(file_path, "rb") as fh:
            r = await c.post(
                target,
                headers=_headers(d, "POST", target),
                files={"file": (filename, fh, content_type or "application/octet-stream")},
                data={"temporary": "true"},
            )
    if r.status_code >= 400:
        raise OneVoiceError(f"upload failed ({r.status_code})", r.status_code)
    return r.json()


async def stream_events(
    assistant_id: str, path: str, body: dict, *, timeout_s: float = 600.0, on_first_byte=None
) -> AsyncIterator[Any]:
    """POST an SSE endpoint and yield each `data:` payload, JSON-decoded
    (a text delta is a JSON string, an event a JSON object). Ends at
    `[DONE]` or when the server closes. `on_first_byte()` is called at the
    first line, a heartbeat comment included (timing)."""
    d = deleg.get(assistant_id)
    if d is None:
        raise DelegationGone("no delegated session")
    await _ensure_fresh(d)
    target = url(path)
    headers = _headers(d, "POST", target, {"Accept": "text/event-stream", "Content-Type": "application/json"})
    timeout = httpx.Timeout(timeout_s, connect=10.0, read=180.0)
    async with _client(timeout) as c:
        async with c.stream("POST", target, headers=headers, content=json.dumps(body)) as r:
            if r.status_code >= 400:
                text = (await r.aread()).decode("utf-8", "replace")[:300]
                if r.status_code in (401, 403) and ("meet_assistant" in text or "Not authenticated" in text):
                    raise DelegationGone(f"One Voice refused the delegated session ({r.status_code})", r.status_code)
                raise OneVoiceError(f"One Voice {path} → {r.status_code}: {text}", r.status_code)
            data_lines: list[str] = []
            async for line in r.aiter_lines():
                if on_first_byte is not None:
                    on_first_byte()
                    on_first_byte = None
                if line.startswith(":"):
                    continue  # heartbeat comment
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip(" "))
                    continue
                if line.strip() == "" and data_lines:
                    raw = "\n".join(data_lines)
                    data_lines = []
                    if raw.strip() == "[DONE]":
                        return
                    try:
                        yield json.loads(raw)
                    except ValueError:
                        yield raw
            if data_lines:
                raw = "\n".join(data_lines)
                if raw.strip() != "[DONE]":
                    try:
                        yield json.loads(raw)
                    except ValueError:
                        yield raw


async def open_download(assistant_id: str, path: str) -> tuple[httpx.AsyncClient, httpx.Response]:
    """Start a streamed GET (card downloads). The caller closes both."""
    d = deleg.get(assistant_id)
    if d is None:
        raise DelegationGone("no delegated session")
    await _ensure_fresh(d)
    target = url(path)
    c = _client(httpx.Timeout(300.0, connect=10.0))
    req = c.build_request("GET", target, headers=_headers(d, "GET", target, {"Accept": "*/*"}))
    r = await c.send(req, stream=True)
    return c, r
