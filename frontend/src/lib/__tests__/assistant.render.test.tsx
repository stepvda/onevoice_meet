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

import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import { renderToString } from "react-dom/server";
import { AssistantBubble, LiveTranscriptLine, NoticeRow, TranscriptLine } from "../../components/assistant/AssistantRows";
import AssistantBar from "../../components/assistant/AssistantBar";
import { EndMeetingDialog, acknowledgeAssistant, assistantAcknowledged } from "../../components/assistant/AssistantDialogs";
import { isAssistantIdentity, readAssistantState } from "../assistant";
import type { ChatMessageDTO } from "../api";

void i18n.use(initReactI18next).init({
  lng: "en",
  resources: { en: { translation: {} } },
  interpolation: { escapeValue: false },
  initAsync: false,
});

const at = "2026-12-30T10:00:00Z";

function row(over: Partial<ChatMessageDTO>): ChatMessageDTO {
  return {
    id: 1,
    sender_identity: "user-1",
    sender_name: "Ann",
    message: "",
    reply_to_id: null,
    sent_at: at,
    attachment: null,
    reactions: [],
    ...over,
  };
}

describe("assistant chat rows", () => {
  it("shows a transcript line with the corrected mark and the original (TRA-8)", () => {
    const html = renderToString(
      <TranscriptLine
        msg={row({
          kind: "transcript",
          message: "We meet in Leuven on Monday",
          meta: { corrected: { original: "We meet in loving on Monday", changes: [{ from: "loving", to: "Leuven" }] } },
        })}
      />,
    );
    expect(html).toContain("Ann");
    expect(html).toContain("We meet in Leuven on Monday");
    expect(html.toLowerCase()).toContain("corrected");
    expect(html).toContain("We meet in loving on Monday");
  });

  it("renders an answer with cards that open in a new tab (CAP-5)", () => {
    const html = renderToString(
      <AssistantBubble
        parent={null}
        msg={row({
          kind: "assistant",
          sender_identity: "ai-assistant-01jabc",
          sender_name: "Chatbot (AI assistant)",
          message: "Here is the **report**.",
          meta: {
            status: "done",
            cards: [
              { type: "document", id: 7, title: "Q4 report", url: "/api/v1/rooms/r/assistant/files/a/documents/7?sig=x" },
              { type: "link", url: "https://example.org/a", title: "Source" },
              { type: "map", data: { desc: "3 signatories", total: 3, shown: 3 } },
              { type: "weather", data: { current: { temp: 4, label: "Cloudy" }, daily: [], unit: "C" } },
            ],
          },
        })}
      />,
    );
    expect(html).toContain("<strong>report</strong>");
    expect(html).toContain("Q4 report");
    expect(html).toContain('target="_blank"');
    expect(html).toContain('rel="noopener noreferrer"');
    expect(html).toContain("https://example.org/a");
    expect(html).toContain("Cloudy");
    expect(html).toContain("AI");
  });

  it("marks an interrupted answer and keeps its full text (LIS-6)", () => {
    const html = renderToString(
      <AssistantBubble
        parent={null}
        msg={row({ kind: "assistant", message: "The full answer stays here.", meta: { status: "done", speech: "interrupted" } })}
      />,
    );
    expect(html).toContain("The full answer stays here.");
    expect(html.toLowerCase()).toContain("interrupted");
  });

  it("renders a notice", () => {
    const html = renderToString(<NoticeRow msg={row({ kind: "notice", message: "An AI assistant has joined" })} />);
    expect(html).toContain("An AI assistant has joined");
  });
});

describe("assistant state and dialogs", () => {
  it("reads the room metadata (IND-3)", () => {
    const state = { id: "a1", status: "active", identity: "ai-assistant-x", name: "Chatbot" };
    expect(readAssistantState({ metadata: JSON.stringify({ assistant: state }) } as never)?.id).toBe("a1");
    expect(
      readAssistantState({ metadata: JSON.stringify({ assistant: { ...state, status: "stopping" } }) } as never),
    ).toBeNull();
    expect(readAssistantState({ metadata: "not json" } as never)).toBeNull();
    expect(readAssistantState({ metadata: JSON.stringify({ layout: "grid" }) } as never)).toBeNull();
    expect(isAssistantIdentity("ai-assistant-01j")).toBe(true);
    expect(isAssistantIdentity("user-1")).toBe(false);
  });

  it("remembers that the notice was seen, per session", () => {
    expect(assistantAcknowledged("s1")).toBe(false);
    acknowledgeAssistant("s1");
    expect(assistantAcknowledged("s1")).toBe(true);
    expect(assistantAcknowledged("s2")).toBe(false);
  });

  it("offers download-and-end, end-without-saving and cancel (END-2)", () => {
    const html = renderToString(
      <EndMeetingDialog open onCancel={() => {}} onEnd={async () => {}} download={async () => {}} />,
    );
    expect(html).toContain('data-testid="end-download"');
    expect(html).toContain('data-testid="end-no-save"');
    expect(html).toContain('data-testid="end-cancel"');
    expect(renderToString(<EndMeetingDialog open={false} onCancel={() => {}} onEnd={async () => {}} download={async () => {}} />)).toBe("");
  });
});

describe("live text and the orb", () => {
  const state = {
    id: "a1", status: "active" as const, identity: "ai-assistant-a1", name: "Chatbot (AI assistant)",
    wake_name: "Chatbot", inviter_identity: "user-1", inviter_name: "Ann", since: at,
  };
  const room = { getParticipantByIdentity: (id: string) => (id === "user-2" ? { name: "Bob" } : undefined) };

  it("shows the orb with what the assistant does, next to the listening indicator", () => {
    const bar = (live: { state: "idle" | "listening" | "thinking"; speaker: string | null }) =>
      renderToString(
        <AssistantBar roomName="r" meetingTitle="m" enabled state={state} myIdentity="user-1" isOwner={false}
          hasTranscript live={live} room={room as never} />,
      );
    const listening = bar({ state: "listening", speaker: "user-2" });
    expect(listening).toContain('data-state="listening"');
    expect(listening).toContain("Listening to Bob");
    expect(listening).toContain('data-testid="assistant-listening"');
    expect(listening).toContain("assistant-orb");
    expect(bar({ state: "listening", speaker: "user-1" })).toContain("Listening to you");
    expect(bar({ state: "thinking", speaker: null })).toContain("Thinking…");
    expect(bar({ state: "idle", speaker: null })).toContain("Say “Chatbot” to ask");
    // no assistant in the meeting: no orb
    const none = renderToString(
      <AssistantBar roomName="r" meetingTitle="m" enabled state={null} myIdentity="user-1" isOwner={false} hasTranscript={false} />,
    );
    expect(none).not.toContain("assistant-orb");
  });

  it("shows a person's words while they speak, marked as live", () => {
    const html = renderToString(
      <LiveTranscriptLine line={{ uid: "u1", identity: "user-2", name: "Bob", text: "what is the budget", seq: 2, at: Date.parse(at) }} />,
    );
    expect(html).toContain('data-kind="live"');
    expect(html).toMatch(/Bob(<!-- -->)?:/);
    expect(html).toContain("what is the budget");
  });
});
