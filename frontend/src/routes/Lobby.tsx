import { useEffect, useState } from "react";
import { meetppApi } from "../lib/meetpp/api";
import { useNavigate, useParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { api, AnonTokenResponse, PublicRoomInfo } from "../lib/api";
import {
  bootstrapFromOneWitysk,
  fetchOneWityskMe,
  fetchOneWityskName,
  getAccessToken,
  isAuthenticated,
  startSsoRedirect,
} from "../lib/auth";
import { getCachedMe, useMe } from "../lib/me";
import { prewarmMedia } from "../lib/livekit";
import { Button, Card, Field, Input } from "../components/ui";
import { assistantApi, type AssistantStatus } from "../lib/assistant";
import { acknowledgeAssistant } from "../components/assistant/AssistantDialogs";

const CACHE_KEY = "meet:pending-token";

export function loadPendingToken(): AnonTokenResponse | null {
  const raw = sessionStorage.getItem(CACHE_KEY);
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

export function clearPendingToken(): void {
  sessionStorage.removeItem(CACHE_KEY);
}

const META_KEY = "meet:room-meta";

export function loadRoomMeta(): { display_title?: string; branding_url?: string | null; meeting_id?: string } {
  const raw = sessionStorage.getItem(META_KEY);
  if (!raw) return {};
  try {
    return JSON.parse(raw);
  } catch {
    return {};
  }
}

export function clearRoomMeta(): void {
  sessionStorage.removeItem(META_KEY);
}

export default function Lobby() {
  const { t } = useTranslation();
  const { roomName = "" } = useParams();
  const navigate = useNavigate();
  // Synchronous initial-state from the cached `MeOut`. When a logged-in
  // user lands on the Lobby from anywhere else in the SPA (Discover
  // list, /my-meetings, …) `useMe()` has already populated the
  // module-level cache, so first render shows the form pre-filled
  // with no async wait. The effect below covers cold-cache paths.
  const initialMe = getCachedMe();
  const [name, setName] = useState(
    initialMe?.name || initialMe?.username || "",
  );
  const [email, setEmail] = useState(initialMe?.email || "");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  // The meeting refuses guests who aren't signed in — offer sign-in.
  const [signInRequired, setSignInRequired] = useState(false);
  // Waiting-room state — non-null while we're polling the API after the
  // backend told us we're queued.
  const [waitToken, setWaitToken] = useState<string | null>(null);
  const [info, setInfo] = useState<PublicRoomInfo | null>(null);
  const [aiNotes, setAiNotes] = useState<{ active: boolean; provider_label?: string } | null>(null);
  // Meet AI assistant (TRA-14): a late joiner is told before entry.
  const [assistant, setAssistant] = useState<AssistantStatus | null>(null);
  // Pre-flight mic/camera state — null=untested, "ok"=granted, "denied"=blocked,
  // "error"=other (no devices, secure-context, etc.). We surface the result
  // before joining the room so a denied prompt doesn't dump the user mid-call.
  const [permState, setPermState] = useState<null | "ok" | "denied" | "error">(null);
  const [permTesting, setPermTesting] = useState(false);

  const [ownerMeetingId, setOwnerMeetingId] = useState<string | null>(
    sessionStorage.getItem(`owner:${roomName}`)
  );
  const isOwner = !!ownerMeetingId && isAuthenticated();

  // Cached current-user record. `useMe()` is a shared subscription that
  // returns whatever the SPA already has in memory (no extra
  // request) and updates reactively when the cache fills. Used to
  // pre-fill the join form so an authenticated joiner — including SSO
  // users who land here from the Discover list — doesn't have to
  // retype name + email.
  const { me } = useMe();

  // Meet++ lobby notice: is an AI session active in this room?
  useEffect(() => {
    if (!roomName) return;
    let cancelled = false;
    meetppApi
      .roomActive(roomName)
      .then((r) => {
        if (!cancelled) setAiNotes(r);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [roomName]);

  useEffect(() => {
    if (!roomName) return;
    let cancelled = false;
    assistantApi
      .status(roomName)
      .then((r) => {
        if (!cancelled) setAssistant(r);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [roomName]);

  // Public room metadata (title + branding) — works for both owner and anon.
  useEffect(() => {
    if (!roomName) return;
    let cancelled = false;
    api
      .publicRoomInfo(roomName)
      .then((i) => {
        if (cancelled) return;
        setInfo(i);
        sessionStorage.setItem(
          META_KEY,
          JSON.stringify({
            display_title: i.display_title,
            branding_url: i.branding_url,
            meeting_id: i.meeting_id,
          }),
        );
      })
      .catch(() => {
        /* lobby still renders without meta */
      });
    return () => {
      cancelled = true;
    };
  }, [roomName]);

  // Pre-fill name + email from the cached current-user record so a
  // logged-in joiner doesn't have to retype them. `useMe()` is shared
  // across the SPA; when this effect runs `me` is either already
  // populated (re-render after the shared fetch resolved) or null
  // (cache still warming) in which case the effect re-runs on the
  // next render. Only fills empty fields so we never clobber typed
  // input.
  //
  // When `useMe()` ultimately settles `me=null` and the user is
  // nevertheless signed in via SSO, fall back to one.witysk.org's
  // `/api/auth/me` for the display name (cover for the rare case
  // where the meet /v1/me request fails before account
  // auto-provisioning completes).
  useEffect(() => {
    let cancelled = false;
    // Step 1: whatever meet's own /v1/me knows. For an SSO user this
    // is often a "shell" record (auto-provisioned with only
    // external_id; name and email are null until the backend learns
    // them) — the fallback below handles that.
    let fetchedName: string | null = me?.name || me?.username || null;
    let fetchedEmail: string | null = me?.email || null;
    if (fetchedName) setName((cur) => (cur === "" ? fetchedName! : cur));
    if (fetchedEmail) setEmail((cur) => (cur === "" ? fetchedEmail! : cur));

    // Step 2: if the user is signed in via SSO but the meet user row
    // is a shell (auto-provisioned with only external_id, no
    // name/email yet), fall back to one.witysk.org's /api/auth/me
    // which always carries the human-readable fields. Skip when both
    // are already populated, and skip when we have no token at all.
    if (!isAuthenticated()) return;
    if (fetchedName && fetchedEmail) return;
    void (async () => {
      const w = await fetchOneWityskMe();
      if (cancelled || !w) return;
      const wName = w.name || w.username || null;
      if (!fetchedName && wName) setName((cur) => (cur === "" ? wName : cur));
      if (!fetchedEmail && w.email) {
        setEmail((cur) => (cur === "" ? w.email! : cur));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [me]);

  // If we're authenticated but the sessionStorage flag isn't set, ask the API
  // whether this user owns the meeting and re-establish the flag.
  useEffect(() => {
    if (ownerMeetingId) return;
    let cancelled = false;
    (async () => {
      const tok = isAuthenticated() ? getAccessToken() : await bootstrapFromOneWitysk();
      if (!tok) return;
      try {
        const all = await api.listMeetings();
        const mine = all.find((m) => m.room_name === roomName);
        if (mine && !cancelled) {
          sessionStorage.setItem(`owner:${roomName}`, mine.id);
          setOwnerMeetingId(mine.id);
        }
      } catch {
        /* not authorised, or API down — fall through to anon flow */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [ownerMeetingId, roomName]);

  async function checkMediaPermission() {
    if (!navigator.mediaDevices?.getUserMedia) {
      setPermState("error");
      return;
    }
    setPermTesting(true);
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: true });
      // Stop tracks immediately — we just wanted the prompt, LiveKit will
      // re-acquire on join.
      stream.getTracks().forEach((t) => t.stop());
      setPermState("ok");
    } catch (e) {
      const msg = (e as DOMException)?.name ?? "";
      setPermState(msg === "NotAllowedError" || msg === "PermissionDeniedError" ? "denied" : "error");
    } finally {
      setPermTesting(false);
    }
  }

  async function join(e: React.FormEvent) {
    // TRA-14: the lobby showed the notice, so the room does not ask again.
    if (assistant?.active && assistant.session?.id) acknowledgeAssistant(assistant.session.id);
    e.preventDefault();
    setBusy(true);
    setErr(null);
    setSignInRequired(false);
    // Kick off camera/mic hardware init NOW so it overlaps with the token
    // fetch + route transition + LiveKit WS handshake. Cuts ~1-3 s off the
    // perceived "Join → camera publishing" delay because LiveKit's
    // post-connect getUserMedia call lands on an already-warm device.
    prewarmMedia();
    try {
      // Moderator display name: prefer the lobby field (pre-filled from
      // one.witysk.org / meet's own /v1/me, and editable by cohosts), then a
      // fresh one.witysk.org fetch. Without the field fallback, one failed
      // fetch used to send null and the backend rendered "User <sub>".
      const modName = async () => name.trim() || (await fetchOneWityskName());
      if (isOwner) {
        try {
          const resp = await api.ownerToken(ownerMeetingId!, { display_name: await modName() });
          sessionStorage.setItem(CACHE_KEY, JSON.stringify(resp));
          // Mark this session as moderator so Room.tsx exposes host controls.
          sessionStorage.setItem(`role:${roomName}`, resp.role ?? "owner");
          navigate(`/r/${roomName}`);
          return;
        } catch (err) {
          // Cached `owner:<room>` was set during a previous session
          // (e.g. while we were a co-host). If the owner just demoted us
          // the backend now returns 404. Clear the stale flag and fall
          // through to the cohost-check / anon-token branch so we
          // rejoin as a regular participant.
          const msg = (err as Error).message || "";
          if (msg.includes("meeting not found") || msg.includes("404")) {
            sessionStorage.removeItem(`owner:${roomName}`);
            sessionStorage.removeItem(`role:${roomName}`);
            setOwnerMeetingId(null);
            // Fall through — do NOT rethrow.
          } else {
            throw err;
          }
        }
      }
      // If we're signed in, ask the API whether this room treats us as a
      // co-host. If so, mint a moderator token (room_admin grant) instead
      // of an anonymous one.
      if (getAccessToken()) {
        try {
          const role = await api.myRoleInRoom(roomName);
          if (role.role === "cohost" || role.role === "owner") {
            const resp = await api.ownerToken(role.meeting_id, {
              display_name: await modName(),
            });
            sessionStorage.setItem(CACHE_KEY, JSON.stringify(resp));
            sessionStorage.setItem(`role:${roomName}`, resp.role ?? role.role);
            sessionStorage.setItem(`owner:${roomName}`, role.meeting_id);
            navigate(`/r/${roomName}`);
            return;
          }
        } catch {
          /* fall through to anon-token join */
        }
      }
      const resp = await api.anonToken(roomName, {
        display_name: name,
        email: email || undefined,
        password: password || undefined,
      });
      if ("status" in resp && resp.status === "waiting") {
        setWaitToken(resp.wait_token);
        return;
      }
      sessionStorage.setItem(CACHE_KEY, JSON.stringify(resp));
      navigate(`/r/${roomName}`);
    } catch (e) {
      const msg = (e as Error).message;
      // tokens.py refuses guests of a meeting that admits only signed-in users.
      if (msg === "this meeting is not open to anonymous joiners") {
        setSignInRequired(true);
        setErr(t("lobby.signInRequired"));
      } else {
        setErr(msg);
      }
    } finally {
      setBusy(false);
    }
  }

  // Waiting-room poll: while we hold a wait_token, ask the API every 2s
  // for our admission status. On admit, save the LiveKit token and proceed
  // to the room. On deny, drop the token and surface an error.
  useEffect(() => {
    if (!waitToken) return;
    let cancelled = false;
    const tick = async () => {
      try {
        const r = await api.pollWait(roomName, waitToken);
        if (cancelled) return;
        if (r.status === "admitted" && r.token && r.livekit_url) {
          const tokenResp: AnonTokenResponse = {
            livekit_url: r.livekit_url,
            token: r.token,
            room_name: r.room_name ?? roomName,
            ice_servers: r.ice_servers ?? null,
          };
          sessionStorage.setItem(CACHE_KEY, JSON.stringify(tokenResp));
          setWaitToken(null);
          navigate(`/r/${roomName}`);
        } else if (r.status === "denied") {
          setErr(t("lobby.waitDenied", { defaultValue: "The host declined your request to join." }));
          setWaitToken(null);
        } else if (r.status === "unknown") {
          setErr(t("lobby.waitExpired", { defaultValue: "Your request expired. Please try again." }));
          setWaitToken(null);
        }
      } catch (e) {
        if (cancelled) return;
        setErr((e as Error).message);
      }
    };
    void tick();
    const id = window.setInterval(() => void tick(), 2000);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [waitToken, roomName, navigate, t]);

  return (
    <div className="p-4 lg:p-8 max-w-xl mx-auto">
      <Card>
        <div className="flex items-start gap-4 mb-4">
          {info?.branding_url && (
            <img
              src={info.branding_url}
              alt={t("lobby.brandingAlt")}
              data-testid="lobby-branding"
              className="h-16 w-16 object-cover rounded-md border border-primary-700 flex-shrink-0"
            />
          )}
          <div className="min-w-0">
            <h1 className="text-2xl font-bold text-slate-50 truncate">
              {info?.display_title || t("lobby.joinMeeting")}
            </h1>
            <p className="text-sm text-slate-400">
              {t("lobby.room")} <code className="text-slate-200">{roomName}</code>
              {isOwner && <span className="ml-2 text-accent-500">{t("lobby.host")}</span>}
            </p>
            {info?.owner_name && (
              <p className="text-sm text-slate-400 mt-0.5" data-testid="lobby-host">
                {t("lobby.hostedBy", { name: info.owner_name, defaultValue: "Hosted by {{name}}" })}
              </p>
            )}
          </div>
        </div>

        {info?.lobby_greeting && (
          <div
            data-testid="lobby-greeting"
            className="rounded-lg border border-primary-700 bg-primary-800/50 text-slate-200 px-4 py-3 mb-4 whitespace-pre-wrap text-sm"
          >
            {info.lobby_greeting}
          </div>
        )}

        {aiNotes?.active && (
          <div
            data-testid="lobby-ai-notes"
            className="rounded-lg border border-purple-400/50 bg-purple-500/15 text-purple-100 px-4 py-3 mb-4 text-sm"
          >
            <b>{t("meetpp.button.aiNotesOn", { defaultValue: "AI notes on" })}</b> —{" "}
            {t("meetpp.lobbyNotice", { defaultValue: "Meet++ AI notes are active in this meeting. Your speech is transcribed only after you consent; recorded audio is deleted when the report is published." })}
          </div>
        )}

        {assistant?.active && assistant.notice && (
          <div
            data-testid="lobby-assistant-notice"
            role="note"
            className="rounded-lg border border-red-400/50 bg-red-500/10 text-red-50 px-4 py-3 mb-4 text-sm flex gap-2"
          >
            <span className="mt-1 w-2 h-2 rounded-full bg-red-500 animate-pulse flex-shrink-0" aria-hidden />
            <span>
              <b>{t("assistant.lobbyTitle", { defaultValue: "AI assistant listening" })}</b> — {assistant.notice}{" "}
              {t("assistant.lobbyJoin", { defaultValue: "By joining you accept this." })}
            </span>
          </div>
        )}

        <div className="mb-3">
          <a
            href={`/api/v1/rooms/${roomName}/ics`}
            download={`${roomName}.ics`}
            data-testid="lobby-ics-download"
            className="inline-flex items-center gap-1.5 text-xs text-accent-500 hover:underline"
          >
            {t("lobby.addToCalendar", { defaultValue: "Add to calendar (.ics)" })}
          </a>
        </div>

        {waitToken && (
          <div
            data-testid="lobby-waiting"
            className="rounded-lg border border-amber-500/40 bg-amber-500/10 text-amber-200 px-4 py-3 mb-4"
          >
            <p className="font-medium">{t("lobby.waitingTitle", { defaultValue: "Waiting for the host to admit you…" })}</p>
            <p className="text-sm mt-1">{t("lobby.waitingBody", { defaultValue: "Keep this tab open. You'll join automatically once the host approves." })}</p>
          </div>
        )}

        <form onSubmit={join} className="flex flex-col gap-4">
          {/* The name field shows for owners too: when the browser can't
              fetch the preferred name from one.witysk.org (session/CORS
              hiccups), this pre-filled — or hand-typed — value is the only
              name source, and the backend snapshots it for future joins.
              Owners used to skip it entirely and rendered as "User <sub>". */}
          {!waitToken && (
            <Field id="lobby-name" label={t("lobby.yourName")}>
              <Input
                id="lobby-name"
                data-testid="lobby-name"
                value={name}
                onChange={(e) => setName(e.target.value)}
                required
                maxLength={80}
              />
            </Field>
          )}
          {!isOwner && !waitToken && (
            <>
              <Field id="lobby-email" label={t("lobby.emailOptional")}>
                <Input
                  id="lobby-email"
                  type="email"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                />
              </Field>
              <Field id="lobby-password" label={t("lobby.passwordIfRequired")}>
                <Input
                  id="lobby-password"
                  type="password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                />
              </Field>
            </>
          )}

          {!waitToken && (
          <div className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center gap-3">
              <Button type="submit" disabled={busy || !name.trim()} data-testid="lobby-submit">
                {busy ? t("lobby.joining") : t("lobby.join")}
              </Button>
              <Button
                type="button"
                variant="secondary"
                onClick={() => void checkMediaPermission()}
                disabled={permTesting}
                data-testid="lobby-test-media"
                title={t("lobby.testMediaTitle", { defaultValue: "Test microphone and camera before joining" })}
              >
                {permTesting
                  ? t("lobby.testingMedia", { defaultValue: "Testing…" })
                  : t("lobby.testMedia", { defaultValue: "Test mic & camera" })}
              </Button>
            </div>
            {permState === "ok" && (
              <div className="text-xs text-accent-500" data-testid="lobby-perm-ok">
                {t("lobby.mediaOk", { defaultValue: "Mic & camera ready." })}
              </div>
            )}
            {permState === "denied" && (
              <div className="text-xs text-red-400" data-testid="lobby-perm-denied">
                {t("lobby.mediaDenied", {
                  defaultValue:
                    "Mic or camera blocked. Tap the lock icon in the address bar to allow access, then reload.",
                })}
              </div>
            )}
            {permState === "error" && (
              <div className="text-xs text-amber-400" data-testid="lobby-perm-error">
                {t("lobby.mediaError", {
                  defaultValue: "Couldn't access mic/camera — check that no other app is using them.",
                })}
              </div>
            )}
            {err && <div className="text-red-400 text-sm" data-testid="lobby-error">{err}</div>}
            {signInRequired && (
              <div>
                <Button type="button" variant="secondary" onClick={() => startSsoRedirect()} data-testid="lobby-sign-in">
                  {t("lobby.signIn")}
                </Button>
              </div>
            )}
          </div>
          )}
          {waitToken && err && <div className="text-red-400 text-sm">{err}</div>}
        </form>
      </Card>
    </div>
  );
}
