from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # LiveKit
    livekit_api_key: str
    livekit_api_secret: str
    livekit_ws_url: str = "wss://meet.witysk.org/rtc"
    livekit_webhook_key: str
    # Internal URL used by meeting-api to call LiveKit's server API.
    # With network_mode: host, LiveKit listens on the host at 7880.
    livekit_server_url: str = "http://host.docker.internal:7880"

    # PiP compositor service (a separate Docker container running
    # Puppeteer + Chromium). meeting-api POSTs to it whenever a meeting
    # toggles `pip_enabled`. Reachable via Docker DNS within the
    # internal bridge network.
    compositor_url: str = "http://compositor:8090"

    # meeting-api
    meeting_api_port: int = 8080
    database_url: str = "sqlite:////var/lib/meet/meet.db"
    recordings_dir: str = "/var/lib/meet/recordings"
    # Playlist MP4s for in-meeting playback, laid out as
    # <playback_dir>/<meeting_id>/<item_id>.mp4. Previously derived from
    # `recordings_dir`'s parent, which silently pinned it to /var/lib/meet.
    # Explicit now so the (large) playlist library can sit on its own volume —
    # production sets PLAYBACK_DIR=/mnt/video1/meetvideos in `.env`. Must be
    # mounted into the meeting-api container at the same absolute path.
    playback_dir: str = "/var/lib/meet/playback"
    branding_dir: str = "/var/lib/meet/branding"
    branding_max_bytes: int = 2 * 1024 * 1024  # 2 MB cap for upload
    chat_attachments_dir: str = "/var/lib/meet/chat-attachments"
    chat_attachment_max_bytes: int = 5 * 1024 * 1024  # 5 MB cap per image
    facepics_dir: str = "/var/lib/meet/facepics"
    facepic_max_bytes: int = 5 * 1024 * 1024  # 5 MB
    # HMAC key for voucher codes. Set to a long random string in .env. Vouchers
    # issued before this key was set become un-redeemable, which is the
    # intended behaviour if the key is rotated.
    voucher_signing_key: str = ""
    # one.witysk.org user_ids that can issue / list vouchers. Hard-coded by spec.
    voucher_admin_user_ids: list[str] = ["1", "404"]

    # Platform admins — emails that get is_platform_admin=True on first sight.
    # Re-applied on every startup, so adding a new email here promotes any
    # already-existing user with that email next time the API restarts. Match
    # is case-insensitive. Set as a comma-separated list in `.env`.
    platform_admin_emails: list[str] = [
        "stephane@stepvda.com",
        "david.iorlano@pm.me",
    ]

    # ─── IDS / IP blocking ──────────────────────────────────────────────
    ids_enabled: bool = True
    # Auth-failure brute force: N failures from the same IP within the window
    # → temp-block that IP for `ids_temp_block_minutes`.
    ids_brute_force_threshold: int = 10
    ids_brute_force_window_seconds: int = 300
    # 2FA brute force is tighter — successful password but failing 2FA codes.
    ids_twofa_brute_force_threshold: int = 5
    ids_twofa_brute_force_window_seconds: int = 300
    # Path scanning — many 404s in a row (probing for endpoints).
    ids_path_scan_threshold: int = 30
    ids_path_scan_window_seconds: int = 60
    ids_temp_block_minutes: int = 30
    # Cap the in-memory event ring (per-IP). Older events evicted FIFO. Keeps
    # memory bounded under flooding without losing the most recent signals.
    ids_max_events_per_ip: int = 200

    # PayPal billing — set these in `.env` from the PayPal Business account's
    # Developer dashboard. Plan and prices are spec'd by the operator:
    #   €2 / month  (recurring subscription) — `paypal_plan_id_monthly`
    #   €20 / year  (one-shot Order)         — handled inline at checkout
    paypal_client_id: str = ""
    paypal_client_secret: str = ""
    # Sandbox: api-m.sandbox.paypal.com / Live: api-m.paypal.com
    paypal_api_base: str = "https://api-m.paypal.com"
    paypal_plan_id_monthly: str = ""
    paypal_plan_id_annual: str = ""
    # Webhook ID (from the PayPal dashboard) — used to verify incoming
    # webhook signatures. If empty, signature checks are skipped (insecure;
    # only acceptable in dev / sandbox).
    paypal_webhook_id: str = ""
    # One-shot prices + currency. Monthly = bill-once (2€, 30 days, no
    # auto-renewal — the alternative to subscribing). Annual = 20€, 365 days.
    paypal_monthly_price: str = "2.00"
    paypal_annual_price: str = "20.00"
    paypal_annual_currency: str = "EUR"
    paypal_monthly_currency: str = "EUR"
    recording_retention_days: int = 30
    # When the filesystem holding `recordings_dir` reaches this fraction of
    # capacity, the oldest completed recordings are deleted to make room.
    recording_disk_cap_ratio: float = 0.90
    # Override default 720p30 H.264 Main encoding with 1080p30. Enable only if
    # the egress container has the CPU headroom (≈1 extra core).
    recording_preset_1080p: bool = False

    # JWT — HS256 shared secret, matching one.witysk.org.
    jwt_secret_key: str
    jwt_algorithm: str = "HS256"
    jwt_audience: str = "meet.witysk.org"
    # one.witysk.org's JWKS (its ES256 public keys). During the HS256→ES256
    # migration the decoder verifies ES256 SSO tokens against these and keeps
    # verifying HS256 (pre-migration SSO tokens + meet-native tokens) against the
    # shared secret. Meet-native tokens ALWAYS stay HS256 (minted locally).
    onevoice_jwks_url: str = "https://one.witysk.org/.well-known/jwks.json"

    # ─── One Voice Mail integration (docs/MAIL_INTEGRATION.md) ─────────────
    # Mail mints ES256 tokens (audience `meet`) for its users and calls the
    # API with them; the SPA is embedded in Mail's Meet page. MAIL_ISSUER is
    # Mail's JWT issuer (e.g. https://mail.witysk.org); empty turns the
    # integration off, and such tokens are refused like any unknown ES256 one.
    mail_issuer: str = ""
    # Mail's JWKS. Empty = `<MAIL_ISSUER>/.well-known/jwks.json`.
    mail_jwks_url: str = ""
    mail_audience: str = "meet"
    # Meet → Mail webhook for Meet++ status changes and draft agendas of
    # meetings created by Mail (HMAC-SHA256 with the shared secret). Either
    # empty = no webhooks; Mail still polls, so a lost webhook only delays.
    mail_webhook_url: str = ""
    mail_webhook_secret: str = ""
    # Origins allowed to embed the SPA (comma-separated), served unauthenticated
    # by GET /api/v1/embed/config. Caddy's MEET_FRAME_ANCESTORS must allow the
    # same origins or the browser refuses the frame.
    embed_parent_origins: str = ""

    # coturn
    turn_host: str = "turn.witysk.org"
    turn_static_auth_secret: str = ""
    turn_ttl_seconds: int = 3600

    # Redis
    redis_url: str = "redis://redis:6379/0"

    # Rate limit
    anon_token_rate_per_hour: int = 30

    # Public URL (for join links in responses)
    public_url: str = "https://meet.witysk.org"

    # --- On Demand social link previews --------------------------------------
    # The built SPA shell (`index.html`) is mounted read-only here so
    # meeting-api can inject per-video Open Graph / Twitter meta tags into
    # the very same HTML the browser boots. See docker-compose volumes.
    frontend_dir: str = "/srv/frontend"
    # Cache for generated poster/GIF/clip previews. Small files; pruned to
    # `on_demand_preview_cache_max_bytes` after each generation.
    on_demand_preview_dir: str = "/var/lib/meet/previews"
    on_demand_preview_cache_max_bytes: int = 2 * 1024 * 1024 * 1024  # 2 GiB
    # Operator kill-switch for the preview encoders. When false, poster
    # requests get the Pillow placeholder card and GIF/clip return 503 —
    # no ffmpeg is spawned. Set ON_DEMAND_PREVIEWS_ENABLED=false and
    # restart meeting-api if preview generation ever misbehaves on a busy
    # host.
    on_demand_previews_enabled: bool = True
    # Frame grabbed for the og:image card (seconds into the video).
    on_demand_poster_time_seconds: float = 5.0
    # `summary_large_image` works everywhere. Set to `player` once
    # meet.witysk.org is whitelisted for X/Twitter player cards — the
    # twitter:player iframe tags are emitted either way.
    on_demand_twitter_card: str = "summary_large_image"

    # --- Live HLS for the TI-TV public channel -------------------------------
    # The mobile apps need a *castable / backgroundable* live stream, which the
    # WebRTC public room can't provide. When the public channel whose slug is
    # `titv_public_slug` is streaming, its RoomCompositeEgress also writes an
    # HLS output (segments + a sliding-window live playlist) under
    # `<recordings_dir>/hls/<slug>/`, served by Caddy at
    # `<public_url>/hls/<slug>/live.m3u8`. Reuses the composite's encoded frames
    # (no second encode) so the extra cost is roughly one more muxer.
    titv_public_slug: str = "titv"
    hls_enabled: bool = True
    hls_segment_seconds: int = 6          # per-segment length (latency vs. request rate)
    hls_retention_seconds: int = 180      # prune .ts segments older than this (disk cap)
    # If a streaming egress hasn't touched its live.m3u8 in this many seconds,
    # the watchdog restarts it. Must be longer than hls_segment_seconds * 5
    # (enough segments to ride through a transient pipeline pause) but short
    # enough to catch a deadlocked egress before viewers notice.
    hls_watchdog_stale_seconds: int = 30
    # The watchdog starts no egress (a Chrome + encoder, ~1 GB RAM) while the
    # host has less memory available than this: on 2026-10-14 its restarts
    # during an OOM added three composites and froze the box. It still stops
    # a stale egress, and starts one once memory is back.
    egress_start_min_available_mb: int = 1024

    # Resend (email). Source the key from one.witysk.org's RESEND_API_KEY.
    # `from_email` follows onevoice's convention (FROM_EMAIL env var); supports
    # the standard "Display Name <addr@domain>" format.
    resend_api_key: str = ""
    from_email: str = "meet@witysk.org"
    invite_reply_to: str = ""

    # YouTube — manual per-recording publish.
    # OAuth2 desktop client; obtain refresh_token via a one-time flow.
    youtube_client_id: str = ""
    youtube_client_secret: str = ""
    youtube_refresh_token: str = ""
    youtube_default_privacy: str = "unlisted"  # public | unlisted | private

    # YouTube Live (per-meeting OAuth + Data API automation). Reuses
    # `youtube_client_id` / `youtube_client_secret` above as the OAuth
    # client; each meeting owner connects their own channel through the
    # browser. Redirect URI must match what's registered in Google Cloud
    # Console for the same client. Default works for the production host;
    # override in `.env` for dev (e.g. http://localhost:5173/api/v1/...).
    youtube_oauth_redirect_uri: str = ""
    # Default broadcast settings used when Meet provisions broadcasts on
    # the owner's behalf. Privacy mirrors `youtube_default_privacy` unless
    # overridden here. Title/description templates can include
    # `{meeting_title}` which is substituted at provision time.
    youtube_live_default_title: str = "{meeting_title} — Live"
    youtube_live_default_description: str = ""
    # Default for managed-mode broadcasts. `public` so the broadcast
    # surfaces on the channel's /live page, in YouTube search, and in
    # subscriber feeds — the host-facing intent for "go live". Keep it
    # decoupled from `youtube_default_privacy` (which governs the
    # recording-upload flow and stays "unlisted" by default).
    youtube_live_default_privacy: str = "public"
    # Hard rotation point. YouTube cuts broadcasts at 12h; we rotate
    # earlier so the next broadcast is bound and live before the old
    # one is forced complete. 11h30m is a safe margin.
    youtube_broadcast_rotate_after_seconds: int = 11 * 3600 + 30 * 60

    # whisper.cpp server — self-hosted free transcription of completed
    # recordings. Set to empty to disable the transcript pipeline entirely.
    # The default points to the sidecar container defined in docker-compose.
    whisper_url: str = "http://whisper:8080/inference"

    # ─── Meet++ (AI-led meeting organisation) ──────────────────────────────
    # Global kill switch. When false the button is hidden, starts are
    # rejected and running sessions are stopped gracefully.
    meetpp_enabled: bool = False
    # JSON list of owner subs allowed to use Meet++ (empty = all owners).
    meetpp_pilot_owner_subs: list[str] = []
    # Concurrent CPU-STT sessions the host can sustain.
    meetpp_max_active_sessions: int = 1
    # HMAC secret shared with meetpp-agent for internal ingest calls.
    meetpp_internal_secret: str = ""
    # meetpp-agent session API (Docker-internal).
    meetpp_agent_url: str = "http://meetpp-agent:8091"
    # Uploads, attachments, outputs, TTS cache.
    meetpp_data_dir: str = "/var/lib/meet/meetpp"
    meetpp_upload_max_bytes: int = 10 * 1024 * 1024
    meetpp_upload_max_pages: int = 50
    # Spoken language, prompts, minutes, report and TTS are English only in
    # Release 1.1 (FDD v3.1 §15.1 Q9).
    meetpp_languages: list[str] = ["en"]
    meetpp_default_mode: str = "lead"
    # LiveKit URL the agent joins over the Docker network (like egress).
    meetpp_agent_ws_url: str = "ws://host.docker.internal:7880"
    # Informational only: tier-2 speech service configured on the agent.
    meetpp_speech_enabled: bool = False
    # Interpretation cadence (FDD §8.1): tick every N s when there is new
    # speech; N s of already-processed speech is resent as context.
    meetpp_tick_seconds: int = 12
    meetpp_context_seconds: int = 90
    # Per-utterance audio (MEETPP_DATA_DIR/<sid>/audio/) is deleted at publish;
    # unpublished sessions are purged after this many days.
    meetpp_audio_retention_days: int = 7
    # Kokoro voice for announcements (synthesised on the Mac Studio).
    meetpp_tts_voice: str = "am_michael"
    # Tier-2 final pass: how long finalisation waits for the agent.
    meetpp_final_pass_timeout_seconds: int = 300

    # ─── Printable meeting report identity (minutes PDF header/footer) ────
    meetpp_org_name: str = "TI One Voice vzw"
    meetpp_org_tagline: str = "Non-profit association under Belgian law (vzw)"
    meetpp_org_seat: str = "Van Volxemlaan 208 bus 31, 1190 Brussels, Belgium"
    # Leave empty to omit the corresponding line from the report header.
    meetpp_org_enterprise: str = ""
    meetpp_org_rpr: str = ""
    meetpp_org_email: str = "info@witysk.org"
    meetpp_org_website: str = "https://one.witysk.org"
    meetpp_org_iban: str = ""
    # Optional notice block under the identity (e.g. PROVISIONAL). Empty = none.
    meetpp_report_notice: str = ""
    # Input-token budget per session-hour (FDD §8.8). When exceeded, ticks
    # slow down to one per 30 s instead of stopping.
    meetpp_max_tokens_per_hour: int = 3_000_000
    meetpp_transcript_retention_days: int = 30
    meetpp_upload_retention_days: int = 90
    # Debug only: store raw prompts for 7 days.
    meetpp_log_prompts: bool = False
    # Meeting-creation right + pilot gating are re-checked server-side.
    meetpp_invite_max_recipients: int = 50

    # LLM gateway (OpenAI-compatible chat completions). Empty key = captions
    # only. The server-side key is distinct from the developers'
    # DEEPSEEK_API_KEY used by the offline translation scripts.
    llm_base_url: str = "https://api.deepseek.com"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_model_final: str = "deepseek-chat"
    llm_provider_label: str = "DeepSeek API (outside the EU)"
    llm_timeout_seconds: float = 45.0
    llm_max_retries: int = 2

    # ─── Meet AI assistant (docs/AI_ASSISTANT.md) ──────────────────────────
    # Kill switch. Off: no Invite button, invites refused, a running assistant
    # is stopped at its next heartbeat. Chat protection (room token) is on
    # regardless.
    assistant_enabled: bool = False
    # JSON list of meeting-owner subs allowed to have the assistant (empty =
    # every meeting).
    assistant_pilot_owner_subs: list[str] = []
    # The name it answers to by voice (LIS-2) and the name in People / chat.
    assistant_wake_name: str = "Chatbot"
    assistant_display_name: str = "Chatbot (AI assistant)"
    # TI One Voice backend, server to server (delegated session, assistant
    # API). One Voice is the only party that mints the delegated token.
    onevoice_api_url: str = "https://one.witysk.org"
    # Speech output (ANS-4..6): a setting, not code. engine "kokoro" =
    # meetpp-speech on the Mac Studio; "qwen3-tts" = the One Voice AI gateway.
    assistant_tts_engine: str = "kokoro"
    assistant_tts_voice: str = "am_michael"
    # Hard rule (spec §2): every model call stays on our own hardware. Any AI
    # URL the assistant is configured with must have one of these hosts, or
    # the function that needs it is refused (and the chat says so).
    assistant_local_ai_hosts: list[str] = [
        "one.witysk.org", "10.88.0.2", "127.0.0.1", "localhost",
        "host.docker.internal", "macstudio.local",
    ]
    # Transcript self-correction (TRA-6..10): the local model through the One
    # Voice AI gateway. Empty base URL = reuse LLM_BASE_URL (if it is local).
    assistant_correction_enabled: bool = True
    assistant_llm_base_url: str = ""
    assistant_llm_api_key: str = ""
    assistant_llm_model: str = ""
    # An invite that never got its delegated token is dropped after this.
    assistant_pending_timeout_seconds: int = 180
    # Upper bound on one assistant session (the delegation's own cap rules).
    assistant_max_hours: float = 12.0
    # Time zone for the TI Assistant's dates and the downloaded transcript
    # when the browser does not say.
    assistant_timezone: str = "Europe/Brussels"
    # Chat-history page size (SEC-4).
    chat_page_size: int = 1000

    # STT configuration handed to meetpp-agent (also read there).
    stt_model: str = "small"
    stt_degrade_model: str = "base"
    stt_threads: int = 2
    stt_compute_type: str = "int8"

    @property
    def mail_issuer_normalised(self) -> str:
        return (self.mail_issuer or "").strip().rstrip("/")

    @property
    def mail_jwks_endpoint(self) -> str:
        return (self.mail_jwks_url or "").strip() or f"{self.mail_issuer_normalised}/.well-known/jwks.json"

    @property
    def embed_parent_origin_list(self) -> list[str]:
        return [o.strip().rstrip("/") for o in (self.embed_parent_origins or "").split(",") if o.strip()]


settings = Settings()
