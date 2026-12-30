/**
 * Meet AI assistant and the protected meeting chat (docs/AI_ASSISTANT.md).
 *
 * Every in-meeting chat call carries the participant's LiveKit room token
 * (`X-Meet-Room-Token`): the server takes the sender from it (SEC-3). These
 * calls do NOT go through api.ts `request()`, whose 401 handling re-runs the
 * One Voice SSO bootstrap — a room-token 401 has nothing to do with SSO.
 */
import { useEffect, useState } from "react";
import { RoomEvent, type Room } from "livekit-client";
import { getAccessToken, requestAssistantDelegation } from "./auth";
import { loadPendingToken } from "../routes/Lobby";
import type { ChatMessageDTO } from "./api";

export const ASSISTANT_IDENTITY_PREFIX = "ai-assistant-";

export function isAssistantIdentity(identity: string | null | undefined): boolean {
  return !!identity && identity.startsWith(ASSISTANT_IDENTITY_PREFIX);
}

export function roomToken(): string | null {
  return loadPendingToken()?.token ?? null;
}

async function roomFetch(path: string, init: RequestInit = {}, withUser = false): Promise<Response> {
  const headers = new Headers(init.headers);
  const tok = roomToken();
  if (tok) headers.set("X-Meet-Room-Token", tok);
  if (withUser) {
    const user = getAccessToken();
    if (user) headers.set("Authorization", `Bearer ${user}`);
  }
  if (init.body && typeof init.body === "string" && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  return fetch(path, { ...init, headers });
}

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const j = await res.clone().json();
      detail = (j && (j.detail as string)) || detail;
    } catch {
      /* not JSON */
    }
    const err = new Error(detail) as Error & { status?: number };
    err.status = res.status;
    throw err;
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

const enc = encodeURIComponent;

// ─── chat ───────────────────────────────────────────────────────────────

export interface ChatPage {
  messages: ChatMessageDTO[];
  has_more: boolean;
  server_time: string;
}

export const chatApi = {
  history: (room: string, beforeId?: number | null, limit = 1000) =>
    roomFetch(
      `/api/v1/rooms/${enc(room)}/chat/history?limit=${limit}${beforeId ? `&before_id=${beforeId}` : ""}`,
    ).then((r) => json<ChatPage>(r)),

  sync: (room: string, afterId: number, since: string | null) =>
    roomFetch(
      `/api/v1/rooms/${enc(room)}/chat/sync?after_id=${afterId}${since ? `&since=${enc(since)}` : ""}`,
    ).then((r) => json<ChatPage>(r)),

  post: (room: string, body: { message: string; reply_to_id?: number | null }) =>
    roomFetch(`/api/v1/rooms/${enc(room)}/chat`, { method: "POST", body: JSON.stringify(body) }).then((r) =>
      json<ChatMessageDTO>(r),
    ),

  attach: (room: string, fields: { file: File; message?: string; reply_to_id?: number | null }) => {
    const fd = new FormData();
    if (fields.message) fd.append("message", fields.message);
    if (fields.reply_to_id != null) fd.append("reply_to_id", String(fields.reply_to_id));
    fd.append("file", fields.file);
    return roomFetch(`/api/v1/rooms/${enc(room)}/chat/attachment`, { method: "POST", body: fd }).then((r) =>
      json<ChatMessageDTO>(r),
    );
  },

  react: (room: string, messageId: number, emoji: string) =>
    roomFetch(`/api/v1/rooms/${enc(room)}/chat/${messageId}/reaction`, {
      method: "PUT",
      body: JSON.stringify({ emoji }),
    }).then((r) => json<{ ok: boolean }>(r)),

  unreact: (room: string, messageId: number) =>
    roomFetch(`/api/v1/rooms/${enc(room)}/chat/${messageId}/reaction`, { method: "DELETE" }).then((r) =>
      json<void>(r),
    ),

  /** The meeting's transcript and chat as a text file (END-2). Resolves once
   *  the browser has the whole file; rejects on any failure, so the caller
   *  can refuse to end the meeting (END-3). */
  async downloadTranscript(room: string, title: string): Promise<void> {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
    const res = await roomFetch(`/api/v1/rooms/${enc(room)}/chat/transcript.txt?tz=${enc(tz)}`);
    if (!res.ok) throw new Error(`download failed (${res.status})`);
    const blob = await res.blob();
    if (!blob.size) throw new Error("download failed (empty file)");
    const safe = (title || "meeting").replace(/[^\p{L}\p{N} _-]+/gu, "").trim().slice(0, 80) || "meeting";
    const date = new Date().toISOString().slice(0, 10);
    const a = document.createElement("a");
    const url = URL.createObjectURL(blob);
    a.href = url;
    a.download = `${safe} — transcript ${date}.txt`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
  },
};

// ─── assistant ──────────────────────────────────────────────────────────

export interface AssistantRoomState {
  id: string;
  status: "starting" | "active" | "stopping";
  identity: string;
  name: string;
  wake_name: string;
  inviter_identity: string;
  inviter_name: string;
  since: string;
}

export interface AssistantStatus {
  enabled: boolean;
  active: boolean;
  notice: string | null;
  session: Partial<AssistantRoomState> | null;
  /** Inside the meeting only: the assistant was here at some point, so
   *  there is a transcript that End would delete (END-2). */
  had_assistant?: boolean;
}

export const assistantApi = {
  status: (room: string) => roomFetch(`/api/v1/rooms/${enc(room)}/assistant`).then((r) => json<AssistantStatus>(r)),

  remove: (room: string) =>
    roomFetch(`/api/v1/rooms/${enc(room)}/assistant`, { method: "DELETE" }).then((r) => json<{ removed: boolean }>(r)),

  /**
   * INV-1..4: meeting-api prepares the invite (the inviter must be signed in
   * with TI One Voice and in the meeting under that account), One Voice mints
   * the delegated session through the SSO iframe — no second sign-in — and
   * meeting-api takes it over. Throws with a message for the inviter.
   */
  async invite(room: string): Promise<AssistantRoomState> {
    const prep = await roomFetch(`/api/v1/rooms/${enc(room)}/assistant/prepare`, { method: "POST" }, true).then(
      (r) => json<{ assistant_id: string; request: string }>(r),
    );
    const res = await requestAssistantDelegation(prep.request);
    const body = (res?.json ?? null) as { access_token?: string; detail?: string } | null;
    if (!res || res.status === 0) {
      throw new Error("TI One Voice did not answer. Check that you are signed in to TI One Voice in this browser.");
    }
    if (res.status === 401 || res.status === 403) {
      throw new Error(body?.detail || "TI One Voice did not accept your session. Sign in to TI One Voice again.");
    }
    if (res.status >= 400 || !body?.access_token) {
      throw new Error(body?.detail || `TI One Voice refused the invite (${res.status}).`);
    }
    return roomFetch(`/api/v1/rooms/${enc(room)}/assistant/activate`, {
      method: "POST",
      body: JSON.stringify({ assistant_id: prep.assistant_id, access_token: body.access_token }),
    }).then((r) => json<AssistantRoomState>(r));
  },
};

/** The `assistant` key of the LiveKit room metadata (IND-1..3): present
 *  while the assistant is in the meeting, for everyone, late joiners too. */
export function readAssistantState(room: Room | null | undefined): AssistantRoomState | null {
  const raw = room?.metadata;
  if (!raw) return null;
  try {
    const meta = JSON.parse(raw) as { assistant?: AssistantRoomState | null };
    return meta.assistant && meta.assistant.status !== "stopping" ? meta.assistant : null;
  } catch {
    return null;
  }
}

export function useAssistantState(room: Room | null | undefined): AssistantRoomState | null {
  const [state, setState] = useState<AssistantRoomState | null>(() => readAssistantState(room));
  useEffect(() => {
    if (!room) return;
    const update = () => setState(readAssistantState(room));
    update();
    room.on(RoomEvent.RoomMetadataChanged, update);
    room.on(RoomEvent.Connected, update);
    return () => {
      room.off(RoomEvent.RoomMetadataChanged, update);
      room.off(RoomEvent.Connected, update);
    };
  }, [room]);
  return state;
}

// Same rules as the TI Assistant (CAP-12): types and the 300 MB cap are
// checked by meeting-api; this list only steers the file picker.
export const ASSISTANT_ACCEPT = [
  ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".odg", ".rtf",
  ".txt", ".md", ".csv", ".json", ".ics", ".mp3", ".wav", ".m4a", ".ogg", ".webm", ".mp4", ".mov",
  ".mkv", ".avi", ".m4v", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".tif", ".heic", ".zip",
].join(",");
export const ASSISTANT_MAX_BYTES = 300 * 1024 * 1024;
export const IMAGE_ACCEPT = "image/jpeg,image/png,image/webp,image/gif";
