"""
LiveKit server-side helpers: token minting and admin API calls.

Tokens are JWTs signed with LIVEKIT_API_SECRET. They carry a VideoGrant that
tells the LiveKit server what this participant is allowed to do inside a room.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha1
import hmac
import base64

from livekit import api

from app.config import settings


def _token() -> api.AccessToken:
    return api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)


def mint_participant_token(
    *,
    room_name: str,
    identity: str,
    display_name: str,
    is_owner: bool,
    metadata: dict | None = None,
    ttl_hours: int = 6,
    allow_screenshare: bool = True,
) -> str:
    grants = api.VideoGrants(
        room_join=True,
        room=room_name,
        can_publish=True,
        can_publish_data=True,
        can_subscribe=True,
        can_update_own_metadata=True,
        room_admin=is_owner,
    )
    # Owners always keep full publish rights. For everyone else, when the
    # meeting forbids participant screenshare, restrict publishable sources
    # to camera + microphone so the LiveKit server refuses any screenshare
    # publish attempt at the SFU layer (not just a hidden UI button).
    if not is_owner and not allow_screenshare:
        grants.can_publish_sources = ["camera", "microphone"]
    tok = (
        _token()
        .with_identity(identity)
        .with_name(display_name)
        .with_grants(grants)
        .with_ttl(timedelta(hours=ttl_hours))
    )
    if metadata:
        import json

        tok = tok.with_metadata(json.dumps(metadata))
    return tok.to_jwt()


COMPOSITE_IDENTITY_PREFIX = "composite-"


def mint_composite_token(
    *,
    room_name: str,
    ttl_hours: int = 12,
) -> str:
    """Token for the compositor service. It connects as
    `composite-<room_name>` (one per room, by construction), subscribes
    to every track, draws a PiP composition onto a canvas, and publishes
    the canvas back to the room as a new participant track via the
    LiveKit JS SDK.

    `hidden=False` because we WANT every other client to be able to
    subscribe to the composite's published tracks. The compositor is
    filtered out of the in-meeting participants panel by the SPA on
    identity-prefix match, not by LiveKit-level hiding (hidden
    participants' published tracks aren't distributed).

    `can_publish_sources` restricts the compositor to publishing screen
    + microphone — a safety rail in case the page is ever loaded by
    something other than our trusted Puppeteer.
    """
    identity = f"{COMPOSITE_IDENTITY_PREFIX}{room_name}"
    grants = api.VideoGrants(
        room_join=True,
        room=room_name,
        can_publish=True,
        can_publish_data=False,
        can_subscribe=True,
        can_update_own_metadata=False,
        room_admin=False,
        hidden=False,
    )
    # Restrict to screen + microphone sources. The composite is published
    # under Track.Source.ScreenShare so clients can treat it like a
    # screenshare (same priority in the spotlight ladder).
    grants.can_publish_sources = ["screen_share", "screen_share_audio"]
    return (
        _token()
        .with_identity(identity)
        .with_name("Composite")
        .with_grants(grants)
        .with_ttl(timedelta(hours=ttl_hours))
        .to_jwt()
    )


def mint_viewer_token(
    *,
    room_name: str,
    identity: str,
    display_name: str,
    ttl_hours: int = 6,
) -> str:
    """Subscribe-only token for the public-page viewer.

    `hidden=True` keeps the viewer out of the in-meeting participant panel
    and they don't count against `max_participants`. They can subscribe to
    audio + video tracks but cannot publish anything (no mic, no camera,
    no data channel, no screenshare). Used for the unlimited-viewer
    /public/<slug> page.
    """
    grants = api.VideoGrants(
        room_join=True,
        room=room_name,
        can_publish=False,
        can_publish_data=False,
        can_subscribe=True,
        can_update_own_metadata=False,
        room_admin=False,
        hidden=True,
    )
    return (
        _token()
        .with_identity(identity)
        .with_name(display_name)
        .with_grants(grants)
        .with_ttl(timedelta(hours=ttl_hours))
        .to_jwt()
    )


def mint_agent_token(
    *,
    room_name: str,
    identity: str,
    ttl_hours: int = 12,
) -> str:
    """Token for the Meet++ agent: hidden, subscribe-only, no publish rights.

    Hidden participants do not appear in participant lists and their published
    tracks (there are none) are not distributed, so ParticipantsPanel needs no
    change.
    """
    grants = api.VideoGrants(
        room_join=True,
        room=room_name,
        can_publish=False,
        can_publish_data=False,
        can_subscribe=True,
        can_update_own_metadata=False,
        room_admin=False,
        hidden=True,
    )
    return (
        _token()
        .with_identity(identity)
        .with_name("Meet++")
        .with_grants(grants)
        .with_ttl(timedelta(hours=ttl_hours))
        .to_jwt()
    )


ASSISTANT_IDENTITY_PREFIX = "ai-assistant-"


def mint_assistant_token(
    *,
    room_name: str,
    identity: str,
    display_name: str,
    ttl_hours: int = 13,
) -> str:
    """Token for the Meet AI assistant (docs/AI_ASSISTANT.md): a VISIBLE
    participant (INV-5) that subscribes to every microphone and publishes
    one audio track (its voice) and data. No camera, no screen, no admin.
    The participant metadata marks it as an AI so every client can badge it.
    """
    import json

    grants = api.VideoGrants(
        room_join=True,
        room=room_name,
        can_publish=True,
        can_publish_data=True,
        can_subscribe=True,
        can_update_own_metadata=False,
        room_admin=False,
        hidden=False,
    )
    grants.can_publish_sources = ["microphone"]
    return (
        _token()
        .with_identity(identity)
        .with_name(display_name)
        .with_grants(grants)
        .with_metadata(json.dumps({"kind": "ai_assistant"}))
        .with_ttl(timedelta(hours=ttl_hours))
        .to_jwt()
    )


def livekit_api() -> "api.LiveKitAPI":
    """
    Returns an async LiveKit server-API client. Intended for phase 7+ when
    moderation endpoints actually call the SFU. Callers must `await client.aclose()`.
    """
    return api.LiveKitAPI(
        url=settings.livekit_server_url,
        api_key=settings.livekit_api_key,
        api_secret=settings.livekit_api_secret,
    )


def short_lived_turn_credentials(user_label: str) -> dict | None:
    """
    Generate RFC 5766 REST API-compatible short-lived TURN credentials for
    coturn. Returns None if TURN_STATIC_AUTH_SECRET is not configured.

    Usage on the client:
        iceServers: [
          { urls: ['turn:turn.witysk.org:3478?transport=udp',
                   'turns:turn.witysk.org:5349?transport=tcp'],
            username: <returned username>,
            credential: <returned credential> }
        ]
    """
    if not settings.turn_static_auth_secret:
        return None
    expiry = int((datetime.now(timezone.utc) + timedelta(seconds=settings.turn_ttl_seconds)).timestamp())
    username = f"{expiry}:{user_label}"
    digest = hmac.new(
        settings.turn_static_auth_secret.encode("utf-8"),
        username.encode("utf-8"),
        sha1,
    ).digest()
    credential = base64.b64encode(digest).decode("ascii")
    return {
        "username": username,
        "credential": credential,
        "ttl": settings.turn_ttl_seconds,
        "urls": [
            f"turn:{settings.turn_host}:3478?transport=udp",
            f"turn:{settings.turn_host}:3478?transport=tcp",
            f"turns:{settings.turn_host}:5349?transport=tcp",
        ],
    }
