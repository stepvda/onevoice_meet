// @vitest-environment jsdom
import { describe, expect, it, vi } from "vitest";

vi.mock("livekit-client", () => ({ RoomEvent: { DataReceived: "dataReceived" }, createAudioAnalyser: () => ({}) }));

import { act, type MutableRefObject } from "react";
import { createRoot } from "react-dom/client";
import { ASSISTANT_IDENTITY_PREFIX } from "../assistant";
import { LIVE_TOPIC, useAssistantLive, type AssistantLive } from "../assistantLive";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

const AID = `${ASSISTANT_IDENTITY_PREFIX}01test`;
type Handler = (payload: Uint8Array, p?: { identity: string }, kind?: unknown, topic?: string) => void;

function fakeRoom() {
  const handlers = new Set<Handler>();
  return {
    on: (_e: string, h: Handler) => void handlers.add(h),
    off: (_e: string, h: Handler) => void handlers.delete(h),
    send: (msg: object, from = AID) =>
      act(() => {
        const payload = new TextEncoder().encode(JSON.stringify({ v: 1, ...msg }));
        for (const h of handlers) h(payload, { identity: from }, undefined, LIVE_TOPIC);
      }),
  };
}

function Probe(props: {
  room: ReturnType<typeof fakeRoom>;
  stored: ReadonlySet<number>;
  onLine: (id: number) => void;
  out: MutableRefObject<AssistantLive | null>;
}) {
  props.out.current = useAssistantLive(props.room as never, AID, props.stored, props.onLine);
  return null;
}

describe("useAssistantLive", () => {
  it("fetches a line the chat does not have when its final comes, and keeps the words until it is there", () => {
    const room = fakeRoom();
    const onLine = vi.fn();
    const out: MutableRefObject<AssistantLive | null> = { current: null };
    const root = createRoot(document.createElement("div"));
    const mount = (stored: ReadonlySet<number>) =>
      act(() => root.render(<Probe room={room} stored={stored} onLine={onLine} out={out} />));
    mount(new Set([5]));

    room.send({ type: "partial", uid: "u1", identity: "user-1", name: "Ann", text: "good morning", seq: 1 });
    room.send({ type: "final", uid: "u1", line_id: 7 });
    expect(onLine).toHaveBeenCalledWith(7);
    expect(out.current?.lines.get("u1")?.text).toBe("good morning");

    // a final for a line the chat already has fetches nothing
    room.send({ type: "partial", uid: "u2", identity: "user-1", name: "Ann", text: "hello", seq: 1 });
    room.send({ type: "final", uid: "u2", line_id: 5 });
    expect(onLine).toHaveBeenCalledTimes(1);

    // packets from anyone else are ignored
    room.send({ type: "final", uid: "u1", line_id: 9 }, "user-2");
    expect(onLine).toHaveBeenCalledTimes(1);

    // line 7 arrives: the live words give way to it
    mount(new Set([5, 7]));
    expect(out.current?.lines.has("u1")).toBe(false);
    act(() => root.unmount());
  });
});
