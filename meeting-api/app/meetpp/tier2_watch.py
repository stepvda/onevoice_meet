"""Tier-2 outage alert (meetpp-speech on the Mac Studio).

The agent health-checks tier 2 every 30 s and reports up/down/off in its
/health. A scheduler job reads that every minute and emails the platform
admins once tier 2 has been down for 15 minutes, and again when it is back.
From 2026-10-19 to 25 its install directory was gone and nobody noticed:
three meetings ran on tier 1 alone, the last one looping for minutes.

State lives in this process (meeting-api runs one): after a restart during
an outage the alert is sent again 15 minutes later.
"""
from __future__ import annotations

import html
import logging
import time
from datetime import datetime, timezone

from app.meetpp import agent

log = logging.getLogger("app.meetpp")

ALERT_AFTER_S = 15 * 60


class Tier2Watch:
    """Turns the agent's tier-2 state, sampled over time, into one "down"
    alert per outage and a "recovered" note after an alerted outage."""

    def __init__(self, alert_after_s: float = ALERT_AFTER_S) -> None:
        self.alert_after_s = alert_after_s
        self.down_since: float | None = None
        self.alerted = False

    def observe(self, state: str | None, now: float) -> str | None:
        if state is None:  # agent unreachable: tier 2 unknown, keep the clock
            return None
        if state != "down":
            recovered = self.alerted and state == "up"
            self.down_since, self.alerted = None, False
            return "recovered" if recovered else None
        if self.down_since is None:
            self.down_since = now
        if not self.alerted and now - self.down_since >= self.alert_after_s:
            return "down"  # until the caller marks it sent
        return None


watch = Tier2Watch()


def _admin_emails() -> list[str]:
    from app.db import SessionLocal
    from app.models import User

    with SessionLocal() as db:
        rows = (
            db.query(User.email)
            .filter(User.is_platform_admin.is_(True), User.is_disabled.is_(False), User.email.isnot(None))
            .all()
        )
    return sorted({r.email for r in rows if r.email})


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _message(event: str, down_since: float, now: float) -> tuple[str, str]:
    minutes = round((now - down_since) / 60)
    if event == "recovered":
        return (
            "Meet++: Mac Studio transcription is back",
            f"meetpp-speech on the Mac Studio answers the agent's health checks again "
            f"(down since {_utc(down_since)}, about {minutes} min).\n\n"
            "New utterances get large-v3-turbo again. Meetings held during the outage keep "
            "their live-quality transcript.",
        )
    return (
        "Meet++: Mac Studio transcription is down",
        f"meetpp-speech on the Mac Studio has not answered the agent's health checks since "
        f"{_utc(down_since)} ({minutes} min).\n\n"
        "Until it is back, Meet++ meetings run on the small live model on turn alone: "
        "lower-quality captions and no refined transcript after the meeting.\n\n"
        "On the Mac Studio:\n"
        "  launchctl print gui/$(id -u)/org.witysk.meetpp-speech | grep 'last exit'\n"
        "  tail ~/Library/Logs/meetpp-speech.log\n"
        "  cd ~/meetpp-speech && ./install.sh --launchd   # reinstall / restart\n\n"
        "You get one more email when it recovers.",
    )


async def _notify(event: str, down_since: float, now: float) -> bool:
    from app.services.email import send_email

    to = _admin_emails()
    if not to:
        log.warning("MEETPP_TIER2_ALERT %s: no platform admin has an email address", event)
        return True  # nobody to tell; do not retry every minute
    subject, text = _message(event, down_since, now)
    body = f'<pre style="white-space:pre-wrap;font-family:system-ui,sans-serif;line-height:1.4;">{html.escape(text)}</pre>'
    return await send_email(to=to, subject=subject, html=body, text=text)


async def check(now: float | None = None) -> str | None:
    """One watchdog tick. Returns the event emailed ("down"/"recovered"), if any."""
    health = await agent.client.health()
    state = health.get("tier2") if health else None
    now = time.time() if now is None else now
    before = watch.down_since  # observe() clears it on recovery
    event = watch.observe(state, now)
    if event is None:
        return None
    since = watch.down_since or before or now
    log.warning("MEETPP_TIER2_ALERT %s (down since %s)", event, _utc(since))
    sent = await _notify(event, since, now)
    if event == "down":
        watch.alerted = sent
    return event if sent else None
