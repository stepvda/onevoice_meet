"""The inviter's delegated One Voice session, held in meeting-api's memory
only (SEC-1, SEC-2).

Per assistant session: the DPoP key the token is bound to and the current
delegated access token. Nothing here is written to the database, a log line,
the chat or the agent. A meeting-api restart loses it, which ends the
assistant (the inviter invites again) — the safe failure mode.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from app.assistant.dpop import DPoPKey


@dataclass
class Delegation:
    assistant_id: str
    key: DPoPKey = field(default_factory=DPoPKey)
    token: str | None = None
    token_exp: float = 0.0
    delegation_id: str | None = None
    sub: str | None = None
    created: float = field(default_factory=time.time)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def __repr__(self) -> str:  # never print the token
        return f"Delegation(assistant_id={self.assistant_id!r}, delegation_id={self.delegation_id!r}, has_token={self.token is not None})"

    @property
    def jkt(self) -> str:
        return self.key.jkt

    def seconds_left(self, now: float | None = None) -> float:
        return self.token_exp - (now if now is not None else time.time())


_store: dict[str, Delegation] = {}


def create(assistant_id: str) -> Delegation:
    d = Delegation(assistant_id=assistant_id)
    _store[assistant_id] = d
    return d


def get(assistant_id: str) -> Delegation | None:
    return _store.get(assistant_id)


def attach(assistant_id: str, token: str, exp: float, delegation_id: str | None, sub: str) -> Delegation | None:
    d = _store.get(assistant_id)
    if d is None:
        return None
    d.token, d.token_exp, d.delegation_id, d.sub = token, float(exp), delegation_id, sub
    return d


def drop(assistant_id: str) -> Delegation | None:
    return _store.pop(assistant_id, None)


def clear() -> None:  # tests
    _store.clear()
