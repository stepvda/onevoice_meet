/**
 * The assistant orb's per-state look and its animation tunables, as a pure
 * module (no React, no three.js, no CSS), so the WebGL scene, the CSS fallback
 * and the tests all read the same numbers.
 *
 * Ported from TI One Voice (react/frontend/src/components/voiceOrbParams.js
 * and the tunables at the top of VoiceOrb.jsx), with palette 'phase' and the
 * default voice look only. That look's tints are white and its multipliers 1,
 * so every colour and number below is One Voice's own, unchanged.
 */

/** The states the Meet assistant bar knows. */
export type AssistantOrbState = "idle" | "listening" | "transcribing" | "thinking" | "speaking";

/** One Voice's phase names. Meet's "thinking" is One Voice's "chatting". */
export type OrbPhase = "idle" | "listening" | "transcribing" | "chatting" | "speaking";

export interface OrbLook {
  /** Body colour. */
  a: string;
  /** Rim / highlight colour. */
  b: string;
  disp: number;
  speed: number;
  audioGain: number;
  glow: number;
  fresnel: number;
  /** Revolutions: rotation.y advances by spin * 0.25 rev/s; the sign is the direction. */
  spin: number;
  pulse: number;
  halo: number;
  shellBoost: number;
}

/**
 * One Voice's STATES, palette 'phase', exact colours. Every number here is
 * lerped toward, never snapped.
 */
export const STATES: Readonly<Record<OrbPhase, Readonly<OrbLook>>> = {
  idle: {
    a: "#1b2b4d", b: "#5c82d8",
    disp: 0.055, speed: 0.16, audioGain: 0.35, glow: 0.55,
    fresnel: 3.0, spin: 0.04, pulse: 0.0, halo: 0.5, shellBoost: 1.5,
  },
  listening: {
    a: "#0b4f58", b: "#3df0dc",
    disp: 0.115, speed: 0.44, audioGain: 2.40, glow: 1.05,
    fresnel: 2.6, spin: 0.10, pulse: 0.0, halo: 0.9, shellBoost: 1.9,
  },
  // Spins as fast as chatting (6 rev/s) but the other way around the
  // vertical axis.
  transcribing: {
    a: "#2a2170", b: "#7f8cf5",
    disp: 0.085, speed: 0.60, audioGain: 0.60, glow: 0.90,
    fresnel: 2.6, spin: -24.0, pulse: 0.45, halo: 0.80, shellBoost: 1.6,
  },
  // 24.0 is 6 turns per second: a rapid, clearly "working" spin.
  chatting: {
    a: "#3a1a7a", b: "#ab72ff",
    disp: 0.098, speed: 0.88, audioGain: 0.45, glow: 1.05,
    fresnel: 2.4, spin: 24.0, pulse: 1.0, halo: 1.0, shellBoost: 1.7,
  },
  speaking: {
    a: "#7d2b05", b: "#ffb44d",
    disp: 0.150, speed: 0.64, audioGain: 2.60, glow: 1.45,
    fresnel: 2.3, spin: 0.14, pulse: 0.0, halo: 1.15, shellBoost: 2.0,
  },
};

export const PHASES = Object.keys(STATES) as OrbPhase[];

const STATE_TO_PHASE: Readonly<Record<AssistantOrbState, OrbPhase>> = {
  idle: "idle",
  listening: "listening",
  // Meet writes down everything people say, most of it not for the
  // assistant: One Voice's fast "transcribing" spin read as "about to
  // answer" after every sentence. Only thinking spins.
  transcribing: "listening",
  thinking: "chatting",
  speaking: "speaking",
};

/** A Meet state, normalised: anything unknown is "idle". */
export function normaliseState(state: unknown): AssistantOrbState {
  return typeof state === "string" && Object.prototype.hasOwnProperty.call(STATE_TO_PHASE, state)
    ? (state as AssistantOrbState)
    : "idle";
}

/** The One Voice phase for a Meet state; anything unknown is "idle". */
export function phaseForState(state: unknown): OrbPhase {
  return STATE_TO_PHASE[normaliseState(state)];
}

/** The look the orb lerps toward for a One Voice phase (unknown: idle). */
export function stateParams(phase: unknown): Readonly<OrbLook> {
  return typeof phase === "string" && Object.prototype.hasOwnProperty.call(STATES, phase)
    ? STATES[phase as OrbPhase]
    : STATES.idle;
}

/** The look for a Meet state (unknown: idle). */
export function lookForState(state: unknown): Readonly<OrbLook> {
  return STATES[phaseForState(state)];
}

/** Period of the CSS fallback's breathe animation, per Meet state. */
export const FALLBACK_PERIOD: Readonly<Record<AssistantOrbState, string>> = {
  idle: "5.2s",
  listening: "2.6s",
  transcribing: "2.6s",
  thinking: "1.7s",
  speaking: "1.2s",
};

/* ------------------------------------------------------------------ *
 * Tunables (One Voice's values unless marked)
 * ------------------------------------------------------------------ */

/** The default voice look's sphere: radius multiplier 1, icosphere detail 5. */
export const LOOK_RADIUS = 1.0;
export const LOOK_DETAIL = 5;

/**
 * Icosphere subdivision for an orb of `size` CSS px. Meet addition: One Voice
 * draws the default look at detail 5 on a 150-380 px stage; on a 44 px orb
 * those facets would be 2-3 px wide and the edge lattice would read as hatching
 * rather than cut glass, so small orbs use a coarser sphere.
 */
export function detailForSize(size: number): number {
  if (!(size > 0)) return 3;
  if (size >= 140) return LOOK_DETAIL;
  if (size >= 80) return 4;
  return 3;
}

export const MAX_DPR = 2;
/** Clamp a frame delta so a restored background tab never jumps. */
export const MAX_DT = 0.05;

// Attack / release time constants (seconds) for the audio envelopes.
export const ATT_AUDIO = 0.016;
export const DEC_AUDIO = 0.11;
export const ATT_GLOW = 0.03;
export const DEC_GLOW = 0.18;
export const ATT_BAND = 0.028;
export const DEC_BAND = 0.16;

// Heartbeat swell: loudness swells the sphere fast and it eases back slowly,
// with a soft extra beat on loudness onsets.
export const HEART_ATT = 0.035;
export const HEART_DEC = 0.45;
export const HEART_GAIN = 0.22;
export const BEAT_GAIN = 0.075;
export const BEAT_REFRACTORY = 0.2;
export const BEAT_THRESHOLD = 1.26;

/** How fast per-state parameters and colours converge (seconds). */
export const PARAM_TAU = 0.3;
export const COLOR_TAU = 0.38;

/** Fraction of the body colour used as the shader's colour floor, in sRGB. */
export const FLOOR_SCALE = 0.55;
export const MAX_GLOW = 3.0;

/**
 * Meet additions, for CPU on laptops that are also decoding video.
 *  - A level not refreshed within LEVEL_STALE_MS counts as silence, so a
 *    producer that stops calling setLevel cannot leave the sphere swollen.
 *  - Once idle and settled, the sphere redraws at IDLE_FPS instead of every
 *    display frame; its idle motion is slow enough not to show the difference.
 *  - SETTLE_S: how long after entering idle the full-rate loop keeps running
 *    so the spin, colour and swell ease back instead of jumping.
 */
export const LEVEL_STALE_MS = 400;
export const IDLE_FPS = 8;
export const SETTLE_S = 2.5;

/* ------------------------------------------------------------------ *
 * Small numeric helpers
 * ------------------------------------------------------------------ */

/** Frame-rate independent exponential approach toward `target`. */
export function approach(current: number, target: number, tau: number, dt: number): number {
  if (tau <= 0) return target;
  const k = 1 - Math.exp(-dt / tau);
  return current + (target - current) * k;
}

/** Asymmetric envelope: snappy on the way up, lazy on the way down. */
export function envelope(current: number, target: number, attack: number, release: number, dt: number): number {
  return approach(current, target, target > current ? attack : release, dt);
}

export function clamp01(v: number): number {
  return v > 1 ? 1 : v < 0 ? 0 : v;
}

/** glowBoost is 0..2; anything else (or unset) means "unchanged look". */
export function safeGlowBoost(v: unknown): number {
  const n = Number(v);
  if (!Number.isFinite(n) || n <= 0) return 0;
  return n > 2 ? 2 : n;
}

/** solidBoost is 0..0.5; anything else (or unset) means "unchanged look". */
export function safeSolidBoost(v: unknown): number {
  const n = Number(v);
  if (!Number.isFinite(n) || n <= 0) return 0;
  return n > 0.5 ? 0.5 : n;
}

/** Any input to a level in [0, 1]; NaN, strings and the like become 0. */
export function safeLevel(v: unknown): number {
  const n = Number(v);
  return Number.isFinite(n) ? clamp01(n) : 0;
}

/** '#rrggbb' -> 'rgb(r,g,b)' with every channel scaled in sRGB. */
export function scaledRgbString(hex: string, k: number): string {
  const h = hex.replace("#", "");
  const r = Math.round(parseInt(h.slice(0, 2), 16) * k);
  const g = Math.round(parseInt(h.slice(2, 4), 16) * k);
  const b = Math.round(parseInt(h.slice(4, 6), 16) * k);
  return `rgb(${r},${g},${b})`;
}
