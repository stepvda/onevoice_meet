"""Meet AI assistant: chat protection, invite → delegated session → join,
DPoP proofs, answers, corrections, End meeting purge, the local-only rule."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import time
import uuid

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from jose import jwk as jose_jwk
from jose import jwt

from app.assistant import agent as agent_mod
from app.assistant import ask, cards, correction, delegation, dpop, localonly, notify, onevoice
from app.assistant import service as svc
from app.config import settings
from app.db import SessionLocal, engine
from app.livekit_client import mint_participant_token
from app.meetpp.auth import internal_signature
from app.models import AssistantSession, Base, ChatMessage, Meeting


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(bind=engine)
    from app.db import lightweight_migrate

    lightweight_migrate()
    yield


# ─── fakes ────────────────────────────────────────────────────────────────


class FakeAgent:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.ok = True
        self.running: list[str] = []

    async def start(self, payload):
        self.calls.append(("start", payload))
        if self.ok:
            self.running.append(payload["assistant_id"])
            return True, None
        return False, "agent down"

    async def stop(self, aid):
        self.calls.append(("stop", aid))
        if aid in self.running:
            self.running.remove(aid)
        return True

    async def question(self, aid, payload):
        self.calls.append(("question", payload))
        return True

    async def patch(self, aid, payload):
        return True

    async def health(self):
        return {"assistant_sessions": [{"assistant_id": a} for a in self.running]}


class OneVoiceKey:
    """A stand-in for One Voice's ES256 signing key and JWKS."""

    def __init__(self) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
        self.pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        self.kid = uuid.uuid4().hex
        public = jose_jwk.construct(self.pem, "ES256").public_key().to_dict()
        self.jwks = [{**public, "kid": self.kid, "use": "sig"}]

    def token(self, **claims) -> str:
        base = {
            "sub": "42",
            "aud": "meet-assistant",
            "type": "meet_assistant",
            "did": "d-" + uuid.uuid4().hex[:12],
            "exp": int(time.time()) + 900,
            "iat": int(time.time()),
        }
        base.update(claims)
        return jwt.encode(base, self.pem, algorithm="ES256", headers={"kid": self.kid})


@pytest.fixture
def env(monkeypatch, tmp_path):
    fa = FakeAgent()
    ov = OneVoiceKey()
    meta: list[tuple[str, dict | None]] = []
    refetch: list[str] = []

    async def _set_state(room, state):
        meta.append((room, state))

    monkeypatch.setattr(svc, "agent_client", fa)
    monkeypatch.setattr(agent_mod, "client", fa)
    monkeypatch.setattr(notify, "set_room_state", _set_state)
    monkeypatch.setattr(notify, "chat_changed", lambda room: refetch.append(room))
    monkeypatch.setattr("app.auth._onevoice_jwks", lambda: ov.jwks)
    monkeypatch.setattr(settings, "assistant_enabled", True)
    monkeypatch.setattr(settings, "assistant_pilot_owner_subs", [])
    monkeypatch.setattr(settings, "meetpp_internal_secret", "internal-secret")
    monkeypatch.setattr(settings, "meetpp_data_dir", str(tmp_path))

    async def _revoke(d):
        return True

    async def _present(room):
        return None

    monkeypatch.setattr(onevoice, "revoke", _revoke)
    monkeypatch.setattr(svc, "_present_identities", _present)

    async def _names(room):
        return ["Chair Person", "Bea Guest"]

    monkeypatch.setattr(ask, "_participant_names", _names)
    svc._runtime.clear()
    delegation.clear()

    class E:
        pass

    e = E()
    e.agent, e.ov, e.meta, e.refetch = fa, ov, meta, refetch
    yield e
    delegation.clear()


@pytest.fixture
def api(env):
    from fastapi.testclient import TestClient

    from app.main import app

    async def _noop():
        return None

    from app.meetpp.runtime import runtime as mrt

    orig_start, orig_svc_start = mrt.start, svc.start
    mrt.start = _noop
    svc.start = _noop
    try:
        with TestClient(app) as c:
            yield c
    finally:
        mrt.start = orig_start
        svc.start = orig_svc_start


@pytest.fixture
def meeting():
    from ulid import ULID

    db = SessionLocal()
    try:
        m = Meeting(
            id=str(ULID()), room_name=f"room-{str(ULID()).lower()}", display_title="Riverside board",
            owner_user_id="42", owner_name="Chair Person", owner_email="chair@example.org", cohost_user_ids='["43"]',
        )
        db.add(m)
        db.commit()
        db.refresh(m)
        return m
    finally:
        db.close()


def room(m: Meeting, identity: str, name: str, owner: bool = False) -> dict:
    return {"X-Meet-Room-Token": mint_participant_token(room_name=m.room_name, identity=identity, display_name=name, is_owner=owner)}


def user_jwt(sub: str) -> dict:
    t = jwt.encode({"sub": sub, "email": f"u{sub}@example.com", "type": "access"}, os.environ["JWT_SECRET_KEY"], algorithm="HS256")
    return {"Authorization": f"Bearer {t}"}


def internal(path: str, body: dict | None, method: str = "POST") -> tuple[bytes, dict]:
    raw = json.dumps(body).encode() if body is not None else b""
    ts = str(int(time.time()))
    sig = internal_signature(ts, method, path, raw)
    h = {"X-Meetpp-Timestamp": ts, "X-Meetpp-Signature": sig}
    if body is not None:
        h["Content-Type"] = "application/json"
    return raw, h


def invite(api, env, m: Meeting) -> str:
    h = {**room(m, "user-42", "Chair Person", owner=True), **user_jwt("42")}
    r = api.post(f"/api/v1/rooms/{m.room_name}/assistant/prepare", headers=h)
    assert r.status_code == 200, r.text
    p = r.json()
    tok = env.ov.token(room=m.room_name, cnf={"jkt": p["dpop_jkt"]})
    r = api.post(
        f"/api/v1/rooms/{m.room_name}/assistant/activate",
        headers=room(m, "user-42", "Chair Person", owner=True),
        json={"assistant_id": p["assistant_id"], "access_token": tok},
    )
    assert r.status_code == 200, r.text
    return p["assistant_id"]


# ─── SEC-3/4: the chat needs a room token; the sender comes from it ───────


def test_chat_requires_room_token_and_takes_sender_from_it(api, env, meeting):
    base = f"/api/v1/rooms/{meeting.room_name}/chat"
    assert api.get(base).status_code == 401
    assert api.post(base, json={"message": "hi"}).status_code == 401
    other = mint_participant_token(room_name="some-other-room", identity="anon-1", display_name="X", is_owner=False)
    assert api.get(base, headers={"X-Meet-Room-Token": other}).status_code in (401, 403)
    h = room(meeting, "anon-ABC", "Bea Guest")
    r = api.post(base, headers=h, json={"message": "hello", "sender_identity": "user-42", "sender_name": "Chair Person"})
    assert r.status_code == 201, r.text
    assert r.json()["sender_identity"] == "anon-ABC" and r.json()["sender_name"] == "Bea Guest"
    hist = api.get(f"{base}/history?limit=5000", headers=h).json()
    assert [x["message"] for x in hist["messages"]] == ["hello"] and hist["has_more"] is False
    assert hist["messages"][0]["kind"] == "chat"


def test_chat_keeps_working_past_the_room_tokens_lifetime(api, env, meeting):
    from datetime import timedelta

    from livekit import api as lk_api

    from app.config import settings as s

    def token(hours_ago: float) -> str:
        t = (
            lk_api.AccessToken(s.livekit_api_key, s.livekit_api_secret)
            .with_identity("anon-long")
            .with_name("Long Meeting")
            .with_grants(lk_api.VideoGrants(room_join=True, room=meeting.room_name))
            .with_ttl(timedelta(hours=-hours_ago))
        )
        return t.to_jwt()

    url = f"/api/v1/rooms/{meeting.room_name}/chat/history"
    assert api.get(url, headers={"X-Meet-Room-Token": token(2)}).status_code == 200
    assert api.get(url, headers={"X-Meet-Room-Token": token(19)}).status_code == 401


def test_history_pages_by_at_most_1000(api, env, meeting):
    db = SessionLocal()
    try:
        for i in range(1005):
            db.add(ChatMessage(meeting_id=meeting.id, sender_identity="anon-x", sender_name="X", message=f"m{i}"))
        db.commit()
    finally:
        db.close()
    h = room(meeting, "anon-x", "X")
    first = api.get(f"/api/v1/rooms/{meeting.room_name}/chat/history?limit=5000", headers=h).json()
    assert len(first["messages"]) == 1000 and first["has_more"] is True
    older = api.get(
        f"/api/v1/rooms/{meeting.room_name}/chat/history?before_id={first['messages'][0]['id']}", headers=h
    ).json()
    assert len(older["messages"]) == 5 and older["has_more"] is False


# ─── INV: invite, delegated session, join, leave ──────────────────────────


def test_only_a_signed_in_inviter_can_invite(api, env, meeting):
    url = f"/api/v1/rooms/{meeting.room_name}/assistant/prepare"
    r = api.post(url, headers=room(meeting, "anon-1", "Guest"))
    assert r.status_code == 403 and "TI One Voice" in r.json()["detail"]
    # Signed in, but in the meeting under another identity.
    r = api.post(url, headers={**room(meeting, "anon-1", "Guest"), **user_jwt("42")})
    assert r.status_code == 403
    # Switch off: no assistant.
    settings.assistant_enabled = False
    try:
        r = api.post(url, headers={**room(meeting, "user-42", "Chair"), **user_jwt("42")})
        assert r.status_code == 404
    finally:
        settings.assistant_enabled = True


def test_invite_activate_status_and_one_per_meeting(api, env, meeting):
    aid = invite(api, env, meeting)
    start = env.agent.calls[0][1]
    assert start["assistant_id"] == aid and start["identity"].startswith("ai-assistant-")
    assert "access_token" not in json.dumps(start) and env.ov.pem not in json.dumps(start)
    # The delegated token never reaches the agent.
    assert delegation.get(aid).token not in json.dumps(start)
    st = api.get(f"/api/v1/rooms/{meeting.room_name}/assistant", headers=room(meeting, "anon-2", "Bea")).json()
    assert st["active"] is True and st["session"]["wake_name"] == "Chatbot"
    assert st["had_assistant"] is True  # END-2: the End dialog offers the download
    # Before entry (no token): only that it is there and the notice.
    pre = api.get(f"/api/v1/rooms/{meeting.room_name}/assistant").json()
    assert pre["active"] is True and "transcribed" in pre["notice"] and "identity" not in json.dumps(pre)
    # TRA-14: the lobby marks the notice as seen for this session only.
    assert pre["session"]["id"] == aid and "had_assistant" not in pre
    assert env.meta[-1][1]["status"] == "active"
    # The joined notice is in the chat.
    h = room(meeting, "anon-2", "Bea")
    msgs = api.get(f"/api/v1/rooms/{meeting.room_name}/chat/history", headers=h).json()["messages"]
    assert msgs[-1]["kind"] == "notice" and "joined" in msgs[-1]["message"]
    # Q-3: one per meeting.
    r = api.post(
        f"/api/v1/rooms/{meeting.room_name}/assistant/prepare",
        headers={**room(meeting, "user-43", "Co Host"), **user_jwt("43")},
    )
    assert r.status_code == 409


def test_delegation_request_is_signed_by_meeting_api(api, env, meeting):
    h = {**room(meeting, "user-42", "Chair Person"), **user_jwt("42")}
    p = api.post(f"/api/v1/rooms/{meeting.room_name}/assistant/prepare", headers=h).json()
    keys = api.get("/api/v1/assistant/jwks.json").json()["keys"]
    assert len(keys) == 1 and "d" not in keys[0]
    claims = jwt.decode(p["request"], keys[0], algorithms=["ES256"], audience="https://one.witysk.org/meet-assistant")
    assert claims["sub"] == "42" and claims["room"] == meeting.room_name and claims["jkt"] == p["dpop_jkt"]
    assert claims["aid"] == p["assistant_id"] and claims["exp"] - claims["iat"] <= 180


def test_activate_refuses_a_token_for_another_key_room_or_user(api, env, meeting):
    h = {**room(meeting, "user-42", "Chair"), **user_jwt("42")}
    p = api.post(f"/api/v1/rooms/{meeting.room_name}/assistant/prepare", headers=h).json()
    url = f"/api/v1/rooms/{meeting.room_name}/assistant/activate"
    rh = room(meeting, "user-42", "Chair")
    for bad in (
        env.ov.token(room=meeting.room_name, cnf={"jkt": "not-our-key"}),
        env.ov.token(room="another-room", cnf={"jkt": p["dpop_jkt"]}),
        env.ov.token(sub="99", room=meeting.room_name, cnf={"jkt": p["dpop_jkt"]}),
        env.ov.token(room=meeting.room_name, cnf={"jkt": p["dpop_jkt"]}, aud="mail"),
        env.ov.token(room=meeting.room_name, cnf={"jkt": p["dpop_jkt"]}, type="access"),
        env.ov.token(room=meeting.room_name, cnf={"jkt": p["dpop_jkt"]}, exp=int(time.time()) - 120),
    ):
        r = api.post(url, headers=rh, json={"assistant_id": p["assistant_id"], "access_token": bad})
        assert r.status_code == 401, r.text
    # Only the inviter completes the invite.
    good = env.ov.token(room=meeting.room_name, cnf={"jkt": p["dpop_jkt"]})
    r = api.post(url, headers=room(meeting, "user-43", "Co"), json={"assistant_id": p["assistant_id"], "access_token": good})
    assert r.status_code == 403
    assert env.agent.calls == []


def test_remove_by_inviter_or_host_only(api, env, meeting):
    aid = invite(api, env, meeting)
    url = f"/api/v1/rooms/{meeting.room_name}/assistant"
    assert api.delete(url, headers=room(meeting, "anon-9", "Guest")).status_code == 403
    r = api.delete(url, headers=room(meeting, "user-43", "Co Host"))
    assert r.status_code == 200 and r.json() == {"removed": True}
    assert ("stop", aid) in env.agent.calls and delegation.get(aid) is None
    assert env.meta[-1] == (meeting.room_name, None)
    msgs = api.get(f"/api/v1/rooms/{meeting.room_name}/chat/history", headers=room(meeting, "anon-9", "G")).json()["messages"]
    assert "removed by Co Host" in msgs[-1]["message"] and "transcript stays" in msgs[-1]["message"]


def test_inviter_leaving_stops_it_after_grace(api, env, meeting):
    aid = invite(api, env, meeting)
    asyncio.run(svc.on_participant_left(meeting.room_name, "anon-someone", grace_s=0))
    assert svc.live_session_id(aid) == aid
    asyncio.run(svc.on_participant_left(meeting.room_name, "user-42", grace_s=0))
    assert svc.live_session_id(aid) is None


# ─── DPoP proofs (SEC-2) ──────────────────────────────────────────────────


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def test_dpop_proof_is_a_valid_es256_jws_bound_to_the_token():
    k = dpop.DPoPKey()
    token = "header.payload.sig"
    proof = k.proof("POST", "https://one.witysk.org/api/chatbot/chat/stream?x=1#frag", token)
    h64, p64, s64 = proof.split(".")
    header, payload = json.loads(_b64d(h64)), json.loads(_b64d(p64))
    assert header["typ"] == "dpop+jwt" and header["alg"] == "ES256" and "d" not in header["jwk"]
    assert payload["htm"] == "POST" and payload["htu"] == "https://one.witysk.org/api/chatbot/chat/stream"
    assert payload["ath"] == base64.urlsafe_b64encode(hashlib.sha256(token.encode()).digest()).rstrip(b"=").decode()
    sig = _b64d(s64)
    der = encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
    pub = ec.EllipticCurvePublicNumbers(
        int.from_bytes(_b64d(header["jwk"]["x"]), "big"), int.from_bytes(_b64d(header["jwk"]["y"]), "big"), ec.SECP256R1()
    ).public_key()
    pub.verify(der, f"{h64}.{p64}".encode(), ec.ECDSA(hashes.SHA256()))
    # RFC 7638 thumbprint.
    j = header["jwk"]
    canon = json.dumps({"crv": j["crv"], "kty": j["kty"], "x": j["x"], "y": j["y"]}, separators=(",", ":"))
    assert k.jkt == base64.urlsafe_b64encode(hashlib.sha256(canon.encode()).digest()).rstrip(b"=").decode()
    d = delegation.Delegation("x")
    d.token = "secret-delegated-token"
    assert "secret-delegated-token" not in repr(d)


# ─── answers (ANS-1, LIS-4, LIS-7, CAP cards) ─────────────────────────────


def test_typed_question_gets_a_streamed_answer_with_cards(api, env, meeting, monkeypatch):
    aid = invite(api, env, meeting)
    seen: dict = {}

    async def fake_stream(assistant_id, path, body, **kw):
        seen["path"], seen["body"] = path, body
        for piece in ["The budget is ", "approved. ", "See [PREVIEW_DOC:documents:12:Budget 2027] ", "for details, ",
                      "and [link](https://x.org)."]:
            yield piece

    async def fake_json(assistant_id, method, path, **kw):
        return {"id": 77} if path == "chatbot/conversations" else None

    monkeypatch.setattr(onevoice, "stream_events", fake_stream)
    monkeypatch.setattr(onevoice, "request_json", fake_json)
    h = room(meeting, "anon-5", "Bea Guest")
    r = api.post(f"/api/v1/rooms/{meeting.room_name}/chat", headers=h, json={"message": "Is the budget approved?"})
    qid = r.json()["id"]
    assert ("question", {"message_id": qid, "identity": "anon-5", "name": "Bea Guest", "text": "Is the budget approved?"}) in env.agent.calls
    # The agent asks; it gets speakable text, sentence by sentence.
    path = f"/api/v1/internal/assistant/{aid}/ask"
    raw, hh = internal(path, {"identity": "anon-5", "name": "Bea Guest", "text": "Is the budget approved?", "source": "chat", "message_id": qid})
    with api.stream("POST", path, content=raw, headers=hh) as resp:
        assert resp.status_code == 200
        events = [json.loads(line[5:]) for line in resp.iter_lines() if line.startswith("data:")]
    texts = [e["text"] for e in events if e["type"] == "text"]
    assert events[0]["type"] == "start" and events[-1]["type"] == "done"
    spoken = " ".join(texts)
    assert "approved" in spoken and "PREVIEW" not in spoken and "https" not in spoken and "link" in spoken
    assert seen["path"] == "chatbot/chat/stream" and seen["body"]["voice_mode"] is True
    assert seen["body"]["message"].startswith("Bea Guest (typed in the meeting chat): ")
    assert "Riverside board" in seen["body"]["document_context"] and seen["body"]["conversation_id"] == 77
    msgs = api.get(f"/api/v1/rooms/{meeting.room_name}/chat/history", headers=h).json()["messages"]
    ans = msgs[-1]
    assert ans["kind"] == "assistant" and ans["reply_to_id"] == qid and ans["meta"]["status"] == "done"
    assert "PREVIEW_DOC" not in ans["message"]
    card = ans["meta"]["cards"][0]
    assert card["type"] == "document" and card["id"] == 12 and card["url"].startswith(f"/api/v1/rooms/{meeting.room_name}/assistant/files/{aid}/document/documents-12?")


def _ask_events(api, aid, body: dict) -> list[dict]:
    path = f"/api/v1/internal/assistant/{aid}/ask"
    raw, hh = internal(path, body)
    with api.stream("POST", path, content=raw, headers=hh) as resp:
        assert resp.status_code == 200
        return [json.loads(line[5:]) for line in resp.iter_lines() if line.startswith("data:")]


async def _no_conversation(assistant_id, method, path, **kw):
    return None


def test_speculative_answer_has_no_balloon_until_it_is_confirmed(api, env, meeting, monkeypatch):
    ask._specs.clear()
    aid = invite(api, env, meeting)

    async def fake_stream(assistant_id, path, body, **kw):
        kw["on_first_byte"]()
        for piece in ["Yes, ", "the budget is approved."]:
            yield piece

    monkeypatch.setattr(onevoice, "stream_events", fake_stream)
    monkeypatch.setattr(onevoice, "request_json", _no_conversation)
    q = {"identity": "anon-5", "name": "Bea Guest", "text": "Chatbot, is the budget approved?", "source": "voice"}
    events = _ask_events(api, aid, {**q, "speculative": True})
    start, done = events[0], events[-1]
    assert start["type"] == "start" and start["message_id"] is None and start["spec_id"]
    assert done == {"type": "done", "message_id": None, "status": "done"}
    assert "approved" in " ".join(e["text"] for e in events if e["type"] == "text")
    h = room(meeting, "anon-5", "Bea Guest")
    hist = lambda: api.get(f"/api/v1/rooms/{meeting.room_name}/chat/history", headers=h).json()["messages"]  # noqa: E731
    assert not [m for m in hist() if m["kind"] == "assistant"]
    # Confirmed with the final question: the balloon appears, already complete.
    path = f"/api/v1/internal/assistant/{aid}/answers/spec/{start['spec_id']}/confirm"
    raw, hh = internal(path, {**q, "line_id": 991})
    r = api.post(path, content=raw, headers=hh)
    assert r.status_code == 200, r.text
    mid = r.json()["message_id"]
    ans = [m for m in hist() if m["kind"] == "assistant"]
    assert [a["id"] for a in ans] == [mid]
    assert ans[0]["message"] == "Yes, the budget is approved." and ans[0]["meta"]["status"] == "done"
    assert ans[0]["meta"]["question"]["text"] == q["text"]
    # Only once.
    raw, hh = internal(path, q)
    assert api.post(path, content=raw, headers=hh).status_code == 404


def test_cancelled_speculative_answer_closes_its_stream(api, env, meeting, monkeypatch):
    import threading

    ask._specs.clear()
    aid = invite(api, env, meeting)
    closed = threading.Event()

    async def fake_stream(assistant_id, path, body, **kw):
        try:
            yield "Well, the flaws in "
            await asyncio.sleep(30)
            yield "never said."
        finally:
            closed.set()

    monkeypatch.setattr(onevoice, "stream_events", fake_stream)
    monkeypatch.setattr(onevoice, "request_json", _no_conversation)
    q = {"identity": "user-42", "name": "Chair Person", "text": "Chatbot, go and find the flaws in the", "source": "voice", "speculative": True}
    out: dict = {}
    t = threading.Thread(target=lambda: out.update(events=_ask_events(api, aid, q)))
    t.start()
    deadline = time.time() + 5
    while not ask._specs and time.time() < deadline:
        time.sleep(0.02)
    spec_id = next(iter(ask._specs))
    time.sleep(0.1)
    path = f"/api/v1/internal/assistant/{aid}/answers/spec/{spec_id}/cancel"
    raw, hh = internal(path, None)
    assert api.post(path, content=raw, headers=hh).json() == {"cancelled": True}
    t.join(5)
    assert not t.is_alive() and closed.is_set()
    events = out["events"]
    assert events[-1] == {"type": "done", "message_id": None, "status": "cancelled"}
    # (The agent holds a speculative answer's text back until it confirms.)
    # Gone: a late confirm is refused, and the chat never saw it.
    cpath = f"/api/v1/internal/assistant/{aid}/answers/spec/{spec_id}/confirm"
    raw, hh = internal(cpath, {"identity": "user-42", "text": "x"})
    assert api.post(cpath, content=raw, headers=hh).status_code == 404
    msgs = api.get(f"/api/v1/rooms/{meeting.room_name}/chat/history", headers=room(meeting, "anon-1", "G")).json()["messages"]
    assert not [m for m in msgs if m["kind"] == "assistant"]


def test_only_the_first_answer_may_greet(api, env, meeting, monkeypatch):
    aid = invite(api, env, meeting)
    contexts: list[str] = []

    async def fake_stream(assistant_id, path, body, **kw):
        contexts.append(body["document_context"])
        yield "It is on the agenda."

    monkeypatch.setattr(onevoice, "stream_events", fake_stream)
    monkeypatch.setattr(onevoice, "request_json", _no_conversation)
    q = {"identity": "anon-5", "name": "Bea Guest", "text": "What is next?", "source": "voice"}
    _ask_events(api, aid, q)
    _ask_events(api, aid, {**q, "text": "And after that?"})
    assert "a short hello is fine" in contexts[0] and "do not greet" not in contexts[0]
    assert "do not greet anyone" in contexts[1]
    assert "about 130 words a minute" in contexts[1] and "points back" in contexts[1]
    assert "do not end with a question or an offer" in contexts[1] and "give its link" in contexts[1]


def test_card_file_links_are_signed(api, env, meeting, monkeypatch):
    from app.assistant import routes as aroutes

    aid = invite(api, env, meeting)
    url = aroutes.file_url(meeting.room_name, aid, "image", "img1")
    assert api.get(url.replace("sig=", "sig=0")).status_code == 403
    assert api.get(url.replace("/image/img1", "/image/img2")).status_code == 403

    class R:
        status_code = 200
        headers = {"content-type": "text/html", "content-length": "5"}

        async def aiter_bytes(self, n):
            yield b"<b>x"

        async def aclose(self):
            pass

    class C:
        async def aclose(self):
            pass

    async def fake_open(a, path):
        assert path == "chatbot/generated-images/img1/image"
        return C(), R()

    monkeypatch.setattr(onevoice, "open_download", fake_open)
    r = api.get(url)
    assert r.status_code == 200
    # Never rendered as HTML on Meet's origin.
    assert r.headers["content-type"] == "application/octet-stream" and r.headers["content-disposition"].startswith("attachment")
    assert r.headers["x-content-type-options"] == "nosniff"


# ─── transcript lines & corrections (TRA) ─────────────────────────────────


def _line(api, aid, identity, name, text):
    path = f"/api/v1/internal/assistant/{aid}/lines"
    raw, h = internal(path, {"identity": identity, "name": name, "text": text, "stt": "tier2"})
    r = api.post(path, content=raw, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_lines_need_the_agent_signature(api, env, meeting):
    aid = invite(api, env, meeting)
    r = api.post(f"/api/v1/internal/assistant/{aid}/lines", json={"identity": "a", "name": "A", "text": "x"})
    assert r.status_code == 401


def test_correction_applies_only_recognition_fixes_and_keeps_the_original(api, env, meeting):
    aid = invite(api, env, meeting)
    lid = _line(api, aid, "user-42", "Chair Person", "we sent the quote to Steven yesterday")
    path = f"/api/v1/internal/assistant/{aid}/lines/{lid}/correction"
    raw, h = internal(path, {"text": "so the whole thing was cancelled in the end", "changes": []})
    assert api.post(path, content=raw, headers=h).status_code == 422
    raw, h = internal(path, {"text": "we sent the quote to Stephane yesterday", "changes": [{"from": "Steven", "to": "Stephane"}], "evidence": "audio"})
    r = api.post(path, content=raw, headers=h)
    assert r.status_code == 200, r.text
    msgs = api.get(f"/api/v1/rooms/{meeting.room_name}/chat/history", headers=room(meeting, "anon-1", "G")).json()["messages"]
    row = [m for m in msgs if m["id"] == lid][0]
    assert row["message"] == "we sent the quote to Stephane yesterday"
    assert row["meta"]["corrected"]["original"] == "we sent the quote to Steven yesterday"
    # The downloaded transcript has the corrected text.
    txt = api.get(f"/api/v1/rooms/{meeting.room_name}/chat/transcript.txt", headers=room(meeting, "anon-1", "G")).text
    assert "Chair Person: we sent the quote to Stephane yesterday" in txt


def test_correction_proposals_use_only_a_local_model(api, env, meeting, monkeypatch):
    aid = invite(api, env, meeting)
    lid = _line(api, aid, "user-42", "Chair Person", "Bea will send the quote to Steven")
    monkeypatch.setattr(settings, "assistant_llm_base_url", "https://api.deepseek.com/v1")
    monkeypatch.setattr(settings, "assistant_llm_api_key", "k")
    monkeypatch.setattr(settings, "assistant_llm_model", "m")
    called = []

    async def boom(messages):
        called.append(messages)
        return "{}"

    path = f"/api/v1/internal/assistant/{aid}/lines/{lid}/proposals"
    raw, h = internal(path, {"participants": ["Stephane"]})
    monkeypatch.setattr(correction, "_complete", boom)
    r = api.post(path, content=raw, headers=h).json()
    assert r["proposals"] == [] and "not one of our own AI hosts" in r["unavailable"] and called == []
    # Local gateway: the proposal comes back for the agent to check.
    monkeypatch.setattr(settings, "assistant_llm_base_url", "https://one.witysk.org/ai/v1")

    async def local(messages):
        assert "Stephane" in messages[-1]["content"]
        return json.dumps({"corrections": [{"line": 1, "from": "Steven", "to": "Stephane", "why": "participant name"}]})

    monkeypatch.setattr(correction, "_complete", local)
    raw, h = internal(path, {"participants": ["Stephane", "Bea"]})
    r = api.post(path, content=raw, headers=h).json()
    assert r["proposals"] == [{"line_id": lid, "text": "Bea will send the quote to Stephane", "changes": [{"from": "Steven", "to": "Stephane"}], "why": ["participant name"]}]


def test_correction_calls_ask_for_the_batch_lane(monkeypatch):
    seen: dict = {}

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "{}"}}]}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            seen["headers"] = headers
            return FakeResp()

    monkeypatch.setattr(settings, "assistant_llm_base_url", "https://one.witysk.org/ai/v1")
    monkeypatch.setattr(settings, "assistant_llm_api_key", "k")
    monkeypatch.setattr(settings, "assistant_llm_model", "m")
    monkeypatch.setattr(correction.httpx, "AsyncClient", FakeClient)
    assert asyncio.run(correction._complete([{"role": "user", "content": "x"}])) == "{}"
    assert seen["headers"]["X-OVAI-Lane"] == "batch"


def test_localonly_hosts():
    assert localonly.is_local("https://one.witysk.org/ai/v1")
    assert localonly.is_local("http://10.88.0.2:9310")
    assert not localonly.is_local("https://api.deepseek.com/v1")
    assert not localonly.is_local("https://one.witysk.org.evil.com/ai")
    with pytest.raises(localonly.NotLocal):
        localonly.require_local("https://api.openai.com/v1", "x")


# ─── END-4: End meeting deletes the transcript; A-10 others unchanged ─────


def test_end_meeting_purges_a_meeting_the_assistant_was_in(api, env, meeting):
    aid = invite(api, env, meeting)
    _line(api, aid, "user-42", "Chair Person", "first point")
    h = room(meeting, "user-42", "Chair", owner=True)
    api.post(f"/api/v1/rooms/{meeting.room_name}/chat", headers=h, json={"message": "typed"})
    r = api.delete(f"/api/v1/meetings/{meeting.id}", headers=user_jwt("42"))
    assert r.status_code == 204
    db = SessionLocal()
    try:
        assert db.query(ChatMessage).filter_by(meeting_id=meeting.id).count() == 0
        assert db.get(AssistantSession, aid).status == "ended"
    finally:
        db.close()


def test_end_meeting_without_assistant_keeps_the_chat(api, env, meeting):
    h = room(meeting, "user-42", "Chair", owner=True)
    # A-10: no assistant, so End keeps its plain confirmation.
    assert api.get(f"/api/v1/rooms/{meeting.room_name}/assistant", headers=h).json()["had_assistant"] is False
    api.post(f"/api/v1/rooms/{meeting.room_name}/chat", headers=h, json={"message": "typed"})
    assert api.delete(f"/api/v1/meetings/{meeting.id}", headers=user_jwt("42")).status_code == 204
    db = SessionLocal()
    try:
        assert db.query(ChatMessage).filter_by(meeting_id=meeting.id).count() == 1
    finally:
        db.close()


# ─── cards ────────────────────────────────────────────────────────────────


def test_cards_parse_and_speakable():
    text, cs = cards.parse(
        'Here [WEATHER]{"city":"Ghent"}[/WEATHER] and [PREVIEW_WIKI:river-lys:River Lys] [SAVE_CONVERSATION] done'
    )
    assert text == "Here and done"
    assert cs == [{"type": "weather", "data": {"city": "Ghent"}}, {"type": "wiki", "slug": "river-lys", "title": "River Lys"}]
    assert cards.safe_prefix_len("Say [PREVIEW_DOC:documents:1") == 4
    _t, cs = cards.parse('[MAP_PINS]{"desc":"near Ghent","total":3,"shown":2,"pins":[{"lat":51.05,"lng":3.72,"name":"A Member"}]}[/MAP_PINS]')
    assert cs == [{"type": "map", "data": {"desc": "near Ghent", "total": 3, "shown": 2}}]
    assert cards.speakable("**Bold** see [the doc](https://x.y) at https://a.b now") == "Bold see the doc at now"
