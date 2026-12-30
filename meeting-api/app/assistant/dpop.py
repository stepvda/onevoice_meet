"""DPoP (RFC 9449) proofs signed by meeting-api itself.

The delegated One Voice token the inviter obtains for the assistant is bound
(`cnf.jkt`) to a P-256 key that meeting-api generates per assistant session
and never lets out of its memory. Every call to One Voice carries a fresh
proof signed with that key, so the token is worthless to anyone who only
sees the token — another participant's browser, a log line, the agent.
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_json(obj: dict) -> str:
    return b64u(json.dumps(obj, separators=(",", ":"), sort_keys=False).encode("utf-8"))


def normalize_htu(url: str) -> str:
    """Scheme + authority (default port dropped) + path; no query/fragment —
    the same normalisation One Voice applies (utils/dpop._normalize_htu)."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    if scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]
    elif scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    return urlunsplit((scheme, netloc, parts.path, "", ""))


def ath_of(access_token: str) -> str:
    return b64u(hashlib.sha256(access_token.encode("ascii")).digest())


@dataclass
class DPoPKey:
    """One ES256 key pair. `jkt` is the RFC 7638 thumbprint the delegated
    token is bound to."""

    private_key: ec.EllipticCurvePrivateKey = field(
        default_factory=lambda: ec.generate_private_key(ec.SECP256R1())
    )

    @property
    def public_jwk(self) -> dict:
        nums = self.private_key.public_key().public_numbers()
        return {
            "kty": "EC",
            "crv": "P-256",
            "x": b64u(nums.x.to_bytes(32, "big")),
            "y": b64u(nums.y.to_bytes(32, "big")),
        }

    @property
    def jkt(self) -> str:
        jwk = self.public_jwk
        canonical = json.dumps(
            {"crv": jwk["crv"], "kty": jwk["kty"], "x": jwk["x"], "y": jwk["y"]},
            separators=(",", ":"),
        )
        return b64u(hashlib.sha256(canonical.encode("utf-8")).digest())

    def proof(self, method: str, url: str, access_token: str | None = None, *, now: float | None = None) -> str:
        header = {"typ": "dpop+jwt", "alg": "ES256", "jwk": self.public_jwk}
        payload: dict = {
            "jti": str(uuid.uuid4()),
            "htm": method.upper(),
            "htu": normalize_htu(url),
            "iat": int(now if now is not None else time.time()),
        }
        if access_token:
            payload["ath"] = ath_of(access_token)
        signing_input = f"{_b64u_json(header)}.{_b64u_json(payload)}"
        der = self.private_key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return f"{signing_input}.{b64u(sig)}"
