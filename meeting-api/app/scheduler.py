import asyncio
import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.routes.recordings import cleanup_expired_recordings, enforce_disk_cap

log = logging.getLogger(__name__)

scheduler = BackgroundScheduler(timezone="UTC")


def _retention_job() -> None:
    count = cleanup_expired_recordings()
    log.info("retention job deleted %d expired recordings", count)


def _meetpp_retention_job() -> None:
    from app.meetpp.retention import run_retention

    result = run_retention()
    log.info(
        "meetpp retention: audio_dirs=%d segments=%d documents=%d llm_calls=%d tts_files=%d",
        result.get("audio_dirs", 0),
        result.get("segments", 0),
        result.get("documents", 0),
        result.get("llm_calls", 0),
        result.get("tts_files", 0),
    )


def _disk_cap_job() -> None:
    result = enforce_disk_cap()
    log.info(
        "disk-cap job: deleted=%d freed=%d before=%.2f after=%.2f cap=%.2f",
        result.get("deleted", 0),
        result.get("freed_bytes", 0),
        result.get("before_ratio", 0),
        result.get("after_ratio", 0),
        result.get("cap", 0),
    )
    # Piggyback on the disk-cap job to evict stale "What's up next" slides.
    try:
        from app.services.whats_next_slide import evict_stale_slides
        removed = evict_stale_slides()
        if removed:
            log.info("whats_next: evicted %d stale slide(s)", removed)
    except Exception:
        log.exception("whats_next: evict_stale_slides failed")


def _youtube_supervisor_job() -> None:
    """Tick the YouTube Live supervisor: provision broadcasts, rotate at
    the 12h cap, transition `ready→live` once bytes arrive, poll viewer
    counts. See app/services/youtube_live.py:supervise_all for details."""
    from app.db import SessionLocal
    from app.services.youtube_live import supervise_all

    async def _run() -> int:
        with SessionLocal() as db:
            return await supervise_all(db)

    try:
        changes = asyncio.run(_run())
    except Exception:
        log.exception("youtube supervisor job failed")
        return
    if changes:
        log.info("youtube supervisor: %d change(s)", changes)


def _playback_watchdog_job() -> None:
    # Recovers playlist playback when a LiveKit ingress handler dies
    # without firing the `ingress_ended` webhook (e.g. GStreamer SIGTRAP
    # on a malformed video stream). Without this, the playlist stalls
    # silently on the dead ingress for hours.
    from app.db import SessionLocal
    from app.services.playback_mgr import watchdog_check_stale_ingresses

    async def _run() -> int:
        with SessionLocal() as db:
            return await watchdog_check_stale_ingresses(db)

    try:
        recovered = asyncio.run(_run())
    except Exception:
        log.exception("playback watchdog job failed")
        return
    if recovered:
        log.info("playback watchdog: recovered %d stalled ingress(es)", recovered)


def _hls_segment_prune_job() -> None:
    """Delete TI-TV HLS `.ts` segments older than `hls_retention_seconds`.

    LiveKit's sliding-window *live* playlist references only the newest few
    segments but never deletes the old ones, so without this the HLS dir grows
    unbounded and fills the disk. Retention (default 180s) is far larger than
    the live window (a handful of 6s segments), so in-use segments are never
    touched. Playlists (`.m3u8`) are left alone — tiny and rewritten by egress.

    Safety guard: if the live playlist's mtime is older than
    `hls_watchdog_stale_seconds`, we skip pruning entirely. Deleting segments
    while the egress pipeline is stalled would leave a playlist that references
    non-existent files, turning the HLS stream from "stale" into "404 broken".
    The watchdog restarts the egress first; pruning resumes once the watchdog
    revives the pipeline and segments are flowing again.
    """
    import os
    import time

    from app.config import settings

    if not settings.hls_enabled:
        return
    hls_root = os.path.join(settings.recordings_dir, "hls")
    if not os.path.isdir(hls_root):
        return

    # Check if the live playlist is fresh before pruning. A stalled egress
    # means the playlist still references old segments — deleting them would
    # break the stream completely rather than just leaving it stale.
    live_m3u8 = os.path.join(hls_root, settings.titv_public_slug, "live.m3u8")
    if os.path.isfile(live_m3u8):
        playlist_age = time.time() - os.path.getmtime(live_m3u8)
        if playlist_age > settings.hls_watchdog_stale_seconds:
            return

    cutoff = time.time() - settings.hls_retention_seconds
    removed = 0
    for dirpath, _dirs, files in os.walk(hls_root):
        for name in files:
            if not name.endswith(".ts"):
                continue
            path = os.path.join(dirpath, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
                    removed += 1
            except OSError:
                pass
    if removed:
        log.info("hls prune: deleted %d stale segment(s)", removed)


def _hls_egress_watchdog_job() -> None:
    """Detect stalled HLS egresses and restart them.

    When the LiveKit egress pipeline deadlocks (e.g. all RTMP destinations
    disconnect simultaneously and the internal Goroutine coordination
    freezes), it stops writing HLS segments but stays registered as
    ``egress_active`` — the meeting-api never receives an ``egress_ended``
    webhook, so the stream appears "running" forever while viewers see a
    frozen/broken playlist.

    This watchdog monitors the mtime of each active HLS meeting's live
    playlist. If a playlist hasn't been touched in
    ``hls_watchdog_stale_seconds`` and the meeting still thinks it's
    streaming, we call ``reconcile_egress`` to stop the dead egress and
    start a fresh one — the same thing a human operator would do by
    toggling Start/Stop twice in the dashboard.
    """
    import asyncio
    import os
    import time

    from app.config import settings
    from app.db import SessionLocal
    from app.models import Meeting
    from app.services.egress_mgr import (
        LIVESTREAM_DESTINATIONS,
        egress_lock,
        host_mem_available_mb,
        reconcile_egress_locked,
    )

    if not settings.hls_enabled:
        return

    async def _run() -> int:
        with SessionLocal() as db:
            # Do NOT filter on livestream_egress_id here: when a dead egress
            # is reaped, the egress_ended webhook nulls the pointer — the
            # old filter then dropped the meeting from consideration and
            # the stream stayed down until a human noticed (this orphaned
            # the TITV simulcast for two days in Aug 2026). "Streaming
            # desired" is instead derived from the per-destination toggles;
            # to intentionally stop the 24/7 stream, disable those.
            candidates = db.query(Meeting).filter(
                Meeting.public_slug == settings.titv_public_slug,
            ).all()

            restarted = 0
            for m in candidates:
                want_stream = any(
                    bool(getattr(m, dest[1], False))
                    for dest in LIVESTREAM_DESTINATIONS
                )
                if not want_stream:
                    continue
                try:
                    if await _hls_watchdog_check(db, m):
                        restarted += 1
                except Exception:
                    log.exception(
                        "hls watchdog: failed to restart egress for %s",
                        m.room_name,
                    )
            return restarted

    async def _hls_watchdog_check(db, m) -> bool:
        live_m3u8 = os.path.join(
            settings.recordings_dir, "hls", m.public_slug, "live.m3u8"
        )
        # Decide and act under the meeting's egress lock, on the pointer as
        # it is now: a manual stop→start or a playlist layout switch that
        # ran between our read and our start used to leave two egresses
        # streaming, one of them untracked.
        async with egress_lock(m.id):
            db.commit()
            db.refresh(m)
            if m.livestream_egress_id is None:
                log.warning(
                    "hls watchdog: streaming desired for %s but no egress"
                    " is running — starting a fresh one",
                    m.room_name,
                )
            else:
                if not os.path.isfile(live_m3u8):
                    return False
                age = time.time() - os.path.getmtime(live_m3u8)
                if age <= settings.hls_watchdog_stale_seconds:
                    return False
                log.warning(
                    "hls watchdog: egress %s stale for %.0fs (live.m3u8 age), restarting",
                    m.livestream_egress_id,
                    age,
                )
                # A stale playlist usually means the handler died without
                # LiveKit noticing (container recreation, hard kill): the
                # egress stays registered as active, reconcile_egress sees
                # no transition to make, and the "restart" loops as a
                # no-op forever. Force-stop the registration (best-effort
                # — it is often already dead) and clear the pointer so
                # the reconcile below starts a genuinely new egress. If the
                # handler is in fact alive and the stop failed, the orphan
                # reaper stops it once it is untracked.
                try:
                    from livekit import api as lkapi

                    from app.livekit_client import livekit_api

                    lk = livekit_api()
                    try:
                        await lk.egress.stop_egress(
                            lkapi.StopEgressRequest(
                                egress_id=m.livestream_egress_id
                            )
                        )
                    finally:
                        await lk.aclose()
                except Exception as exc:  # unknown/already-ended egress — that's the point
                    log.info(
                        "hls watchdog: stopping stale %s failed (%s)",
                        m.livestream_egress_id,
                        exc,
                    )
                m.livestream_egress_id = None
                db.commit()
            available = host_mem_available_mb()
            if available is not None and available < settings.egress_start_min_available_mb:
                log.error(
                    "hls watchdog: only %d MB of memory available (< %d) — not"
                    " starting an egress for %s until memory is back",
                    available,
                    settings.egress_start_min_available_mb,
                    m.room_name,
                )
                return False
            await reconcile_egress_locked(
                m,
                want_file=False,
                want_stream=True,
                layout=None,
                user_sub="hls_watchdog",
                db=db,
            )
        log.info(
            "hls watchdog: restarted egress for %s, new egress_id=%s",
            m.room_name,
            m.livestream_egress_id,
        )
        return True

    restarted = asyncio.run(_run())
    if restarted:
        log.info("hls watchdog: restarted %d stalled egress(es)", restarted)


def _egress_orphan_reaper_job() -> None:
    """Stop TI-TV egresses that the database doesn't track. Racing egress
    restarts used to leave them streaming for days (three on 2026-10-14, each
    a Chrome + encoder) until the host ran out of memory. Its own job so slow
    stops of dead LiveKit registrations never delay the HLS watchdog."""
    from app.config import settings
    from app.db import SessionLocal
    from app.models import Meeting
    from app.services.egress_mgr import reap_orphan_egresses

    async def _run() -> int:
        stopped = 0
        with SessionLocal() as db:
            for m in db.query(Meeting).filter(Meeting.public_slug == settings.titv_public_slug).all():
                try:
                    stopped += len(await reap_orphan_egresses(db, m))
                except Exception:
                    log.exception("egress reaper failed for %s", m.room_name)
        return stopped

    stopped = asyncio.run(_run())
    if stopped:
        log.warning("egress reaper: stopped %d untracked egress(es)", stopped)


def _meetpp_tier2_watch_job() -> None:
    """Email the platform admins when tier-2 transcription (meetpp-speech on
    the Mac Studio) has been down for 15 minutes, and when it is back."""
    from app.config import settings
    from app.meetpp import tier2_watch

    if settings.meetpp_enabled:
        asyncio.run(tier2_watch.check())


def start() -> None:
    if scheduler.running:
        return
    # 03:00 UTC — delete recordings past their 30-day expiry.
    scheduler.add_job(
        _retention_job,
        CronTrigger(hour=3, minute=0),
        id="retention_cleanup",
        replace_existing=True,
    )
    # 03:30 UTC — Meet++ retention: unpublished sessions' audio (7 days),
    # transcript segments, uploaded PDFs, LLM call metadata and the TTS cache.
    scheduler.add_job(
        _meetpp_retention_job,
        CronTrigger(hour=3, minute=30),
        id="meetpp_retention",
        replace_existing=True,
    )
    # Every hour — evict oldest recordings if disk usage exceeds
    # `recording_disk_cap_ratio` (0.90).
    scheduler.add_job(
        _disk_cap_job,
        CronTrigger(minute=15),
        id="disk_cap_enforcement",
        replace_existing=True,
    )
    # Every 30s — recover playlist playback if the current LiveKit
    # ingress has died without firing its `ingress_ended` webhook.
    scheduler.add_job(
        _playback_watchdog_job,
        IntervalTrigger(seconds=30),
        id="playback_watchdog",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    # YouTube Live supervisor — runs at the same cadence as the playback
    # watchdog. Provisioning is no-op when no meetings are in API mode,
    # so the cost when unused is one cheap SELECT per minute.
    scheduler.add_job(
        _youtube_supervisor_job,
        IntervalTrigger(seconds=30),
        id="youtube_supervisor",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    # Every 60s — prune stale TI-TV HLS `.ts` segments so the live stream's
    # local storage can't grow unbounded. No-op when HLS is disabled or idle.
    scheduler.add_job(
        _hls_segment_prune_job,
        IntervalTrigger(seconds=60),
        id="hls_segment_prune",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    # Every 15s — detect stalled HLS egresses (live.m3u8 not being updated)
    # and auto-restart them. Faster than the prune job so the watchdog has a
    # chance to revive the pipeline before pruning deletes referenced segments.
    scheduler.add_job(
        _hls_egress_watchdog_job,
        IntervalTrigger(seconds=15),
        id="hls_egress_watchdog",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    # Every 60s — stop TI-TV egresses nothing tracks (see the job).
    scheduler.add_job(
        _egress_orphan_reaper_job,
        IntervalTrigger(seconds=60),
        id="egress_orphan_reaper",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    # Every 60s — Meet++ tier-2 outage alert (see the job).
    scheduler.add_job(
        _meetpp_tier2_watch_job,
        IntervalTrigger(seconds=60),
        id="meetpp_tier2_watch",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()


def stop() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
