/**
 * The assistant orb's WebGL scene: TI One Voice's voice-mode sphere
 * (react/frontend/src/components/VoiceOrb.jsx), ported for a small box.
 *
 * An icosphere drawn twice, as translucent flat-shaded panes and as its own
 * wireframe edge lattice, displaced in the vertex shader by simplex-noise fbm,
 * plus a soft halo billboard behind it. The per-state look (orbParams.ts) is
 * lerped every frame; the audio level drives displacement, glow and a
 * heartbeat swell; thinking and transcribing spin fast in opposite directions.
 *
 * three.js is never imported at runtime here, only its types: AssistantOrb
 * loads this module and three with dynamic imports and passes three in, so
 * both stay out of the main bundle.
 *
 * Loop policy (Meet addition; the orb shares a laptop with video decoding):
 *   off     - the tab is hidden or the orb is off screen: nothing runs.
 *   static  - prefers-reduced-motion: one frame per state change, no loop.
 *   raf     - any non-idle state, or idle while the sphere is still easing
 *             back (SETTLE_S): a requestAnimationFrame loop.
 *   idle    - idle and settled: a timer redraw at IDLE_FPS.
 */
import type * as THREE from "three";
import {
  ATT_AUDIO, ATT_BAND, ATT_GLOW, BEAT_GAIN, BEAT_REFRACTORY, BEAT_THRESHOLD,
  COLOR_TAU, DEC_AUDIO, DEC_BAND, DEC_GLOW, FLOOR_SCALE, HEART_ATT, HEART_DEC,
  HEART_GAIN, IDLE_FPS, LEVEL_STALE_MS, LOOK_RADIUS, MAX_DPR, MAX_DT, MAX_GLOW,
  PARAM_TAU, PHASES, SETTLE_S, STATES, approach, clamp01, envelope,
  scaledRgbString, type OrbPhase,
} from "./orbParams";

/** The parts of three.js the scene uses (destructured, so the bundler can drop the rest). */
export type ThreeKit = Pick<
  typeof THREE,
  | "Color"
  | "Group"
  | "IcosahedronGeometry"
  | "Mesh"
  | "NormalBlending"
  | "PerspectiveCamera"
  | "PlaneGeometry"
  | "SRGBColorSpace"
  | "Scene"
  | "ShaderMaterial"
  | "WebGLRenderer"
>;

/** Written by the component, read by every frame. Never triggers a React render. */
export interface OrbLive {
  phase: OrbPhase;
  /** Last level pushed through setLevel, 0..1. */
  level: number;
  /** performance.now() of that push. */
  levelAt: number;
  /** 0..2, multiplies the glow term (edges and sparkles); 0 is One Voice's main-orb look. */
  glowBoost: number;
  /** 0..0.5, raises pane and edge opacity; 0 is One Voice's main-orb look. */
  solidBoost: number;
}

export interface OrbSceneOptions {
  live: OrbLive;
  /** Icosphere subdivision. */
  detail: number;
  reduceMotion: boolean;
  /** The WebGL context was lost: the caller should switch to the CSS orb. */
  onContextLost: () => void;
}

export interface OrbScene {
  /** The phase changed: re-evaluate the loop (and repaint the static frame). */
  wake(): void;
  dispose(): void;
}

const CORE_RADIUS = 1.0; // the crystal panes
const SHELL_RADIUS = 1.002; // the edge lattice, sitting exactly on them

/* ------------------------------------------------------------------ *
 * GLSL (One Voice's shaders, unchanged)
 * ------------------------------------------------------------------ */

/**
 * 3D simplex noise: Perlin's simplex construction with a branchless corner
 * ordering and a sin-based gradient hash, so no permutation texture is needed.
 * Returns roughly [-1, 1].
 */
const GLSL_NOISE = /* glsl */ `
vec3 hash33(vec3 p) {
  vec3 h = vec3(
    dot(p, vec3(127.1, 311.7,  74.7)),
    dot(p, vec3(269.5, 183.3, 246.1)),
    dot(p, vec3(113.5, 271.9, 124.6))
  );
  return -1.0 + 2.0 * fract(sin(h) * 43758.5453123);
}

vec3 grad33(vec3 p) {
  vec3 g = hash33(p);
  return g * inversesqrt(max(dot(g, g), 1e-6));
}

float snoise3(vec3 v) {
  const float F3 = 0.3333333333;
  const float G3 = 0.1666666667;

  vec3 s  = floor(v + dot(v, vec3(F3)));
  vec3 x0 = v - s + dot(s, vec3(G3));

  vec3 e  = step(vec3(0.0), x0 - x0.yzx);
  vec3 i1 = e * (1.0 - e.zxy);
  vec3 i2 = 1.0 - e.zxy * (1.0 - e);

  vec3 x1 = x0 - i1 + G3;
  vec3 x2 = x0 - i2 + 2.0 * G3;
  vec3 x3 = x0 - 1.0 + 3.0 * G3;

  vec4 w = max(0.6 - vec4(dot(x0, x0), dot(x1, x1), dot(x2, x2), dot(x3, x3)), 0.0);
  w = w * w;
  w = w * w;

  vec4 d = vec4(
    dot(grad33(s),       x0),
    dot(grad33(s + i1),  x1),
    dot(grad33(s + i2),  x2),
    dot(grad33(s + 1.0), x3)
  );

  return clamp(40.0 * dot(d, w), -1.0, 1.0);
}

// 4 octaves, each rotated in xy so they never line up into grid artefacts.
float fbm3(vec3 p) {
  float amp = 0.5;
  float sum = 0.0;
  float norm = 0.0;
  for (int i = 0; i < 4; i++) {
    sum  += amp * snoise3(p);
    norm += amp;
    p *= 2.03;
    p.xy = mat2(0.80, 0.60, -0.60, 0.80) * p.xy;
    amp *= 0.5;
  }
  return sum / norm;
}
`;

/** Shared displacement vertex shader (three injects attributes, matrices and precision). */
const VERT = /* glsl */ `
uniform float uTime;
uniform float uAudio;
uniform float uLow;
uniform float uBandLow;
uniform float uBandMid;
uniform float uBandHigh;
uniform float uDisp;
uniform float uNoiseSpeed;
uniform float uPulse;
uniform float uFreq;
uniform float uSeed;
uniform float uDispScale;

varying vec3  vNormal;
varying vec3  vView;
varying vec3  vDir;
varying vec3  vObjPos;
varying vec3  vViewPos;
varying float vNoise;
varying float vRidge;

${GLSL_NOISE}

void main() {
  vec3 nrm = normalize(normal);
  vDir = nrm;
  float t = uTime * uNoiseSpeed;

  // Large, slow body deformation.
  vec3 q = nrm * uFreq + vec3(uSeed, t * 0.55 + uSeed, -t * 0.35);
  float n = fbm3(q);

  // Fast fine ripple, really only visible when there is audio.
  float rip = snoise3(nrm * (uFreq * 2.7) + vec3(-t * 1.6, t * 1.15, t * 0.8 + uSeed));

  // Rotating band around the sphere: the "working" pulse, independent of audio.
  float ang  = atan(nrm.z, nrm.x);
  float band = sin(ang * 2.0 - uTime * 2.4 + nrm.y * 3.0);
  band = pow(clamp(band, 0.0, 1.0), 3.0);

  // Idle breathing.
  float breathe = sin(uTime * 0.75 + uSeed) * 0.5 + 0.5;

  float amp = uDisp * uDispScale * (0.50 + 1.55 * uAudio);
  float d = n * amp;
  d += rip * amp * 0.55 * (0.22 + 0.95 * uBandMid);
  d += sin(nrm.y * 6.0 + uTime * 3.1) * amp * 0.30 * uBandLow;
  d += band * uPulse * uDisp * (0.85 + 0.95 * uBandLow);
  d += breathe * uDisp * 0.28;

  vec3 displaced = position + nrm * d;

  vNoise = n;
  vRidge = 1.0 - abs(n);

  vec4 mv = modelViewMatrix * vec4(displaced, 1.0);
  vNormal  = normalize(normalMatrix * nrm);
  vView    = normalize(-mv.xyz);
  vObjPos  = displaced;
  vViewPos = mv.xyz;

  gl_Position = projectionMatrix * mv;
}
`;

/** Flat-faceted translucent crystal panes, colour clamped to the state's palette. */
const FRAG = /* glsl */ `
uniform vec3  uColorA;
uniform vec3  uColorB;
uniform vec3  uColorFloor;
uniform float uGlow;
uniform float uOpacity;
uniform float uSolid;
uniform float uFresnel;
uniform float uAudio;
uniform float uBandLow;
uniform float uBandMid;
uniform float uBandHigh;
uniform float uAlphaPow;
uniform float uTime;
uniform float uNoiseSpeed;

varying vec3  vNormal;
varying vec3  vView;
varying vec3  vObjPos;
varying vec3  vViewPos;

void main() {
  // Derivative normals: every fragment of a triangle gets that triangle's
  // normal, so the low-poly geometry shades as flat panes.
  vec3 No = normalize(cross(dFdx(vObjPos), dFdy(vObjPos)));
  vec3 Nv = normalize(cross(dFdx(vViewPos), dFdy(vViewPos)));
  vec3 V  = normalize(vView);

  float h = fract(sin(dot(floor(No * 24.0), vec3(12.9898, 78.233, 37.719))) * 43758.5453);

  float shade = clamp(dot(Nv, normalize(vec3(0.30, 0.62, 0.74))), 0.0, 1.0);

  // A light orbiting the gem in object space; mid-band energy steers it.
  float a1 = uTime * (0.32 + uNoiseSpeed * 0.22) + uBandMid * 1.7;
  vec3 L = normalize(vec3(cos(a1), 0.45 + 0.40 * sin(uTime * 0.31 + uBandLow * 1.5), sin(a1)));
  float glint = pow(clamp(dot(No, L), 0.0, 1.0), 18.0) * (0.9 + 3.4 * uBandMid + 1.3 * uAudio);

  // Each pane is permanently assigned to one band (its tier).
  float tier = fract(h * 7.31 + 0.137);
  float tierAmp = tier < 0.34 ? uBandLow : (tier < 0.67 ? uBandMid : uBandHigh);
  float wave = 0.5 + 0.5 * sin(dot(No, L) * 9.0 - uTime * 3.4);
  float tw = pow(clamp(dot(No, L), 0.0, 1.0), 4.0) * (0.22 + 0.78 * wave) * tierAmp * 2.8;

  vec3 pane = mix(uColorA, uColorB, 0.30 + 0.55 * h);
  vec3 col = pane * (0.50 + 0.55 * shade);
  vec3 sparkleCol = mix(uColorB, vec3(1.0), 0.55);
  col += sparkleCol * (glint + tw) * uGlow;

  col = clamp(col, uColorFloor * 0.30, sparkleCol);

  float ndv = clamp(dot(normalize(vNormal), V), 0.0, 1.0);
  float alpha = uOpacity * (0.24 + 0.14 * h + 0.18 * shade) * (1.0 + uSolid);
  alpha += (glint * 0.32 + tw * 0.26) * uGlow * (1.0 + 0.5 * uSolid);
  alpha *= 0.55 + 0.45 * smoothstep(0.0, 0.30, ndv);
  alpha *= (0.82 + 0.34 * uAudio + 0.16 * uBandHigh) * (1.0 + 0.35 * uSolid);

  gl_FragColor = vec4(col, clamp(alpha, 0.0, 0.82 + 0.15 * uSolid));
}
`;

/** The facet edges: the same geometry as wireframe, answering hardest to the high band. */
const GLASS_FRAG = /* glsl */ `
uniform vec3  uColorB;
uniform float uGlow;
uniform float uOpacity;
uniform float uSolid;
uniform float uAudio;
uniform float uBandHigh;
uniform float uBandLow;

varying vec3  vNormal;
varying vec3  vView;

void main() {
  float ndv = clamp(dot(normalize(vNormal), normalize(vView)), 0.0, 1.0);
  vec3 edge = mix(uColorB, vec3(1.0), 0.45);
  vec3 col = edge * (0.60 + 1.15 * uAudio + 0.85 * uBandHigh + 0.25 * uBandLow) * uGlow;
  float alpha = uOpacity * (0.28 + 0.45 * ndv) * (0.72 + 0.55 * uAudio + 0.45 * uBandHigh) * (1.0 + 0.6 * uSolid);
  gl_FragColor = vec4(col, clamp(alpha, 0.0, 0.75 + 0.2 * uSolid));
}
`;

const HALO_VERT = /* glsl */ `
varying vec2 vUv;
void main() {
  vUv = uv;
  gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
}
`;

/** Soft billboard behind the sphere; the gaussian is forced to zero before the quad's edge. */
const HALO_FRAG = /* glsl */ `
uniform vec3  uColorB;
uniform float uGlow;
uniform float uAudio;
uniform float uBandLow;

varying vec2 vUv;

void main() {
  vec2 p = (vUv - 0.5) * 2.0;
  float r = length(p);

  float core = exp(-r * r * 6.0);
  float wide = exp(-r * r * 1.7) * 0.45;

  float i = (core * 0.75 + wide) * uGlow * (0.40 + 0.85 * uAudio + 0.40 * uBandLow);
  i *= smoothstep(1.0, 0.5, r);
  i = clamp(i, 0.0, 0.55);

  gl_FragColor = vec4(uColorB, i);
}
`;

/* ------------------------------------------------------------------ *
 * Scene
 * ------------------------------------------------------------------ */

type Mode = "off" | "static" | "raf" | "idle";

/**
 * Build the scene inside `container` (it gets the canvas). Throws if the
 * renderer cannot be created; the caller falls back to the CSS orb.
 */
export function buildOrbScene(three: ThreeKit, container: HTMLElement, opts: OrbSceneOptions): OrbScene {
  const { live, detail, reduceMotion, onContextLost } = opts;

  const renderer = new three.WebGLRenderer({
    alpha: true,
    antialias: true,
    premultipliedAlpha: false,
    powerPreference: "low-power", // decoration, not a game
    failIfMajorPerformanceCaveat: false,
  });

  const disposables: { dispose(): void }[] = [];
  let gone = false;

  renderer.setClearColor(0x000000, 0);
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, MAX_DPR));
  renderer.outputColorSpace = three.SRGBColorSpace;

  const canvas = renderer.domElement;
  canvas.className = "assistant-orb__canvas";
  container.appendChild(canvas);

  const scene = new three.Scene();
  const camera = new three.PerspectiveCamera(38, 1, 0.1, 100);
  camera.position.set(0, 0, 4);

  // `group` spins about the world vertical axis; `tilt` holds the static gem
  // tilt inside it, so a fast spin stays upright instead of precessing.
  const group = new three.Group();
  const tilt = new three.Group();
  tilt.rotation.set(0.25, 0, 0.12);
  group.add(tilt);
  scene.add(group);

  const idle = STATES.idle;
  const makeUniforms = (seed: number, opacity: number, fresnel: number) => ({
    uTime: { value: 0 },
    uAudio: { value: 0 },
    uLow: { value: 0 },
    uBandLow: { value: 0 },
    uBandMid: { value: 0 },
    uBandHigh: { value: 0 },
    uDisp: { value: idle.disp },
    uNoiseSpeed: { value: idle.speed },
    uPulse: { value: 0 },
    uFreq: { value: 1.9 },
    uSeed: { value: seed },
    uColorA: { value: new three.Color(idle.a) },
    uColorB: { value: new three.Color(idle.b) },
    uColorFloor: { value: new three.Color().setStyle(scaledRgbString(idle.a, FLOOR_SCALE)) },
    uGlow: { value: Math.min(MAX_GLOW, idle.glow) },
    uOpacity: { value: opacity },
    uSolid: { value: 0 },
    uFresnel: { value: fresnel },
    uAlphaPow: { value: 1 },
    // Both meshes share it, or the edges detach from the panes: crystals
    // breathe, they do not blob.
    uDispScale: { value: 0.1 },
  });

  // --- crystal panes -------------------------------------------------
  const coreGeo = new three.IcosahedronGeometry(CORE_RADIUS, detail);
  const coreUniforms = makeUniforms(3.7, 1.0, idle.fresnel);
  const coreMat = new three.ShaderMaterial({
    uniforms: coreUniforms,
    vertexShader: VERT,
    fragmentShader: FRAG,
    transparent: true,
    depthWrite: false,
    blending: three.NormalBlending,
  });
  const core = new three.Mesh(coreGeo, coreMat);
  core.renderOrder = 1;
  tilt.add(core);
  disposables.push(coreGeo, coreMat);

  // --- facet edges ---------------------------------------------------
  const shellGeo = new three.IcosahedronGeometry(SHELL_RADIUS, detail);
  const shellUniforms = makeUniforms(11.3, 0.55, 2.0);
  const shellMat = new three.ShaderMaterial({
    uniforms: shellUniforms,
    vertexShader: VERT,
    fragmentShader: GLASS_FRAG,
    transparent: true,
    depthWrite: false,
    wireframe: true,
    blending: three.NormalBlending,
  });
  const shell = new three.Mesh(shellGeo, shellMat);
  shell.renderOrder = 2;
  tilt.add(shell);
  disposables.push(shellGeo, shellMat);

  // --- halo billboard behind the sphere -------------------------------
  const haloGeo = new three.PlaneGeometry(6.4, 6.4);
  const haloUniforms = {
    uColorB: { value: new three.Color(idle.b) },
    uGlow: { value: idle.halo },
    uAudio: { value: 0 },
    uBandLow: { value: 0 },
  };
  const haloMat = new three.ShaderMaterial({
    uniforms: haloUniforms,
    vertexShader: HALO_VERT,
    fragmentShader: HALO_FRAG,
    transparent: true,
    depthWrite: false,
    depthTest: false,
    blending: three.NormalBlending,
  });
  const halo = new three.Mesh(haloGeo, haloMat);
  halo.position.z = -1.6;
  halo.renderOrder = 0;
  scene.add(halo);
  disposables.push(haloGeo, haloMat);

  const displaced = [coreUniforms, shellUniforms];

  // Per-phase target colours, parsed once rather than every frame.
  const targets = {} as Record<OrbPhase, { a: THREE.Color; b: THREE.Color; floor: THREE.Color }>;
  for (const p of PHASES) {
    targets[p] = {
      a: new three.Color(STATES[p].a),
      b: new three.Color(STATES[p].b),
      floor: new three.Color().setStyle(scaledRgbString(STATES[p].a, FLOOR_SCALE)),
    };
  }

  /* ---------- sizing ---------- */
  // Distance the camera so the sphere plus breathing room fits the tighter axis.
  const FIT_RADIUS = SHELL_RADIUS + 0.35;
  function layout(w: number, h: number) {
    if (!w || !h) return;
    const aspect = w / h;
    camera.aspect = aspect;
    const vFov = (camera.fov * Math.PI) / 180;
    const hFov = 2 * Math.atan(Math.tan(vFov / 2) * aspect);
    const fov = Math.min(vFov, hFov);
    camera.position.z = (FIT_RADIUS / Math.tan(fov / 2)) * 1.06;
    camera.updateProjectionMatrix();
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, MAX_DPR));
    renderer.setSize(w, h, false);
  }
  const rect0 = container.getBoundingClientRect();
  layout(Math.round(rect0.width) || 44, Math.round(rect0.height) || 44);

  /* ---------- animation state ---------- */
  const cur = { ...idle, pulse: 0, glowBoost: live.glowBoost, solidBoost: live.solidBoost };
  const curA = new three.Color(idle.a);
  const curB = new three.Color(idle.b);
  const curFloor = new three.Color().setStyle(scaledRgbString(idle.a, FLOOR_SCALE));

  let envAudio = 0;
  let envLow = 0;
  let envGlow = 0;
  let envBandLow = 0;
  let envBandMid = 0;
  let envBandHigh = 0;
  let envHeart = 0;
  let beatAvg = 0;
  let beatPulse = 0;
  let lastBeatAt = -1;
  let elapsed = 0;
  // Elapsed time at which the phase last became idle; null while not idle.
  // Mounting idle counts as already settled: `cur` starts on the idle look.
  let idleSince: number | null = live.phase === "idle" ? -SETTLE_S - 1 : null;
  let settled = live.phase === "idle";

  /**
   * Advance by `dt` seconds and draw one frame. `dt = 0` redraws the current
   * state without moving anything.
   */
  function step(dt: number) {
    elapsed += dt;
    const phase = live.phase;
    const target = STATES[phase];

    // A level nobody has refreshed lately is silence.
    const fresh = performance.now() - live.levelAt < LEVEL_STALE_MS;
    const level = fresh ? live.level : 0;

    /* --- audio drive ------------------------------------------------ */
    // Meet pushes one level and no spectrum bands, so the bands are derived
    // from the level the way One Voice does for a TTS source without bands.
    let rawDrive = 0;
    let rawLow = 0;
    let rawGlow = 0;
    let rawBandLow = 0;
    let rawBandMid = 0;
    let rawBandHigh = 0;

    if (phase === "speaking") {
      if (fresh) {
        rawLow = clamp01(level * 1.4);
        rawDrive = rawLow;
        rawGlow = clamp01(level * 1.8);
        rawBandLow = rawLow;
        rawBandMid = rawLow * 0.8;
        rawBandHigh = rawLow * 0.5;
      } else {
        // No level wired up (or it stopped): keep the orb visibly talking.
        const s = 0.42 + 0.3 * Math.sin(elapsed * 7.3) + 0.16 * Math.sin(elapsed * 2.9);
        rawDrive = clamp01(s);
        rawLow = rawDrive;
        rawGlow = rawDrive;
        rawBandLow = rawDrive * 0.9;
        rawBandMid = rawDrive * 0.7;
        rawBandHigh = rawDrive * 0.45;
      }
    } else if (phase === "listening") {
      rawDrive = level;
      rawLow = level;
      rawGlow = level;
      rawBandLow = level;
      rawBandMid = level * 0.8;
      rawBandHigh = level * 0.5;
    } else if (phase === "chatting" || phase === "transcribing") {
      const s = 0.35 + 0.25 * Math.sin(elapsed * 3.1);
      rawDrive = s;
      rawLow = s * 0.5;
      rawGlow = s;
      rawBandLow = s * 0.45;
      rawBandMid = s * 0.3;
      rawBandHigh = s * 0.2;
    }

    // Gentle gamma so quiet speech still moves the surface.
    rawDrive = Math.pow(clamp01(rawDrive), 0.7);
    rawGlow = Math.pow(clamp01(rawGlow), 0.7);

    /* --- heartbeat ---------------------------------------------------- */
    // Idle contributes nothing, so room noise cannot make a resting orb twitch.
    const rawLoud = phase === "idle" ? 0 : Math.pow(clamp01(phase === "speaking" ? level * 1.4 : level), 0.8);
    envHeart = envelope(envHeart, rawLoud, HEART_ATT, HEART_DEC, dt);
    beatAvg = approach(beatAvg, rawLoud, 0.7, dt);
    if (rawLoud > beatAvg * BEAT_THRESHOLD + 0.05 && elapsed - lastBeatAt > BEAT_REFRACTORY) {
      beatPulse = Math.min(1, beatPulse + 0.9);
      lastBeatAt = elapsed;
    }
    beatPulse = approach(beatPulse, 0, 0.16, dt);

    envAudio = envelope(envAudio, rawDrive, ATT_AUDIO, DEC_AUDIO, dt);
    envLow = envelope(envLow, clamp01(rawLow), ATT_AUDIO, DEC_AUDIO, dt);
    envGlow = envelope(envGlow, rawGlow, ATT_GLOW, DEC_GLOW, dt);
    envBandLow = envelope(envBandLow, clamp01(rawBandLow), ATT_BAND, DEC_BAND, dt);
    envBandMid = envelope(envBandMid, clamp01(rawBandMid), ATT_BAND, DEC_BAND, dt);
    envBandHigh = envelope(envBandHigh, clamp01(rawBandHigh), ATT_BAND, DEC_BAND, dt);

    /* --- parameter + colour lerp ------------------------------------ */
    cur.disp = approach(cur.disp, target.disp, PARAM_TAU, dt);
    cur.speed = approach(cur.speed, target.speed, PARAM_TAU, dt);
    cur.audioGain = approach(cur.audioGain, target.audioGain, PARAM_TAU, dt);
    cur.glow = approach(cur.glow, target.glow, PARAM_TAU, dt);
    cur.fresnel = approach(cur.fresnel, target.fresnel, PARAM_TAU, dt);
    cur.spin = approach(cur.spin, target.spin, PARAM_TAU, dt);
    cur.pulse = approach(cur.pulse, target.pulse, PARAM_TAU, dt);
    cur.halo = approach(cur.halo, target.halo, PARAM_TAU, dt);
    cur.shellBoost = approach(cur.shellBoost, target.shellBoost, PARAM_TAU, dt);
    // Lerped too, so a caller that boosts only some states never jumps.
    cur.glowBoost = approach(cur.glowBoost, live.glowBoost, PARAM_TAU, dt);
    cur.solidBoost = approach(cur.solidBoost, live.solidBoost, PARAM_TAU, dt);

    const tc = targets[phase];
    const ck = 1 - Math.exp(-dt / COLOR_TAU);
    curA.lerp(tc.a, ck);
    curB.lerp(tc.b, ck);
    curFloor.lerp(tc.floor, ck);

    const drive = clamp01(envAudio * cur.audioGain);
    const lowDrive = clamp01(envLow * cur.audioGain);
    const glowDrive = clamp01(envGlow * cur.audioGain);
    const bandLowDrive = clamp01(envBandLow * 1.2);
    const bandMidDrive = clamp01(envBandMid * 1.35);
    const bandHighDrive = clamp01(envBandHigh * 1.55);

    /* --- push uniforms ---------------------------------------------- */
    for (let i = 0; i < displaced.length; i++) {
      const u = displaced[i];
      // The edge lattice (index 1) reacts a touch harder than the panes.
      const boost = i === 0 ? 1 : cur.shellBoost;
      u.uTime.value = elapsed;
      u.uAudio.value = drive;
      u.uLow.value = lowDrive;
      u.uBandLow.value = bandLowDrive;
      u.uBandMid.value = bandMidDrive;
      u.uBandHigh.value = bandHighDrive;
      u.uDisp.value = cur.disp * boost;
      u.uNoiseSpeed.value = cur.speed * (i === 0 ? 1 : 1.15);
      u.uPulse.value = cur.pulse;
      u.uGlow.value = Math.min(MAX_GLOW, cur.glow * (1 + cur.glowBoost) * (0.75 + 0.55 * glowDrive));
      u.uSolid.value = cur.solidBoost;
      u.uFresnel.value = cur.fresnel;
      u.uColorA.value.copy(curA);
      u.uColorB.value.copy(curB);
      u.uColorFloor.value.copy(curFloor);
    }

    haloUniforms.uColorB.value.copy(curB);
    haloUniforms.uGlow.value = cur.halo;
    haloUniforms.uAudio.value = glowDrive;
    haloUniforms.uBandLow.value = bandLowDrive;

    /* --- motion ----------------------------------------------------- */
    group.rotation.y += cur.spin * dt * Math.PI * 2 * 0.25;
    tilt.rotation.x = 0.25 + Math.sin(elapsed * 0.23) * 0.09;
    // Systole/diastole: loud -> bigger, always easing back, a soft accent on
    // each onset, a low-band push and a faint resting breath.
    const swell = 1
      + envHeart * HEART_GAIN
      + beatPulse * BEAT_GAIN
      + bandLowDrive * 0.035
      + Math.sin(elapsed * 0.62) * 0.014;
    group.scale.setScalar(swell * LOOK_RADIUS);
    halo.scale.setScalar(1 + glowDrive * 0.12 + bandLowDrive * 0.05 + beatPulse * 0.08);

    renderer.render(scene, camera);

    /* --- settle tracking (Meet: decides when idle may drop to IDLE_FPS) */
    if (phase !== "idle") {
      idleSince = null;
      settled = false;
    } else {
      if (idleSince === null) idleSince = elapsed;
      settled = elapsed - idleSince > SETTLE_S
        && envHeart < 1e-3 && envAudio < 1e-3 && envGlow < 1e-3 && beatPulse < 1e-3;
    }
  }

  /* ---------- loop ---------- */
  let mode: Mode = "off";
  let raf = 0;
  let timer: ReturnType<typeof setTimeout> | 0 = 0;
  let staticPending = 0;
  let last = performance.now();
  let onScreen = true;

  function desiredMode(): Mode {
    if (gone || !onScreen || document.hidden) return "off";
    if (reduceMotion) return "static";
    if (live.phase !== "idle" || !settled) return "raf";
    return "idle";
  }

  function stopLoops() {
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
    if (timer) clearTimeout(timer);
    timer = 0;
  }

  function frame(now: number) {
    raf = 0;
    if (gone || mode !== "raf") return;
    const dt = Math.min(MAX_DT, Math.max(0, (now - last) / 1000));
    last = now;
    step(dt);
    if (desiredMode() === "raf") raf = requestAnimationFrame(frame);
    else schedule();
  }

  function idleTick() {
    timer = 0;
    if (gone || mode !== "idle") return;
    const now = performance.now();
    // The idle motion is slow; a larger clamp than MAX_DT keeps it at real speed.
    const dt = Math.min(0.25, Math.max(0, (now - last) / 1000));
    last = now;
    step(dt);
    if (desiredMode() === "idle") timer = setTimeout(idleTick, 1000 / IDLE_FPS);
    else schedule();
  }

  /** Paint one frame now and one at the target look (reduced motion, resizes while stopped). */
  function requestStatic() {
    if (gone || staticPending) return;
    staticPending = requestAnimationFrame(() => {
      staticPending = 0;
      if (gone) return;
      step(0);
      // One large step so the lerps land on the new state's look instead of
      // creeping toward it over frames that will never be drawn.
      step(PARAM_TAU * 6);
    });
  }

  function schedule() {
    const want = desiredMode();
    if (want === mode) return;
    stopLoops();
    mode = want;
    last = performance.now();
    if (want === "raf") raf = requestAnimationFrame(frame);
    else if (want === "idle") timer = setTimeout(idleTick, 1000 / IDLE_FPS);
    else if (want === "static") requestStatic();
  }

  /* ---------- observers ---------- */
  let ro: ResizeObserver | null = null;
  if (typeof ResizeObserver !== "undefined") {
    ro = new ResizeObserver((entries) => {
      if (gone) return;
      const r = entries[0]?.contentRect;
      if (!r) return;
      layout(Math.round(r.width), Math.round(r.height));
      // setSize clears the canvas: repaint at once rather than at the next tick.
      step(0);
    });
    ro.observe(container);
  }

  let io: IntersectionObserver | null = null;
  if (typeof IntersectionObserver !== "undefined") {
    io = new IntersectionObserver((entries) => {
      const entry = entries[entries.length - 1];
      if (!entry || gone) return;
      onScreen = entry.isIntersecting;
      schedule();
    });
    io.observe(container);
  }

  function onVisibility() {
    schedule();
  }
  document.addEventListener("visibilitychange", onVisibility);

  /* ---------- context loss => CSS fallback ---------- */
  let lost = false;
  function onLost(ev: Event) {
    ev.preventDefault();
    lost = true;
    stopLoops();
    mode = "off";
    if (!gone) onContextLost();
  }
  canvas.addEventListener("webglcontextlost", onLost, false);

  // Paint one frame so the orb exists before any loop starts.
  step(0);
  schedule();

  return {
    wake() {
      if (gone) return;
      if (desiredMode() === "static") requestStatic();
      else schedule();
    },
    dispose() {
      if (gone) return;
      gone = true;
      stopLoops();
      if (staticPending) cancelAnimationFrame(staticPending);
      staticPending = 0;
      document.removeEventListener("visibilitychange", onVisibility);
      canvas.removeEventListener("webglcontextlost", onLost, false);
      ro?.disconnect();
      io?.disconnect();
      group.clear();
      scene.clear();
      for (const d of disposables) {
        try {
          d.dispose();
        } catch {
          /* already disposed */
        }
      }
      try {
        renderer.dispose();
      } catch {
        /* noop */
      }
      if (!lost) {
        try {
          // Without this the GL context outlives the element, and a few
          // mount/unmount cycles exhaust the browser's context budget.
          renderer.forceContextLoss();
        } catch {
          /* context may already be lost */
        }
      }
      canvas.remove();
    },
  };
}
