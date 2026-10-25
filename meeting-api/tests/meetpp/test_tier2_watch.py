"""Tier-2 outage alert: one email when meetpp-speech has been down for 15
minutes, one when it is back (2026-10-19..25 it was down unnoticed)."""
from __future__ import annotations

import asyncio

import pytest

from app.meetpp import tier2_watch
from app.meetpp.tier2_watch import Tier2Watch

MIN = 60.0


def test_alerts_once_after_15_minutes_down_then_recovers():
    w = Tier2Watch()
    assert w.observe("down", 0) is None
    assert w.observe("down", 14 * MIN) is None
    assert w.observe("down", 15 * MIN) == "down"
    w.alerted = True
    assert w.observe("down", 60 * MIN) is None  # one alert per outage
    assert w.observe("up", 61 * MIN) == "recovered"
    assert w.down_since is None and not w.alerted


def test_short_blips_and_unknown_states_do_not_alert():
    w = Tier2Watch()
    w.observe("down", 0)
    assert w.observe("up", 10 * MIN) is None  # back before the alert: no email
    assert w.observe("down", 11 * MIN) is None and w.down_since == 11 * MIN
    assert w.observe(None, 20 * MIN) is None  # agent unreachable keeps the clock
    assert w.observe("down", 26 * MIN) == "down"
    off = Tier2Watch()
    assert off.observe("off", 0) is None and off.observe("off", 99 * MIN) is None  # not configured


def test_unsent_alert_is_retried_next_tick():
    w = Tier2Watch()
    w.observe("down", 0)
    assert w.observe("down", 15 * MIN) == "down"
    assert w.observe("down", 16 * MIN) == "down"  # caller left alerted False: send failed


@pytest.fixture
def wired(monkeypatch):
    state = {"tier2": "down"}
    sent: list[dict] = []

    class FakeAgent:
        async def health(self):
            return None if state["tier2"] is None else {"ok": True, "tier2": state["tier2"]}

    async def fake_send(**kw):
        sent.append(kw)
        return True

    monkeypatch.setattr(tier2_watch.agent, "client", FakeAgent())
    monkeypatch.setattr(tier2_watch, "watch", Tier2Watch())
    monkeypatch.setattr(tier2_watch, "_admin_emails", lambda: ["admin@example.test"])
    monkeypatch.setattr("app.services.email.send_email", fake_send)
    return state, sent


def test_check_emails_admins_on_outage_and_recovery(wired):
    state, sent = wired
    t0 = 1_793_000_000.0
    assert asyncio.run(tier2_watch.check(t0)) is None
    assert asyncio.run(tier2_watch.check(t0 + 15 * MIN)) == "down"
    assert asyncio.run(tier2_watch.check(t0 + 16 * MIN)) is None
    state["tier2"] = "up"
    assert asyncio.run(tier2_watch.check(t0 + 40 * MIN)) == "recovered"
    assert [m["subject"] for m in sent] == [
        "Meet++: Mac Studio transcription is down",
        "Meet++: Mac Studio transcription is back",
    ]
    assert sent[0]["to"] == ["admin@example.test"]
    assert "15 min" in sent[0]["text"] and "install.sh --launchd" in sent[0]["text"]
    assert "about 40 min" in sent[1]["text"]


def test_admin_emails_are_enabled_platform_admins_with_an_address():
    from app.db import SessionLocal
    from app.models import User

    with SessionLocal() as db:
        db.add_all([
            User(kind="native", email="tier2-admin@example.test", is_platform_admin=True),
            User(kind="sso", external_id="tier2-admin-no-mail", is_platform_admin=True),
            User(kind="native", email="tier2-disabled@example.test", is_platform_admin=True, is_disabled=True),
            User(kind="native", email="tier2-user@example.test"),
        ])
        db.commit()
    got = [e for e in tier2_watch._admin_emails() if e.startswith("tier2-")]
    assert got == ["tier2-admin@example.test"]
