"""Fan-out for server-side chat writes and the assistant's room state.

* `chat_changed(room)`: the same `chat-refetch` hint the SPA sends after its
  own writes (topic `meet-chat`), sent by meeting-api after a transcript line,
  a correction or an answer update. Coalesced per room (at most one packet
  per COALESCE_S) so a fast transcript does not flood the data channel.
* `set_room_state(room, state)`: the `assistant` key of the LiveKit room
  metadata — what the indicator, the People badge and the join notice read
  (IND-1..3, TRA-14). Late joiners get it with the room on connect.
"""
from __future__ import annotations

import asyncio
import json
import logging

from livekit import api as lk_api

from app.livekit_client import livekit_api
from app.room_metadata import patch_room_metadata

log = logging.getLogger("app.assistant")

TOPIC = "meet-chat"
COALESCE_S = 0.25
_pending: dict[str, asyncio.Task] = {}
_dirty: set[str] = set()


async def _send_refetch(room: str) -> None:
    from app.meetpp.bus import _audience

    payload = json.dumps({"v": 1, "type": "chat-refetch"}).encode()
    lk = livekit_api()
    try:
        dest = await _audience(room)
        if dest == []:
            return
        await lk.room.send_data(
            lk_api.SendDataRequest(
                room=room,
                data=payload,
                kind=lk_api.DataPacket.Kind.RELIABLE,
                topic=TOPIC,
                destination_identities=list(dest or []),
            )
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("assistant: chat-refetch to %s failed: %s", room, exc)
    finally:
        await lk.aclose()


async def _flush(room: str) -> None:
    try:
        while room in _dirty:
            _dirty.discard(room)
            await _send_refetch(room)
            await asyncio.sleep(COALESCE_S)
    finally:
        _pending.pop(room, None)


def chat_changed(room: str | None) -> None:
    """Tell every participant to pull chat changes. Never raises; callable
    from sync code running inside the event loop thread or outside it."""
    if not room:
        return
    _dirty.add(room)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop (sync test path): readers poll on their own
    if room not in _pending or _pending[room].done():
        _pending[room] = loop.create_task(_flush(room))


async def set_room_state(room: str, state: dict | None) -> None:
    """Write (or clear, with None) `metadata.assistant`. Never raises."""

    def change(md: dict) -> bool | None:
        if state is None:
            if "assistant" not in md:
                return False
            md.pop("assistant", None)
            return None
        if md.get("assistant") == state:
            return False
        md["assistant"] = state
        return None

    lk = livekit_api()
    try:
        await patch_room_metadata(lk, room, change)
    except Exception as exc:  # noqa: BLE001
        log.warning("assistant: room metadata for %s failed: %s", room, exc)
    finally:
        await lk.aclose()
