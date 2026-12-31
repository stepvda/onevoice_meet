import { describe, expect, it } from "vitest";
import {
  ATT_AUDIO,
  DEC_AUDIO,
  STATES,
  detailForSize,
  envelope,
  lookForState,
  normaliseState,
  phaseForState,
  safeGlowBoost,
  safeLevel,
  safeSolidBoost,
  stateParams,
  type AssistantOrbState,
} from "../orbParams";

const MEET_STATES: AssistantOrbState[] = ["idle", "listening", "transcribing", "thinking", "speaking"];
const HEX = /^#[0-9a-f]{6}$/;

describe("assistant orb look", () => {
  it("maps every Meet state to a One Voice look", () => {
    expect(MEET_STATES.map(phaseForState)).toEqual(["idle", "listening", "listening", "chatting", "speaking"]);
    for (const s of MEET_STATES) {
      const look = lookForState(s);
      expect(look).toBe(STATES[phaseForState(s)]);
      expect(look.a).toMatch(HEX);
      expect(look.b).toMatch(HEX);
      for (const k of ["disp", "speed", "audioGain", "glow", "fresnel", "spin", "pulse", "halo", "shellBoost"] as const) {
        expect(Number.isFinite(look[k])).toBe(true);
      }
    }
  });

  it("keeps One Voice's phase colours", () => {
    expect([STATES.idle.b, STATES.listening.b, STATES.transcribing.b, STATES.chatting.b, STATES.speaking.b]).toEqual([
      "#5c82d8",
      "#3df0dc",
      "#7f8cf5",
      "#ab72ff",
      "#ffb44d",
    ]);
  });

  it("spins fast only while thinking: writing down what was said looks like listening", () => {
    expect(lookForState("thinking").spin).toBeGreaterThan(1);
    expect(lookForState("transcribing")).toBe(lookForState("listening"));
    // One Voice's own transcribing look is kept as ported, just not used.
    expect(STATES.transcribing.spin).toBeLessThan(0);
    // The resting states turn slowly forward.
    for (const s of ["idle", "listening", "transcribing", "speaking"] as const) {
      expect(lookForState(s).spin).toBeGreaterThan(0);
      expect(lookForState(s).spin).toBeLessThan(1);
    }
  });

  it("treats an unknown state as idle", () => {
    for (const bad of ["chatting", "nope", "", undefined, null, 3, {}]) {
      expect(normaliseState(bad)).toBe("idle");
      expect(phaseForState(bad)).toBe("idle");
      expect(lookForState(bad)).toBe(STATES.idle);
    }
    expect(stateParams("toString")).toBe(STATES.idle);
  });
});

describe("assistant orb level handling", () => {
  it("clamps anything to a level in [0, 1]", () => {
    expect([0.4, 2, -1, NaN, Infinity, "0.5", undefined].map(safeLevel)).toEqual([0.4, 1, 0, 0, 0, 0.5, 0]);
  });

  it("clamps the visibility boosts to One Voice's ranges", () => {
    expect([0.9, 5, -1, NaN, undefined].map(safeGlowBoost)).toEqual([0.9, 2, 0, 0, 0]);
    expect([0.35, 5, -1, NaN, undefined].map(safeSolidBoost)).toEqual([0.35, 0.5, 0, 0, 0]);
  });

  it("smooths with a fast attack and a slower release", () => {
    const dt = 1 / 60;
    const up = envelope(0, 1, ATT_AUDIO, DEC_AUDIO, dt);
    const down = 1 - envelope(1, 0, ATT_AUDIO, DEC_AUDIO, dt);
    expect(up).toBeGreaterThan(down);
    expect(up).toBeLessThanOrEqual(1);
    expect(envelope(0.3, 0.3, ATT_AUDIO, DEC_AUDIO, dt)).toBe(0.3);
  });

  it("uses a coarser sphere on small orbs", () => {
    expect(detailForSize(44)).toBeLessThan(detailForSize(200));
    expect(detailForSize(200)).toBe(5);
    expect(detailForSize(NaN)).toBe(3);
  });
});
