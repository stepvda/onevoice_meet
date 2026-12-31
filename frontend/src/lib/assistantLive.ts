/**
 * The AI assistant's live channel (docs/AI_ASSISTANT.md §Live).
 *
 * The assistant participant itself publishes, over LiveKit's data channel
 * (topic `meet-assistant-live`) and to the meeting's people only (no viewers,
 * no recorders: the chat's readers):
 *
 *   {v:1, type:"state",   state, speaker}   what it does now (the orb), on
 *                                           every change and every 5 s
 *   {v:1, type:"partial", uid, identity, name, text, seq}
 *                                           a person's words so far, while
 *                                           they still speak
 *   {v:1, type:"final",   uid, line_id}     that utterance's transcript line
 *                                           (null: nothing was kept)
 *
 * Nothing here is stored: a live line is shown until its transcript line is
 * in the chat, then the stored line takes its place. The final packet makes
 * the chat fetch that line at once (`onStoredLine`), so it does not depend on
 * the `chat-refetch` hint alone. A live line goes without a stored line only
 * when the assistant kept nothing (`line_id: null`: its own voice, heard
 * back) or the line never arrives. Packets from anyone but the assistant are
 * ignored.
 */
import { useEffect, useRef, useState, type RefObject } from "react";
import {
  RoomEvent,
  createAudioAnalyser,
  type LocalAudioTrack,
  type Participant,
  type RemoteAudioTrack,
  type RemoteParticipant,
  type Room,
} from "livekit-client";
import { isAssistantIdentity } from "./assistant";

export const LIVE_TOPIC = "meet-assistant-live";

export type OrbState = "idle" | "listening" | "transcribing" | "thinking" | "speaking";
const ORB_STATES: ReadonlySet<string> = new Set(["idle", "listening", "transcribing", "thinking", "speaking"]);

/** No state for this long (the assistant sends one every 5 s): show idle. */
export const STATE_STALE_MS = 15_000;
/** A live line with no final and no update for this long is gone (its
 * speaker left, a lost packet). An utterance is cut at 15 s at the latest. */
export const LIVE_STALE_MS = 30_000;
/** After its final packet, a live line stays until its stored line is in
 * the chat (normally well under a second), at most this long. */
export const FINAL_WAIT_MS = 60_000;
const MAX_TEXT = 4000;

export interface LiveLine {
  uid: string;
  identity: string;
  name: string;
  text: string;
  seq: number;
  /** ms (Date.now()) of the last update */
  at: number;
  /** set by the final packet: the stored line that replaces this one */
  lineId?: number;
  finalAt?: number;
}

export type LiveMsg =
  | { type: "state"; state: OrbState; speaker: string | null }
  | { type: "partial"; uid: string; identity: string; name: string; text: string; seq: number }
  | { type: "final"; uid: string; line_id: number | null };

const DECODER = new TextDecoder();

function str(v: unknown, max = 200): string | null {
  return typeof v === "string" && v.length > 0 && v.length <= max ? v : null;
}

export function parseLive(payload: Uint8Array): LiveMsg | null {
  let o: Record<string, unknown>;
  try {
    o = JSON.parse(DECODER.decode(payload)) as Record<string, unknown>;
  } catch {
    return null;
  }
  if (!o || typeof o !== "object" || o.v !== 1) return null;
  if (o.type === "state") {
    if (typeof o.state !== "string" || !ORB_STATES.has(o.state)) return null;
    return { type: "state", state: o.state as OrbState, speaker: str(o.speaker) };
  }
  if (o.type === "partial") {
    const uid = str(o.uid, 64);
    const identity = str(o.identity);
    const text = str(o.text, MAX_TEXT);
    if (!uid || !identity || !text || typeof o.seq !== "number") return null;
    return { type: "partial", uid, identity, name: str(o.name) ?? identity, text, seq: o.seq };
  }
  if (o.type === "final") {
    const uid = str(o.uid, 64);
    if (!uid) return null;
    return { type: "final", uid, line_id: typeof o.line_id === "number" ? o.line_id : null };
  }
  return null;
}

/** The live lines after `msg` (a new Map when something changed, else `cur`). */
export function applyLive(cur: ReadonlyMap<string, LiveLine>, msg: LiveMsg, now: number): ReadonlyMap<string, LiveLine> {
  if (msg.type === "partial") {
    const old = cur.get(msg.uid);
    if (old && (old.seq >= msg.seq || old.lineId !== undefined)) return cur; // late or out of order
    const next = new Map(cur);
    next.set(msg.uid, { uid: msg.uid, identity: msg.identity, name: msg.name, text: msg.text, seq: msg.seq, at: now });
    return next;
  }
  if (msg.type === "final") {
    const old = cur.get(msg.uid);
    if (!old) return cur;
    const next = new Map(cur);
    if (msg.line_id === null) next.delete(msg.uid);
    else next.set(msg.uid, { ...old, lineId: msg.line_id, finalAt: now });
    return next;
  }
  return cur;
}

/** Drop lines whose stored line is in the chat, and lost ones. */
export function pruneLive(
  cur: ReadonlyMap<string, LiveLine>,
  storedIds: ReadonlySet<number>,
  now: number,
): ReadonlyMap<string, LiveLine> {
  let next: Map<string, LiveLine> | null = null;
  for (const [uid, l] of cur) {
    const gone =
      (l.lineId !== undefined && storedIds.has(l.lineId)) ||
      (l.finalAt !== undefined ? now - l.finalAt > FINAL_WAIT_MS : now - l.at > LIVE_STALE_MS);
    if (gone) {
      next ??= new Map(cur);
      next.delete(uid);
    }
  }
  return next ?? cur;
}

export interface AssistantLive {
  state: OrbState;
  speaker: string | null;
  lines: ReadonlyMap<string, LiveLine>;
}

const IDLE: AssistantLive = { state: "idle", speaker: null, lines: new Map() };

/**
 * The assistant's state and the live lines, from `assistantIdentity`'s
 * packets only. `storedIds`: the ids of the chat rows already loaded, so a
 * live line goes the moment its stored line is there. `onStoredLine`: called
 * when a final names a line the chat does not have yet (fetch it now).
 */
export function useAssistantLive(
  room: Room | null | undefined,
  assistantIdentity: string | null,
  storedIds: ReadonlySet<number>,
  onStoredLine?: (lineId: number) => void,
): AssistantLive {
  const [live, setLive] = useState<AssistantLive>(IDLE);
  const stateAt = useRef(0);
  const stored = useRef(storedIds);
  stored.current = storedIds;
  const onStored = useRef(onStoredLine);
  onStored.current = onStoredLine;

  useEffect(() => {
    setLive(IDLE);
    if (!room || !assistantIdentity || !isAssistantIdentity(assistantIdentity)) return;
    const onData = (payload: Uint8Array, participant?: RemoteParticipant, _kind?: unknown, topic?: string) => {
      if (topic !== LIVE_TOPIC || participant?.identity !== assistantIdentity) return;
      const msg = parseLive(payload);
      if (!msg) return;
      const now = Date.now();
      if (msg.type === "state") {
        stateAt.current = now;
        setLive((cur) =>
          cur.state === msg.state && cur.speaker === msg.speaker ? cur : { ...cur, state: msg.state, speaker: msg.speaker },
        );
        return;
      }
      setLive((cur) => {
        const lines = applyLive(cur.lines, msg, now);
        return lines === cur.lines ? cur : { ...cur, lines };
      });
      if (msg.type === "final" && msg.line_id !== null && !stored.current.has(msg.line_id)) {
        onStored.current?.(msg.line_id);
      }
    };
    room.on(RoomEvent.DataReceived, onData);
    const timer = window.setInterval(() => {
      const now = Date.now();
      setLive((cur) => {
        const stale = cur.state !== "idle" && now - stateAt.current > STATE_STALE_MS;
        const lines = pruneLive(cur.lines, new Set<number>(), now);
        if (!stale && lines === cur.lines) return cur;
        return { state: stale ? "idle" : cur.state, speaker: stale ? null : cur.speaker, lines };
      });
    }, 1000);
    return () => {
      room.off(RoomEvent.DataReceived, onData);
      window.clearInterval(timer);
    };
  }, [room, assistantIdentity]);

  // The stored line arrived: its live line goes now, not at the next tick.
  useEffect(() => {
    setLive((cur) => {
      const lines = pruneLive(cur.lines, storedIds, Date.now());
      return lines === cur.lines ? cur : { ...cur, lines };
    });
  }, [storedIds]);

  return live;
}

/** What the orb reacts to: the live level it is fed through its ref. */
export interface OrbHandle {
  setLevel: (level: number) => void;
}

function micTrack(p: Participant | undefined): LocalAudioTrack | RemoteAudioTrack | undefined {
  if (!p) return undefined;
  for (const pub of p.audioTrackPublications.values()) {
    const t = pub.audioTrack;
    if (t && !pub.isMuted) return t as LocalAudioTrack | RemoteAudioTrack;
  }
  return undefined;
}

/**
 * Feeds the orb the level of what it is attending to: the assistant's own
 * voice while it speaks, the speaker's microphone while it listens. One
 * analyser at a time, only while `active` (the panel is open).
 */
export function useOrbLevel(
  room: Room | null | undefined,
  live: Pick<AssistantLive, "state" | "speaker">,
  assistantIdentity: string | null,
  orbRef: RefObject<OrbHandle | null>,
  active: boolean,
): void {
  const { state, speaker } = live;
  useEffect(() => {
    if (!room || !active) return;
    let who: Participant | undefined;
    if (state === "speaking" && assistantIdentity) who = room.remoteParticipants.get(assistantIdentity);
    else if (state === "listening" && speaker) {
      who = speaker === room.localParticipant.identity ? room.localParticipant : room.remoteParticipants.get(speaker);
    }
    const track = micTrack(who);
    if (!track || typeof window === "undefined" || typeof window.requestAnimationFrame !== "function") {
      orbRef.current?.setLevel(0);
      return;
    }
    let analyser: ReturnType<typeof createAudioAnalyser>;
    try {
      analyser = createAudioAnalyser(track, { smoothingTimeConstant: 0.6 });
    } catch {
      return; // no Web Audio: the orb still shows the state
    }
    let raf = 0;
    const tick = () => {
      orbRef.current?.setLevel(Math.min(1, analyser.calculateVolume() * 1.6));
      raf = window.requestAnimationFrame(tick);
    };
    raf = window.requestAnimationFrame(tick);
    return () => {
      window.cancelAnimationFrame(raf);
      orbRef.current?.setLevel(0);
      void analyser.cleanup().catch(() => undefined);
    };
  }, [room, state, speaker, assistantIdentity, orbRef, active]);
}
