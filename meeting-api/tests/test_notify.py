"""The chat-refetch hint reaches the meeting from async and sync endpoints.

FastAPI runs a plain `def` endpoint (a transcript line, a correction, a
notice) in a worker thread, where no event loop runs: the hint must still go
out, or the chat never shows the new row (the live line then waits for it in
vain and goes).
"""
import asyncio

import anyio

from app.assistant import notify


def _capture(monkeypatch) -> list[str]:
    sent: list[str] = []

    async def fake_send(room: str) -> None:
        sent.append(room)

    monkeypatch.setattr(notify, "_send_refetch", fake_send)
    return sent


def test_refetch_from_the_event_loop(monkeypatch):
    sent = _capture(monkeypatch)

    async def main():
        notify.chat_changed("notify-loop")
        await asyncio.sleep(0.05)

    asyncio.run(main())
    assert sent == ["notify-loop"]


def test_refetch_from_a_sync_endpoint_worker_thread(monkeypatch):
    sent = _capture(monkeypatch)

    async def main():
        await anyio.to_thread.run_sync(notify.chat_changed, "notify-thread")
        await asyncio.sleep(0.05)

    asyncio.run(main())
    assert sent == ["notify-thread"]


def test_lines_close_together_are_coalesced(monkeypatch):
    sent = _capture(monkeypatch)

    async def main():
        for _ in range(3):
            await anyio.to_thread.run_sync(notify.chat_changed, "notify-burst")
        await asyncio.sleep(notify.COALESCE_S * 3)

    asyncio.run(main())
    assert 1 <= sent.count("notify-burst") <= 2


def test_no_loop_at_all_does_nothing(monkeypatch):
    sent = _capture(monkeypatch)
    notify.chat_changed("notify-none")  # a plain thread, no loop: no error
    assert sent == []
