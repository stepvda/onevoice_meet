"""MEETPP_SPEECH_LOCAL_BIND: a second listener for callers on this Mac (the AI gateway).

The Mac can't reach its own WireGuard address (macOS sends the connect into the tunnel), so the
gateway needs 127.0.0.1. The second listener is optional: if it can't bind, Meet's listener serves
alone.
"""

from __future__ import annotations

import socket

import pytest

import meetpp_speech.__main__ as entry
from meetpp_speech.config import Settings


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def captured(monkeypatch):
    """Run main() up to uvicorn: record the sockets it would serve, close them after."""
    seen: dict = {}

    def fake_run(self, sockets=None):
        seen["sockets"] = list(sockets or [])

    monkeypatch.setattr(entry.uvicorn.Server, "run", fake_run)
    monkeypatch.setattr(entry, "create_app", lambda settings: object())
    monkeypatch.setattr(entry.time, "sleep", lambda s: None)   # no 5 s waits between attempts
    for k in ("MEETPP_SPEECH_BIND", "MEETPP_SPEECH_LOCAL_BIND", "MEETPP_SPEECH_PORT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("MEETPP_SPEECH_SECRET", "x" * 40)
    yield seen
    for s in seen.get("sockets", []):
        s.close()


def test_settings_read_the_local_bind(monkeypatch):
    monkeypatch.setenv("MEETPP_SPEECH_SECRET", "x" * 40)
    monkeypatch.setenv("MEETPP_SPEECH_LOCAL_BIND", " 127.0.0.1 ")
    assert Settings.from_env().local_bind == "127.0.0.1"
    monkeypatch.delenv("MEETPP_SPEECH_LOCAL_BIND")
    assert Settings.from_env().local_bind == ""


def test_main_serves_both_addresses(monkeypatch, captured):
    port = _free_port()
    # Two addresses this test machine has: "localhost" resolves the same, so use ::1 when there is v6.
    try:
        with socket.socket(socket.AF_INET6) as s6:
            s6.bind(("::1", 0))
        main_addr = "::1"
    except OSError:
        pytest.skip("no IPv6 loopback to stand in for the WireGuard address")
    monkeypatch.setenv("MEETPP_SPEECH_BIND", main_addr)
    monkeypatch.setenv("MEETPP_SPEECH_LOCAL_BIND", "127.0.0.1")
    monkeypatch.setenv("MEETPP_SPEECH_PORT", str(port))
    assert entry.main() == 0
    names = sorted(s.getsockname()[0] for s in captured["sockets"])
    assert names == ["127.0.0.1", "::1"]
    assert all(s.getsockname()[1] == port for s in captured["sockets"])


def test_a_taken_local_port_leaves_the_main_listener_serving(monkeypatch, captured, caplog):
    port = _free_port()
    try:
        with socket.socket(socket.AF_INET6) as s6:
            s6.bind(("::1", 0))
    except OSError:
        pytest.skip("no IPv6 loopback to stand in for the WireGuard address")
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", port))
    blocker.listen()
    try:
        monkeypatch.setenv("MEETPP_SPEECH_BIND", "::1")
        monkeypatch.setenv("MEETPP_SPEECH_LOCAL_BIND", "127.0.0.1")
        monkeypatch.setenv("MEETPP_SPEECH_PORT", str(port))
        with caplog.at_level("WARNING", logger="meetpp_speech"):
            assert entry.main() == 0
    finally:
        blocker.close()
    assert [s.getsockname()[0] for s in captured["sockets"]] == ["::1"]
    assert "serving on ::1 only" in caplog.text


def test_no_local_bind_means_one_listener(monkeypatch, captured):
    monkeypatch.setenv("MEETPP_SPEECH_BIND", "127.0.0.1")
    monkeypatch.setenv("MEETPP_SPEECH_PORT", str(_free_port()))
    assert entry.main() == 0
    assert len(captured["sockets"]) == 1
