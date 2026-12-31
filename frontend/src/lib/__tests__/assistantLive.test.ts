import { describe, expect, it, vi } from "vitest";

vi.hoisted(() => {
  const mem = () => {
    const m = new Map<string, string>();
    return {
      getItem: (k: string) => m.get(k) ?? null,
      setItem: (k: string, v: string) => void m.set(k, v),
      removeItem: (k: string) => void m.delete(k),
      clear: () => m.clear(),
      key: () => null,
      length: 0,
    };
  };
  (globalThis as Record<string, unknown>).localStorage = mem();
  (globalThis as Record<string, unknown>).sessionStorage = mem();
});
vi.mock("livekit-client", () => ({ RoomEvent: {}, createAudioAnalyser: () => ({}) }));

import { FINAL_WAIT_MS, LIVE_STALE_MS, applyLive, parseLive, pruneLive, type LiveLine } from "../assistantLive";

const enc = (o: unknown) => new TextEncoder().encode(JSON.stringify(o));

describe("parseLive", () => {
  it("reads the three packet types the assistant sends", () => {
    expect(parseLive(enc({ v: 1, type: "state", state: "listening", speaker: "user-1" }))).toEqual({
      type: "state",
      state: "listening",
      speaker: "user-1",
    });
    expect(parseLive(enc({ v: 1, type: "state", state: "idle", speaker: null }))).toEqual({
      type: "state",
      state: "idle",
      speaker: null,
    });
    expect(
      parseLive(enc({ v: 1, type: "partial", uid: "u1", identity: "user-1", name: "Ann", text: "what is", seq: 1 })),
    ).toEqual({ type: "partial", uid: "u1", identity: "user-1", name: "Ann", text: "what is", seq: 1 });
    expect(parseLive(enc({ v: 1, type: "final", uid: "u1", line_id: 12 }))).toEqual({
      type: "final",
      uid: "u1",
      line_id: 12,
    });
    expect(parseLive(enc({ v: 1, type: "final", uid: "u1", line_id: null }))).toEqual({
      type: "final",
      uid: "u1",
      line_id: null,
    });
  });

  it("refuses anything else", () => {
    expect(parseLive(new TextEncoder().encode("not json"))).toBeNull();
    expect(parseLive(enc({ v: 2, type: "state", state: "idle" }))).toBeNull();
    expect(parseLive(enc({ v: 1, type: "state", state: "dancing" }))).toBeNull();
    expect(parseLive(enc({ v: 1, type: "partial", uid: "u1", identity: "user-1", text: "", seq: 1 }))).toBeNull();
    expect(parseLive(enc({ v: 1, type: "partial", uid: "u1", identity: "user-1", text: "x".repeat(5000), seq: 1 }))).toBeNull();
    expect(parseLive(enc({ v: 1, type: "chat-refetch" }))).toBeNull();
  });
});

describe("live lines", () => {
  const partial = (seq: number, text: string) =>
    ({ type: "partial", uid: "u1", identity: "user-1", name: "Ann", text, seq }) as const;

  it("grow with each partial, ignore late ones, and wait for their stored line", () => {
    let lines: ReadonlyMap<string, LiveLine> = new Map();
    lines = applyLive(lines, partial(1, "what is"), 1000);
    lines = applyLive(lines, partial(2, "what is the budget"), 1700);
    const late = applyLive(lines, partial(1, "what is"), 1800);
    expect(late).toBe(lines);
    expect(lines.get("u1")?.text).toBe("what is the budget");
    lines = applyLive(lines, { type: "final", uid: "u1", line_id: 42 }, 2000);
    expect(lines.get("u1")?.lineId).toBe(42);
    // a partial after the final does not bring the old text back
    expect(applyLive(lines, partial(3, "what is the budget for"), 2100)).toBe(lines);
    // still shown until line 42 is in the chat: a slow chat sync never
    // makes the words vanish (the stale rule is for lines with no final)
    expect(pruneLive(lines, new Set([41]), 2500).has("u1")).toBe(true);
    expect(pruneLive(lines, new Set([41]), 2000 + LIVE_STALE_MS + 1).has("u1")).toBe(true);
    expect(pruneLive(lines, new Set([41, 42]), 2500).has("u1")).toBe(false);
    // dropped only if the line never arrives
    expect(pruneLive(lines, new Set(), 2000 + FINAL_WAIT_MS - 1).has("u1")).toBe(true);
    expect(pruneLive(lines, new Set(), 2000 + FINAL_WAIT_MS + 1).has("u1")).toBe(false);
  });

  it("go at once when nothing was kept, and when stale", () => {
    let lines: ReadonlyMap<string, LiveLine> = applyLive(new Map(), partial(1, "um"), 1000);
    expect(applyLive(lines, { type: "final", uid: "u1", line_id: null }, 1100).size).toBe(0);
    expect(pruneLive(lines, new Set(), 1000 + LIVE_STALE_MS - 1).size).toBe(1);
    lines = pruneLive(lines, new Set(), 1000 + LIVE_STALE_MS + 1);
    expect(lines.size).toBe(0);
    // a final for an unknown line changes nothing
    const empty = new Map<string, LiveLine>();
    expect(applyLive(empty, { type: "final", uid: "zz", line_id: 3 }, 0)).toBe(empty);
  });
});
