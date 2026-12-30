"""meeting-api's signature on a delegation request (SEC-2).

The inviter's browser asks One Voice for the delegated session (same-origin,
through the SSO iframe). What it asks for — this room, this inviter, and the
key the token must be bound to — is a short-lived ES256 JWS signed here.
One Voice checks it against the public key published at
`/api/v1/assistant/jwks.json` before minting, so the token can only be
bound to a key meeting-api holds: a script injected into a Meet page cannot
obtain a delegated token for a key of its own.

The private key is created on first use under MEETPP_DATA_DIR/assistant/
(mode 0600) and never leaves meeting-api. Nothing here is a One Voice token.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from jose import jwt

from app.config import settings

REQUEST_AUDIENCE = "https://one.witysk.org/meet-assistant"
REQUEST_TTL_S = 180
_lock = threading.Lock()
_cache: dict = {}


def _path() -> Path:
    return Path(settings.meetpp_data_dir) / "assistant" / "request-signing-key.pem"


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _load() -> tuple[str, dict, str]:
    """(private PEM, public JWK, kid)"""
    with _lock:
        if _cache.get("path") == str(_path()):
            return _cache["pem"], _cache["jwk"], _cache["kid"]
        p = _path()
        if p.is_file():
            pem = p.read_text()
            key = serialization.load_pem_private_key(pem.encode(), password=None)
        else:
            key = ec.generate_private_key(ec.SECP256R1())
            pem = key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            ).decode()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(pem)
            os.replace(tmp, p)
        nums = key.public_key().public_numbers()
        jwk = {"kty": "EC", "crv": "P-256", "x": _b64u(nums.x.to_bytes(32, "big")), "y": _b64u(nums.y.to_bytes(32, "big"))}
        canon = json.dumps({"crv": jwk["crv"], "kty": jwk["kty"], "x": jwk["x"], "y": jwk["y"]}, separators=(",", ":"))
        kid = _b64u(hashlib.sha256(canon.encode()).digest())[:16]
        jwk = {**jwk, "kid": kid, "use": "sig", "alg": "ES256"}
        _cache.update(path=str(p), pem=pem, jwk=jwk, kid=kid)
        return pem, jwk, kid


def jwks() -> dict:
    return {"keys": [_load()[1]]}


def sign_request(*, sub: str, room: str, meeting_title: str, jkt: str, assistant_id: str, inviter_identity: str) -> str:
    pem, _jwk, kid = _load()
    now = int(time.time())
    claims = {
        "iss": settings.public_url.rstrip("/"),
        "aud": REQUEST_AUDIENCE,
        "typ": "meet-assistant-request",
        "sub": str(sub),
        "room": room,
        "title": (meeting_title or "")[:200],
        "jkt": jkt,
        "aid": assistant_id,
        "identity": inviter_identity,
        "iat": now,
        "exp": now + REQUEST_TTL_S,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(claims, pem, algorithm="ES256", headers={"kid": kid, "typ": "JWT"})
