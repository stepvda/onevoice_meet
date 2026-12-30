"""meetpp-agent's assistant API (Docker-internal, like its Meet++ API).

  POST   /assistant/sessions                 join the room as the assistant
  PATCH  /assistant/sessions/{aid}           hints (names, title), tts setting
  POST   /assistant/sessions/{aid}/questions a typed question (LIS-4)
  POST   /assistant/sessions/{aid}/stop-speaking
  DELETE /assistant/sessions/{aid}           leave the room

Best-effort, never raises (a missing agent is reported, not crashed on)."""
from __future__ import annotations

import logging

import httpx

from app.config import settings

log = logging.getLogger("app.assistant")


class AssistantAgentClient:
    def __init__(self, base_url: str | None = None) -> None:
        self.base = (base_url or settings.meetpp_agent_url).rstrip("/")

    async def _request(self, method: str, path: str, *, json: dict | None = None, timeout: float = 10.0):
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                return await c.request(method, f"{self.base}{path}", json=json)
        except Exception as exc:  # noqa: BLE001
            log.warning("meetpp-agent %s %s failed: %s", method, path, exc)
            return None

    async def start(self, payload: dict) -> tuple[bool, str | None]:
        r = await self._request("POST", "/assistant/sessions", json=payload, timeout=25.0)
        if r is None:
            return False, "the meeting agent is not reachable"
        if r.status_code in (200, 201, 409):
            return True, None
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = None
        return False, str(detail or f"agent answered {r.status_code}")

    async def patch(self, aid: str, payload: dict) -> bool:
        r = await self._request("PATCH", f"/assistant/sessions/{aid}", json=payload)
        return r is not None and r.status_code < 400

    async def question(self, aid: str, payload: dict) -> bool:
        r = await self._request("POST", f"/assistant/sessions/{aid}/questions", json=payload)
        return r is not None and r.status_code < 400

    async def stop(self, aid: str) -> bool:
        r = await self._request("DELETE", f"/assistant/sessions/{aid}", timeout=15.0)
        return r is not None and (r.status_code < 400 or r.status_code == 404)

    async def health(self) -> dict | None:
        r = await self._request("GET", "/health", timeout=5.0)
        if r is None or r.status_code >= 400:
            return None
        try:
            data = r.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None


client = AssistantAgentClient()
