// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Counts how often three.js is actually loaded, and makes its renderer fail
// the way it does on a machine without a usable GPU.
const loads = vi.hoisted(() => ({ three: 0 }));
vi.mock("three", () => {
  loads.three += 1;
  class Unused {}
  class WebGLRenderer {
    constructor() {
      throw new Error("Error creating WebGL context.");
    }
  }
  return {
    Color: Unused,
    Group: Unused,
    IcosahedronGeometry: Unused,
    Mesh: Unused,
    NormalBlending: 1,
    PerspectiveCamera: Unused,
    PlaneGeometry: Unused,
    SRGBColorSpace: "srgb",
    Scene: Unused,
    ShaderMaterial: Unused,
    WebGLRenderer,
  };
});
// Lets one test make the orb throw while rendering.
vi.mock("../orbParams", async (importOriginal) => {
  const real = await importOriginal<typeof import("../orbParams")>();
  return { ...real, detailForSize: vi.fn(real.detailForSize) };
});

import { act, createRef } from "react";
import { createRoot, type Root } from "react-dom/client";
import AssistantOrb, { type AssistantOrbHandle, type AssistantOrbState } from "../AssistantOrb";
import * as params from "../orbParams";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

const STATES: AssistantOrbState[] = ["idle", "listening", "transcribing", "thinking", "speaking"];

// jsdom has no WebGL: getContext would only log "not implemented".
type GetContext = HTMLCanvasElement["getContext"];
const noContext = (() => null) as unknown as GetContext;
HTMLCanvasElement.prototype.getContext = noContext;

let host: HTMLDivElement;
let root: Root;

beforeEach(() => {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.restoreAllMocks();
});

function orbEl(): HTMLElement {
  const el = host.querySelector<HTMLElement>(".assistant-orb");
  if (!el) throw new Error("no orb rendered");
  return el;
}

describe("AssistantOrb without WebGL", () => {
  it("renders the CSS orb for every state, hidden from assistive tech", () => {
    for (const state of STATES) {
      act(() => root.render(<AssistantOrb state={state} />));
      const el = orbEl();
      expect(el.dataset.mode).toBe("css");
      expect(el.dataset.state).toBe(state);
      expect(el.getAttribute("aria-hidden")).toBe("true");
      expect(el.style.width).toBe("44px");
      expect(el.style.getPropertyValue("--assistant-orb-color")).toBe(params.lookForState(state).b);
      expect(el.querySelector(".assistant-orb__fallback")).not.toBeNull();
    }
    expect(loads.three).toBe(0);
  });

  it("takes levels through the ref without throwing or re-rendering", () => {
    const ref = createRef<AssistantOrbHandle>();
    let renders = 0;
    const Counted = ({ state }: { state: AssistantOrbState }) => {
      renders += 1;
      return <AssistantOrb ref={ref} state={state} size={64} />;
    };
    act(() => root.render(<Counted state="listening" />));
    expect(ref.current).not.toBeNull();
    const before = renders;
    expect(() => {
      for (const level of [0, 0.4, 1, 2, -1, NaN]) ref.current!.setLevel(level);
    }).not.toThrow();
    expect(renders).toBe(before);
    expect(orbEl().style.width).toBe("64px");

    for (const state of STATES) {
      act(() => root.render(<Counted state={state} />));
      expect(() => ref.current!.setLevel(0.7)).not.toThrow();
    }
    act(() => root.unmount());
    expect(ref.current).toBeNull();
    root = createRoot(host);
  });

  it("treats an unknown state as idle", () => {
    act(() => root.render(<AssistantOrb state={"chatting" as AssistantOrbState} />));
    expect(orbEl().dataset.state).toBe("idle");
  });

  it("falls back to the CSS orb when rendering throws, and keeps setLevel callable", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.spyOn(console, "error").mockImplementation(() => {});
    const detail = vi.mocked(params.detailForSize);
    const real = detail.getMockImplementation()!;
    detail.mockImplementation(() => {
      throw new Error("boom");
    });
    try {
      const ref = createRef<AssistantOrbHandle>();
      act(() => root.render(<AssistantOrb ref={ref} state="speaking" />));
      const el = orbEl();
      expect(el.dataset.mode).toBe("css");
      expect(el.dataset.state).toBe("speaking");
      expect(warn).toHaveBeenCalled();
      expect(ref.current).not.toBeNull();
      expect(() => ref.current!.setLevel(0.5)).not.toThrow();
    } finally {
      detail.mockImplementation(real);
    }
  });
});

describe("AssistantOrb with WebGL2 but no working renderer", () => {
  it("loads three.js lazily, then settles on the CSS orb", async () => {
    // A fresh module graph, so the once-per-page WebGL probe runs again.
    vi.resetModules();
    HTMLCanvasElement.prototype.getContext = ((kind: string) =>
      kind === "webgl2" ? { getExtension: () => ({ loseContext() {} }) } : null) as unknown as GetContext;
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      const React = await import("react");
      const { createRoot: freshRoot } = await import("react-dom/client");
      const { default: FreshOrb } = await import("../AssistantOrb");
      const box = document.createElement("div");
      document.body.appendChild(box);
      const r = freshRoot(box);
      const ref = React.createRef<AssistantOrbHandle>();
      await React.act(async () => {
        r.render(React.createElement(FreshOrb, { ref, state: "thinking" }));
        // Let the orb's own dynamic imports settle inside act.
        await Promise.all([import("three"), import("../orbScene")]);
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      await vi.waitFor(() => {
        expect(box.querySelector<HTMLElement>(".assistant-orb")?.dataset.mode).toBe("css");
      });
      expect(loads.three).toBeGreaterThan(0);
      expect(warn).toHaveBeenCalled();
      expect(() => ref.current!.setLevel(0.3)).not.toThrow();
      await React.act(async () => r.unmount());
      box.remove();
    } finally {
      HTMLCanvasElement.prototype.getContext = noContext;
    }
  });
});
