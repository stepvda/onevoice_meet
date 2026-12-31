/**
 * AssistantOrb: the TI Assistant's state indicator in the Meet chat panel,
 * TI One Voice's voice-mode orb in a small box of its own.
 *
 *   <AssistantOrb state="idle|listening|transcribing|thinking|speaking"
 *                 size={44} ref={orbRef} />
 *   orbRef.current?.setLevel(level)   // 0..1, as often as the meter produces it
 *
 * The level is the live audio level: the speaker's mic while listening, the
 * assistant's voice while speaking. It goes straight into the animation loop
 * through the ref and never through React state, so pushing it at audio rate
 * renders nothing. A level that is not refreshed for LEVEL_STALE_MS counts as
 * silence; while speaking with no level at all, the sphere animates a
 * synthetic voice so it still reads as talking. Idle ignores the level, as in
 * One Voice, so room noise cannot make a resting orb twitch.
 *
 * Decorative (`aria-hidden`): the assistant bar announces the state in text.
 *
 * three.js and the scene (orbScene.ts) are imported dynamically, so they load
 * in their own chunks and only when a WebGL2 context is available. No WebGL2,
 * a failed import, a renderer that cannot be built, a lost context or a render
 * error all end on the CSS orb (assistantOrb.css). Under prefers-reduced-motion
 * nothing moves: one static frame per state.
 */
import {
  Component,
  forwardRef,
  memo,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
  type CSSProperties,
  type ErrorInfo,
  type ForwardedRef,
  type ReactNode,
} from "react";
import "./assistantOrb.css";
import {
  FALLBACK_PERIOD,
  detailForSize,
  lookForState,
  normaliseState,
  phaseForState,
  safeGlowBoost,
  safeLevel,
  safeSolidBoost,
  type AssistantOrbState,
} from "./orbParams";
import type { OrbLive, OrbScene, ThreeKit } from "./orbScene";

export type { AssistantOrbState } from "./orbParams";

export interface AssistantOrbHandle {
  /** Push the live audio level, 0..1. Never renders. */
  setLevel(level: number): void;
}

export interface AssistantOrbProps {
  /** Unknown values are treated as "idle". */
  state?: AssistantOrbState;
  /** Edge of the square box, CSS px. Default 44. */
  size?: number;
  /** Extra classes on the root, for layout only. */
  className?: string;
  /**
   * 0..2, brightens the edges and sparkles. Default 0: One Voice's main orb.
   * One Voice's small agent orb uses 0.9 so it reads on dark backgrounds.
   */
  glowBoost?: number;
  /** 0..0.5, makes the panes and edges more opaque. Default 0; the agent orb uses 0.35. */
  solidBoost?: number;
}

const DEFAULT_SIZE = 44;

const NOOP_HANDLE: AssistantOrbHandle = { setLevel() {} };

function safeSize(size: unknown): number {
  const n = Number(size);
  return Number.isFinite(n) && n >= 8 ? Math.round(n) : DEFAULT_SIZE;
}

/* ------------------------------------------------------------------ *
 * Environment probes
 * ------------------------------------------------------------------ */

let webgl2Probe: boolean | null = null;

/**
 * three.js r163+ renders with WebGL2 only. Probed once per page (a throwaway
 * context per mount would eat into the browser's context budget), and the
 * probe context is released at once.
 */
function hasWebGL2(): boolean {
  if (webgl2Probe !== null) return webgl2Probe;
  if (typeof window === "undefined" || typeof document === "undefined") return false;
  try {
    const canvas = document.createElement("canvas");
    const gl = canvas.getContext("webgl2");
    webgl2Probe = !!gl;
    gl?.getExtension("WEBGL_lose_context")?.loseContext();
  } catch {
    webgl2Probe = false;
  }
  return webgl2Probe;
}

const REDUCED_MOTION = "(prefers-reduced-motion: reduce)";

function prefersReducedMotion(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
  try {
    return window.matchMedia(REDUCED_MOTION).matches;
  } catch {
    return false;
  }
}

/** prefers-reduced-motion, tracked live. */
function useReducedMotion(): boolean {
  const [reduce, setReduce] = useState(prefersReducedMotion);
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return undefined;
    let mq: MediaQueryList;
    try {
      mq = window.matchMedia(REDUCED_MOTION);
    } catch {
      return undefined;
    }
    const onChange = (ev: MediaQueryListEvent) => setReduce(ev.matches);
    mq.addEventListener?.("change", onChange);
    return () => mq.removeEventListener?.("change", onChange);
  }, []);
  return reduce;
}

/* ------------------------------------------------------------------ *
 * Shared markup
 * ------------------------------------------------------------------ */

function rootProps(state: AssistantOrbState, size: number, className: string, mode: "css" | "webgl") {
  const look = lookForState(state);
  const style = {
    width: size,
    height: size,
    "--assistant-orb-size": `${size}px`,
    "--assistant-orb-color": look.b,
    "--assistant-orb-core": look.a,
    "--assistant-orb-period": FALLBACK_PERIOD[state],
  } as CSSProperties;
  return {
    className: ["assistant-orb", className].filter(Boolean).join(" "),
    "data-state": state,
    "data-mode": mode,
    "aria-hidden": true as const,
    style,
  };
}

function CssOrb({ state, size, className }: { state: AssistantOrbState; size: number; className: string }) {
  return (
    <div {...rootProps(state, size, className, "css")}>
      <div className="assistant-orb__stage">
        <div className="assistant-orb__fallback" />
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ *
 * The orb
 * ------------------------------------------------------------------ */

const AssistantOrbImpl = memo(
  forwardRef<AssistantOrbHandle, AssistantOrbProps>(function AssistantOrbImpl(
    { state, size, className = "", glowBoost, solidBoost },
    ref,
  ) {
    const meetState = normaliseState(state);
    const phase = phaseForState(meetState);
    const px = safeSize(size);
    const detail = detailForSize(px);
    const glow = safeGlowBoost(glowBoost);
    const solid = safeSolidBoost(solidBoost);

    const stageRef = useRef<HTMLDivElement>(null);
    const sceneRef = useRef<OrbScene | null>(null);
    const [degraded, setDegraded] = useState(() => !hasWebGL2());
    const reduceMotion = useReducedMotion();

    // The one channel the frame loop reads. Mutated in place, never rendered.
    const liveRef = useRef<OrbLive>({ phase, level: 0, levelAt: -Infinity, glowBoost: glow, solidBoost: solid });

    useImperativeHandle(
      ref,
      () => ({
        setLevel(level: number) {
          const live = liveRef.current;
          live.level = safeLevel(level);
          live.levelAt = performance.now();
        },
      }),
      [],
    );

    /* ---------- WebGL ---------- */
    useEffect(() => {
      if (degraded) return undefined;
      const stage = stageRef.current;
      if (!stage) return undefined;

      // Guards the async continuation: the imports can resolve after cleanup.
      let disposed = false;
      let scene: OrbScene | null = null;

      // Destructured in the `then`, so the bundler keeps only these exports.
      const kit: Promise<ThreeKit> = import("three").then(
        ({
          Color, Group, IcosahedronGeometry, Mesh, NormalBlending, PerspectiveCamera,
          PlaneGeometry, SRGBColorSpace, Scene, ShaderMaterial, WebGLRenderer,
        }) => ({
          Color, Group, IcosahedronGeometry, Mesh, NormalBlending, PerspectiveCamera,
          PlaneGeometry, SRGBColorSpace, Scene, ShaderMaterial, WebGLRenderer,
        }),
      );

      Promise.all([kit, import("./orbScene")])
        .then(([three, { buildOrbScene }]) => {
          if (disposed) return;
          try {
            scene = buildOrbScene(three, stage, {
              live: liveRef.current,
              detail,
              reduceMotion,
              onContextLost: () => {
                console.warn("[AssistantOrb] WebGL context lost, using the CSS orb.");
                setDegraded(true);
              },
            });
            sceneRef.current = scene;
          } catch (err) {
            console.warn("[AssistantOrb] WebGL scene unavailable, using the CSS orb:", err);
            setDegraded(true);
          }
        })
        .catch((err) => {
          if (disposed) return;
          console.warn("[AssistantOrb] three.js unavailable, using the CSS orb:", err);
          setDegraded(true);
        });

      return () => {
        disposed = true;
        if (scene) scene.dispose();
        if (sceneRef.current === scene) sceneRef.current = null;
        scene = null;
      };
    }, [degraded, reduceMotion, detail]);

    /* ---------- props the loop reads (levels never come through here) ---------- */
    useEffect(() => {
      const live = liveRef.current;
      live.phase = phase;
      live.glowBoost = glow;
      live.solidBoost = solid;
      sceneRef.current?.wake();
    }, [phase, glow, solid]);

    if (degraded) return <CssOrb state={meetState} size={px} className={className} />;

    return (
      <div {...rootProps(meetState, px, className, "webgl")}>
        <div ref={stageRef} className="assistant-orb__stage" />
      </div>
    );
  }),
);

/* ------------------------------------------------------------------ *
 * Error boundary: a decorative orb must never take the chat panel down
 * ------------------------------------------------------------------ */

interface BoundaryProps extends AssistantOrbProps {
  forwardedRef: ForwardedRef<AssistantOrbHandle>;
}

function assignRef<T>(ref: ForwardedRef<T>, value: T | null) {
  if (typeof ref === "function") ref(value);
  else if (ref) ref.current = value;
}

class AssistantOrbBoundary extends Component<BoundaryProps, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.warn("[AssistantOrb] disabled after a render error, using the CSS orb:", error, info.componentStack);
  }

  // The failed orb no longer owns the ref; keep setLevel callable. Mount
  // covers an orb that throws on its first render, update a later throw.
  componentDidMount() {
    if (this.state.failed) assignRef(this.props.forwardedRef, NOOP_HANDLE);
  }

  componentDidUpdate() {
    if (this.state.failed) assignRef(this.props.forwardedRef, NOOP_HANDLE);
  }

  componentWillUnmount() {
    if (this.state.failed) assignRef(this.props.forwardedRef, null);
  }

  render(): ReactNode {
    const { forwardedRef, ...props } = this.props;
    if (this.state.failed) {
      return <CssOrb state={normaliseState(props.state)} size={safeSize(props.size)} className={props.className ?? ""} />;
    }
    return <AssistantOrbImpl ref={forwardedRef} {...props} />;
  }
}

const AssistantOrb = forwardRef<AssistantOrbHandle, AssistantOrbProps>(function AssistantOrb(props, ref) {
  return <AssistantOrbBoundary {...props} forwardedRef={ref} />;
});

export default AssistantOrb;
