import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { Image as ImageIcon, Paperclip, Pin, PinOff, Reply, Send, Smile, X } from "lucide-react";
import { usePreferences } from "../lib/preferences";
import { useLocalParticipant, useRoomContext } from "@livekit/components-react";
import { RoomEvent } from "livekit-client";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { api, CHAT_REACTIONS, ChatMessageDTO } from "../lib/api";
import {
  ASSISTANT_ACCEPT,
  ASSISTANT_MAX_BYTES,
  assistantApi,
  chatApi,
  IMAGE_ACCEPT,
  useAssistantState,
} from "../lib/assistant";
import AssistantBar from "./assistant/AssistantBar";
import { AssistantBubble, LiveTranscriptLine, NoticeRow, TranscriptLine } from "./assistant/AssistantRows";
import { useAssistantLive } from "../lib/assistantLive";

// Use the system font ("native") set so we don't depend on jsdelivr/CDN
// emoji sprite assets — those were getting blocked by our CSP / not loading
// in production, leaving an empty picker.
const EmojiPicker = lazy(() => import("emoji-picker-react"));
const EMOJI_STYLE_NATIVE = "native" as never;

const DATA_TOPIC = "meet-chat";
const TEXT_DECODER = new TextDecoder();
const TEXT_ENCODER = new TextEncoder();

interface Props {
  open: boolean;
  onClose: () => void;
  isOwner?: boolean;
  meetingId?: string | null;
  meetingTitle?: string;
}

function mergeRows(cur: ChatMessageDTO[], rows: ChatMessageDTO[]): ChatMessageDTO[] {
  if (!rows.length) return cur;
  const byId = new Map<number, ChatMessageDTO>();
  for (const m of cur) byId.set(m.id, m);
  for (const m of rows) byId.set(m.id, m);
  return [...byId.values()].sort((a, b) => a.id - b.id);
}

interface ChatRefetchSignal {
  v: 1;
  type: "chat-refetch";
}

export default function ChatPanel({ open, onClose, isOwner = false, meetingId = null, meetingTitle = "" }: Props) {
  const { t } = useTranslation();
  const { roomName = "" } = useParams();
  const room = useRoomContext();
  const { localParticipant } = useLocalParticipant();
  const emojiPickerEnabled = usePreferences((s) => s.chat.emojiPickerEnabled);
  const sendOnEnter = usePreferences((s) => s.chat.sendOnEnter);

  const [messages, setMessages] = useState<ChatMessageDTO[]>([]);
  const [historyLoaded, setHistoryLoaded] = useState(false);
  const [text, setText] = useState("");
  const [replyTo, setReplyTo] = useState<ChatMessageDTO | null>(null);
  const [emojiOpen, setEmojiOpen] = useState(false);
  const [reactionTargetId, setReactionTargetId] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [assistantEnabled, setAssistantEnabled] = useState(false);
  const assistant = useAssistantState(room);
  const serverTimeRef = useRef<string | null>(null);
  const maxIdRef = useRef(0);
  const stickToBottomRef = useRef(true);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const textInputRef = useRef<HTMLTextAreaElement | null>(null);
  const scrollerRef = useRef<HTMLDivElement | null>(null);

  const myIdentity = localParticipant?.identity ?? "";
  const myName = localParticipant?.name || myIdentity || t("common.anonymous");

  // Incremental sync (SEC-4): new rows after the newest we have, and rows
  // changed since the last sync (transcript corrections, a streaming answer).
  const syncing = useRef(false);
  const again = useRef(false);
  const refetch = useCallback(async () => {
    if (!roomName) return;
    if (syncing.current) {
      again.current = true;
      return;
    }
    syncing.current = true;
    try {
      do {
        again.current = false;
        const page = await chatApi.sync(roomName, maxIdRef.current, serverTimeRef.current);
        serverTimeRef.current = page.server_time;
        if (page.messages.length) {
          setMessages((cur) => mergeRows(cur, page.messages));
          maxIdRef.current = Math.max(maxIdRef.current, ...page.messages.map((m) => m.id));
        }
        if (page.has_more) again.current = true;
      } while (again.current);
    } catch {
      /* swallow — best-effort refresh */
    } finally {
      syncing.current = false;
    }
  }, [roomName]);

  // Initial load: the newest page (at most 1000), older pages on demand.
  useEffect(() => {
    if (!roomName) {
      setHistoryLoaded(true);
      return;
    }
    let cancelled = false;
    chatApi
      .history(roomName)
      .then((page) => {
        if (cancelled) return;
        setMessages(page.messages);
        setHasMore(page.has_more);
        serverTimeRef.current = page.server_time;
        maxIdRef.current = page.messages.length ? page.messages[page.messages.length - 1].id : 0;
      })
      .catch((e) => {
        if (!cancelled) setErr((e as Error).message);
      })
      .finally(() => {
        if (!cancelled) setHistoryLoaded(true);
      });
    assistantApi
      .status(roomName)
      .then((st) => {
        if (!cancelled) setAssistantEnabled(st.enabled);
      })
      .catch(() => {
        /* no assistant here */
      });
    return () => {
      cancelled = true;
    };
  }, [roomName]);

  async function loadOlder() {
    if (!messages.length || loadingOlder) return;
    setLoadingOlder(true);
    const el = scrollerRef.current;
    const before = el ? el.scrollHeight - el.scrollTop : 0;
    try {
      const page = await chatApi.history(roomName, messages[0].id);
      stickToBottomRef.current = false;
      setMessages((cur) => mergeRows(cur, page.messages));
      setHasMore(page.has_more);
      requestAnimationFrame(() => {
        if (el) el.scrollTop = el.scrollHeight - before;
      });
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setLoadingOlder(false);
    }
  }

  // Real-time fan-out: peers publish a small "refetch" hint over LiveKit's
  // data channel after every write, and we re-pull state from the API.
  useEffect(() => {
    if (!room) return;
    const onData = (payload: Uint8Array, _participant: unknown, _kind: unknown, topic?: string) => {
      if (topic !== DATA_TOPIC) return;
      try {
        const obj = JSON.parse(TEXT_DECODER.decode(payload)) as ChatRefetchSignal;
        if (obj?.v === 1 && obj.type === "chat-refetch") {
          refetch();
        }
      } catch {
        /* ignore malformed */
      }
    };
    room.on(RoomEvent.DataReceived, onData);
    return () => {
      room.off(RoomEvent.DataReceived, onData);
    };
  }, [room, refetch]);

  // After our own writes, signal all other participants to refetch.
  const broadcastRefetch = useCallback(async () => {
    try {
      const payload: ChatRefetchSignal = { v: 1, type: "chat-refetch" };
      await room.localParticipant.publishData(
        TEXT_ENCODER.encode(JSON.stringify(payload)),
        { reliable: true, topic: DATA_TOPIC }
      );
    } catch {
      /* ignore — best-effort */
    }
  }, [room]);

  // Auto-scroll on growth — unless the reader scrolled up to read.
  const lastRow = messages[messages.length - 1];
  useEffect(() => {
    if (!open || !scrollerRef.current) return;
    if (stickToBottomRef.current) scrollerRef.current.scrollTop = scrollerRef.current.scrollHeight;
  }, [messages.length, lastRow?.message, lastRow?.updated_at, open]);

  // Lookup table for inline reply rendering.
  const byId = useMemo(() => {
    const m = new Map<number, ChatMessageDTO>();
    for (const x of messages) m.set(x.id, x);
    return m;
  }, [messages]);

  // The assistant's live channel: its state (the orb) and the words of people
  // still speaking, shown until their transcript line is in the chat.
  const storedIds = useMemo(() => new Set(messages.map((m) => m.id)), [messages]);
  const live = useAssistantLive(room, assistant?.identity ?? null, storedIds, refetch);
  const liveLines = useMemo(
    () => [...live.lines.values()].filter((l) => l.lineId === undefined || !storedIds.has(l.lineId)),
    [live.lines, storedIds],
  );
  const liveText = liveLines.map((l) => l.text).join("\n");
  useEffect(() => {
    if (!open || !scrollerRef.current) return;
    if (stickToBottomRef.current) scrollerRef.current.scrollTop = scrollerRef.current.scrollHeight;
  }, [liveText, open]);

  // ─── Send actions ──────────────────────────────────────────────────

  async function sendText() {
    const v = text.trim();
    if (!v || busy) return;
    setBusy(true);
    setErr(null);
    try {
      const row = await chatApi.post(roomName, { message: v, reply_to_id: replyTo?.id ?? null });
      stickToBottomRef.current = true;
      setMessages((cur) => mergeRows(cur, [row]));
      maxIdRef.current = Math.max(maxIdRef.current, row.id);
      setText("");
      setReplyTo(null);
      await broadcastRefetch();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function uploadImage(file: File) {
    if (busy) return;
    // With the assistant: the TI Assistant's types, up to 300 MB (CAP-12);
    // without it, images only (the server checks both).
    if (!assistant && !file.type.startsWith("image/")) {
      setErr(t("assistant.imagesOnly", { defaultValue: "Only images can be shared here." }));
      return;
    }
    if (assistant && file.size > ASSISTANT_MAX_BYTES) {
      setErr(t("assistant.tooLarge", { defaultValue: "The file is larger than 300 MB." }));
      return;
    }
    setBusy(true);
    setErr(null);
    try {
      const row = await chatApi.attach(roomName, {
        message: text.trim() || undefined,
        reply_to_id: replyTo?.id ?? null,
        file,
      });
      stickToBottomRef.current = true;
      setMessages((cur) => mergeRows(cur, [row]));
      maxIdRef.current = Math.max(maxIdRef.current, row.id);
      setText("");
      setReplyTo(null);
      await broadcastRefetch();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function toggleReaction(messageId: number, emoji: string) {
    const msg = byId.get(messageId);
    if (!msg) return;
    const mine = msg.reactions.find((r) => r.reactor_identity === myIdentity);
    const removing = !!(mine && mine.emoji === emoji);
    // Optimistic update — apply locally first, then send and broadcast.
    // Avoids a full `listChat` refetch (was O(n=1000) per click) and the
    // resulting flicker when concurrent peers post messages.
    setMessages((cur) =>
      cur.map((m) => {
        if (m.id !== messageId) return m;
        const without = m.reactions.filter((r) => r.reactor_identity !== myIdentity);
        return removing
          ? { ...m, reactions: without }
          : {
              ...m,
              reactions: [
                ...without,
                { emoji, reactor_identity: myIdentity, reactor_name: myName },
              ],
            };
      })
    );
    try {
      if (removing) {
        await chatApi.unreact(roomName, messageId);
      } else {
        await chatApi.react(roomName, messageId, emoji);
      }
      await broadcastRefetch();
    } catch (e) {
      // On failure, fall back to a refetch to recover the authoritative state.
      setErr((e as Error).message);
      await refetch();
    } finally {
      setReactionTargetId(null);
    }
  }

  async function togglePin(m: ChatMessageDTO) {
    if (!isOwner || !meetingId) return;
    const wasPinned = !!m.pinned_at;
    // Optimistic update so the bubble flips instantly. Refetch reconciles.
    setMessages((cur) =>
      cur.map((x) => (x.id === m.id ? { ...x, pinned_at: wasPinned ? null : new Date().toISOString() } : x))
    );
    try {
      await api.pinChatMessage(meetingId, m.id, !wasPinned);
      await broadcastRefetch();
    } catch (e) {
      setErr((e as Error).message);
      await refetch();
    }
  }

  function onEmojiPicked(emoji: string) {
    const el = textInputRef.current;
    if (!el) {
      setText((cur) => cur + emoji);
      return;
    }
    const start = el.selectionStart ?? text.length;
    const end = el.selectionEnd ?? text.length;
    setText(text.slice(0, start) + emoji + text.slice(end));
    requestAnimationFrame(() => {
      el.focus();
      const pos = start + emoji.length;
      el.setSelectionRange(pos, pos);
    });
  }

  if (!open) return null;

  return (
    <aside
      data-testid="chat-panel"
      className={[
        // Overlay on mobile (z-20 above the stage), inline column on sm+.
        // See ParticipantsPanel for the same pattern.
        "absolute inset-y-0 right-0 z-20 sm:static sm:z-auto",
        "h-full w-full sm:w-96 flex-shrink-0 bg-primary-900/95 backdrop-blur border-l border-primary-700 flex flex-col",
      ].join(" ")}
      role="complementary"
      aria-label={t("chatPanel.ariaLabel")}
    >
      <header className="flex items-center justify-between px-4 py-3 border-b border-primary-700">
        <h2 className="text-sm font-semibold text-slate-100 flex items-center gap-2">
          {t("chatPanel.title")}
          {assistant && (
            <span className="h-2 w-2 rounded-full bg-red-500 animate-pulse" aria-label={t("assistant.listening", { defaultValue: "AI assistant is listening" })} />
          )}
        </h2>
        <button
          type="button"
          onClick={onClose}
          aria-label={t("chatPanel.close")}
          data-testid="chat-close"
          className="p-1 rounded hover:bg-primary-700 text-slate-300"
        >
          <X size={18} />
        </button>
      </header>

      <AssistantBar
        roomName={roomName}
        meetingTitle={meetingTitle}
        enabled={assistantEnabled}
        state={assistant}
        myIdentity={myIdentity}
        isOwner={isOwner}
        hasTranscript={messages.some((m) => m.kind === "transcript" || m.kind === "assistant")}
        live={live}
        room={room}
        active={open}
      />

      {messages.some((m) => m.pinned_at) && (
        <div
          data-testid="chat-pinned-bar"
          className="border-b border-primary-700 bg-amber-500/5 px-3 py-2 flex flex-col gap-1 text-xs"
        >
          {messages
            .filter((m) => m.pinned_at)
            .sort((a, b) => (b.pinned_at! < a.pinned_at! ? -1 : 1))
            .slice(0, 3)
            .map((m) => (
              <button
                key={m.id}
                type="button"
                onClick={() => {
                  const el = document.querySelector(`[data-testid="chat-msg-${m.id}"]`);
                  el?.scrollIntoView({ behavior: "smooth", block: "center" });
                }}
                className="text-left flex items-start gap-1.5 text-slate-300 hover:text-slate-50"
              >
                <Pin size={12} className="text-amber-400 flex-shrink-0 mt-0.5" />
                <span className="truncate">
                  <span className="text-amber-300 font-medium">{m.sender_name}:</span>{" "}
                  {m.message || (m.attachment ? "🖼️" : "")}
                </span>
              </button>
            ))}
        </div>
      )}

      <div
        ref={scrollerRef}
        onScroll={(e) => {
          const el = e.currentTarget;
          stickToBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
        }}
        className="flex-1 overflow-y-auto px-3 py-3 flex flex-col gap-2"
        data-testid="chat-messages"
      >
        {hasMore && (
          <button
            type="button"
            onClick={loadOlder}
            disabled={loadingOlder}
            data-testid="chat-load-older"
            className="self-center text-xs text-slate-400 hover:text-slate-200 px-2 py-1 rounded hover:bg-primary-800"
          >
            {loadingOlder ? "…" : t("assistant.loadOlder", { defaultValue: "Load earlier messages" })}
          </button>
        )}
        {historyLoaded && messages.length === 0 && (
          <p className="text-sm text-slate-400 px-1">{t("chatPanel.empty")}</p>
        )}
        {messages.map((m) => {
          const mine = m.sender_identity === myIdentity;
          const parent = m.reply_to_id != null ? byId.get(m.reply_to_id) : null;
          if (m.kind === "transcript") return <TranscriptLine key={m.id} msg={m} />;
          if (m.kind === "notice") return <NoticeRow key={m.id} msg={m} />;
          if (m.kind === "assistant") return <AssistantBubble key={m.id} msg={m} parent={parent ?? null} />;
          return (
            <MessageBubble
              key={m.id}
              msg={m}
              mine={mine}
              parent={parent ?? null}
              myIdentity={myIdentity}
              reactionPickerOpen={reactionTargetId === m.id}
              onOpenReactionPicker={() =>
                setReactionTargetId(reactionTargetId === m.id ? null : m.id)
              }
              onCloseReactionPicker={() => setReactionTargetId(null)}
              onPickReaction={(e) => toggleReaction(m.id, e)}
              onReply={() => setReplyTo(m)}
              isOwner={isOwner}
              onTogglePin={() => togglePin(m)}
            />
          );
        })}
        {liveLines.map((l) => (
          <LiveTranscriptLine key={l.uid} line={l} />
        ))}
      </div>

      {replyTo && (
        <div
          data-testid="chat-reply-target"
          className="px-3 py-2 border-t border-primary-700 bg-primary-900/70 flex items-start gap-2 text-xs"
        >
          <Reply size={14} className="text-slate-400 flex-shrink-0 mt-0.5" />
          <div className="flex-1 min-w-0">
            <div className="text-slate-300">
              {t("chatPanel.replyingTo", { name: replyTo.sender_name, defaultValue: "Replying to {{name}}" })}
            </div>
            <div className="text-slate-400 truncate">{replyTo.message || (replyTo.attachment ? "🖼️ image" : "")}</div>
          </div>
          <button
            type="button"
            onClick={() => setReplyTo(null)}
            aria-label={t("chatPanel.cancelReply", { defaultValue: "Cancel reply" })}
            className="p-1 rounded hover:bg-primary-700 text-slate-400"
          >
            <X size={14} />
          </button>
        </div>
      )}

      {err && (
        <div data-testid="chat-error" className="px-3 py-2 text-xs text-red-400 border-t border-primary-700">
          {err}
        </div>
      )}

      <form
        onSubmit={(e) => {
          e.preventDefault();
          sendText();
        }}
        className="border-t border-primary-700 p-2 flex items-end gap-2 relative"
      >
        <input
          ref={fileInputRef}
          type="file"
          accept={assistant ? ASSISTANT_ACCEPT : IMAGE_ACCEPT}
          className="hidden"
          data-testid="chat-file-input"
          aria-label={t("chatPanel.attachImage", { defaultValue: "Attach image" })}
          title={t("chatPanel.attachImage", { defaultValue: "Attach image" })}
          onChange={(e) => {
            const f = e.target.files?.[0];
            if (f) uploadImage(f);
            if (fileInputRef.current) fileInputRef.current.value = "";
          }}
        />
        <button
          type="button"
          onClick={() => fileInputRef.current?.click()}
          disabled={busy}
          title={t("chatPanel.attachImage", { defaultValue: "Attach image" })}
          aria-label={t("chatPanel.attachImage", { defaultValue: "Attach image" })}
          data-testid="chat-attach"
          className="p-2 rounded-lg text-slate-300 hover:bg-primary-700 disabled:opacity-50"
        >
          {assistant ? <Paperclip size={18} /> : <ImageIcon size={18} />}
        </button>
        {emojiPickerEnabled && (
          <button
            type="button"
            onClick={() => setEmojiOpen((v) => !v)}
            disabled={busy}
            title={t("chatPanel.emojiTitle", { defaultValue: "Insert emoji" })}
            aria-label={t("chatPanel.emojiTitle", { defaultValue: "Insert emoji" })}
            data-testid="chat-emoji-toggle"
            className={[
              "p-2 rounded-lg text-slate-300 hover:bg-primary-700 disabled:opacity-50",
              emojiOpen ? "bg-primary-700" : "",
            ].join(" ")}
          >
            <Smile size={18} />
          </button>
        )}
        <textarea
          ref={textInputRef}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onPaste={(e) => {
            // CAP-2: a pasted file or screenshot is shared like an attachment.
            const f = e.clipboardData?.files?.[0];
            if (f) {
              e.preventDefault();
              uploadImage(f);
            }
          }}
          rows={1}
          onKeyDown={(e) => {
            // `chat.sendOnEnter`: when true (default), bare Enter sends and
            // Shift+Enter inserts a newline. When false, the user must use
            // Ctrl/Cmd+Enter to send — bare Enter inserts a newline.
            const cmdEnter = e.key === "Enter" && (e.ctrlKey || e.metaKey);
            const plainEnter = e.key === "Enter" && !e.shiftKey && !e.ctrlKey && !e.metaKey;
            if (sendOnEnter ? plainEnter : cmdEnter) {
              e.preventDefault();
              sendText();
            }
          }}
          placeholder={
            assistant
              ? t("assistant.placeholder", { defaultValue: "Message everyone and the AI assistant" })
              : t("chatPanel.placeholder")
          }
          aria-label={t("chatPanel.messageAria")}
          data-testid="chat-input"
          className="flex-1 px-3 py-2 rounded-lg bg-primary-800 text-slate-100 border border-primary-700 placeholder:text-slate-500 focus:outline-none focus:ring-2 focus:ring-primary-500 resize-none max-h-32"
        />
        <button
          type="submit"
          disabled={busy || !text.trim()}
          data-testid="chat-send"
          className="p-2 rounded-lg bg-accent-500 text-white hover:bg-accent-600 disabled:opacity-50"
          aria-label={t("chatPanel.send")}
        >
          <Send size={18} />
        </button>

        {emojiOpen && (
          <div
            className={[
              // On phones, full-screen sheet from the bottom: no chance of the
              // 320px-wide picker overflowing a 375px screen and hiding the
              // input behind it. On sm+ stay as the small popup over the form.
              "fixed inset-x-2 bottom-2 z-50 shadow-2xl flex justify-center",
              "sm:absolute sm:inset-auto sm:bottom-14 sm:right-2 sm:z-30 sm:block",
            ].join(" ")}
          >
            <Suspense fallback={<div className="text-xs text-slate-400 p-2">…</div>}>
              <EmojiPicker
                onEmojiClick={(e) => {
                  onEmojiPicked(e.emoji);
                  setEmojiOpen(false);
                }}
                // String width avoids the picker's default 320px overflowing
                // narrow phone screens. The CSS min() keeps it bounded on
                // wider screens too.
                width="min(96vw, 320px)"
                height={Math.min(window.innerHeight - 120, 400)}
                emojiStyle={EMOJI_STYLE_NATIVE}
                theme={"dark" as never}
              />
            </Suspense>
          </div>
        )}
      </form>
    </aside>
  );
}

// ─── Message bubble ─────────────────────────────────────────────────────

interface BubbleProps {
  msg: ChatMessageDTO;
  mine: boolean;
  parent: ChatMessageDTO | null;
  myIdentity: string;
  reactionPickerOpen: boolean;
  onOpenReactionPicker: () => void;
  onCloseReactionPicker: () => void;
  onPickReaction: (emoji: string) => void;
  onReply: () => void;
  isOwner?: boolean;
  onTogglePin?: () => void;
}

function MessageBubble({
  msg,
  mine,
  parent,
  myIdentity,
  reactionPickerOpen,
  onOpenReactionPicker,
  onCloseReactionPicker,
  onPickReaction,
  onReply,
  isOwner = false,
  onTogglePin,
}: BubbleProps) {
  const { t } = useTranslation();
  const grouped = useMemo(() => {
    const map = new Map<string, { count: number; mine: boolean; names: string[] }>();
    for (const r of msg.reactions) {
      const cur = map.get(r.emoji) ?? { count: 0, mine: false, names: [] };
      cur.count += 1;
      if (r.reactor_identity === myIdentity) cur.mine = true;
      cur.names.push(r.reactor_name);
      map.set(r.emoji, cur);
    }
    return [...map.entries()].map(([emoji, v]) => ({ emoji, ...v }));
  }, [msg.reactions, myIdentity]);

  return (
    <div
      data-testid={`chat-msg-${msg.id}`}
      className={mine ? "self-end max-w-[85%]" : "self-start max-w-[85%]"}
    >
      {!mine && <div className="text-xs text-slate-400 mb-0.5 px-1">{msg.sender_name}</div>}

      <div className="group relative">
        {msg.pinned_at && (
          <div className="flex items-center gap-1 text-[10px] uppercase tracking-wide text-amber-400 mb-0.5 px-1">
            <Pin size={10} /> {t("chatPanel.pinned", { defaultValue: "Pinned" })}
          </div>
        )}
        <div
          className={[
            "rounded-lg px-3 py-2 text-sm break-words",
            msg.pinned_at ? "ring-1 ring-amber-500/50 " : "",
            mine
              ? "bg-accent-500/30 text-slate-50 border border-accent-500/40"
              : "bg-primary-800 text-slate-100 border border-primary-700",
          ].join(" ")}
        >
          {parent && (
            <div className="mb-1 pl-2 border-l-2 border-slate-500/50 text-xs text-slate-400">
              <div className="font-medium text-slate-300 truncate">{parent.sender_name}</div>
              <div className="truncate">{parent.message || (parent.attachment ? "🖼️ image" : "")}</div>
            </div>
          )}
          {msg.attachment?.type?.startsWith("image/") && (
            <a
              href={msg.attachment.url}
              target="_blank"
              rel="noopener noreferrer"
              className="block mb-1"
            >
              <img
                src={msg.attachment.url}
                alt={msg.attachment.name ?? ""}
                className="max-w-full max-h-72 rounded-md border border-primary-700"
              />
            </a>
          )}
          {msg.message && (
            <div className="prose prose-invert prose-sm max-w-none [&_p]:my-1 [&_pre]:my-1 [&_ul]:my-1 [&_ol]:my-1">
              <ReactMarkdown
                remarkPlugins={[remarkGfm]}
                components={{
                  a: ({ node: _node, ...props }) => (
                    <a {...props} target="_blank" rel="noopener noreferrer" />
                  ),
                }}
              >
                {msg.message}
              </ReactMarkdown>
            </div>
          )}
        </div>

        {/* Hover-only on desktop; always-visible on touch (where there is no
            hover) so users can actually find the reaction/reply controls. */}
        <div
          className={[
            "absolute -top-4 flex items-center gap-1 transition-opacity",
            "opacity-100 sm:opacity-0 sm:group-hover:opacity-100",
            mine ? "left-2" : "right-2",
          ].join(" ")}
        >
          <button
            type="button"
            onClick={onOpenReactionPicker}
            data-testid={`chat-react-toggle-${msg.id}`}
            title={t("chatPanel.addReaction", { defaultValue: "Add reaction" })}
            aria-label={t("chatPanel.addReaction", { defaultValue: "Add reaction" })}
            className="min-w-9 min-h-9 inline-flex items-center justify-center rounded-full bg-primary-700 hover:bg-primary-600 text-slate-200 border border-primary-600"
          >
            <Smile size={16} />
          </button>
          <button
            type="button"
            onClick={onReply}
            data-testid={`chat-reply-${msg.id}`}
            title={t("chatPanel.reply", { defaultValue: "Reply" })}
            aria-label={t("chatPanel.reply", { defaultValue: "Reply" })}
            className="min-w-9 min-h-9 inline-flex items-center justify-center rounded-full bg-primary-700 hover:bg-primary-600 text-slate-200 border border-primary-600"
          >
            <Reply size={16} />
          </button>
          {isOwner && onTogglePin && (
            <button
              type="button"
              onClick={onTogglePin}
              data-testid={`chat-pin-${msg.id}`}
              title={msg.pinned_at ? t("chatPanel.unpin", { defaultValue: "Unpin" }) : t("chatPanel.pin", { defaultValue: "Pin" })}
              aria-label={msg.pinned_at ? t("chatPanel.unpin", { defaultValue: "Unpin" }) : t("chatPanel.pin", { defaultValue: "Pin" })}
              className={[
                "min-w-9 min-h-9 inline-flex items-center justify-center rounded-full text-slate-200 border",
                msg.pinned_at
                  ? "bg-amber-500/40 hover:bg-amber-500/60 border-amber-500/60"
                  : "bg-primary-700 hover:bg-primary-600 border-primary-600",
              ].join(" ")}
            >
              {msg.pinned_at ? <PinOff size={16} /> : <Pin size={16} />}
            </button>
          )}
        </div>

        {reactionPickerOpen && (
          <div
            data-testid={`chat-react-picker-${msg.id}`}
            className={[
              "absolute z-20 -top-12 bg-primary-800 border border-primary-600 rounded-full shadow-xl flex items-center gap-0.5 px-1.5 py-1",
              mine ? "left-0" : "right-0",
            ].join(" ")}
            onMouseLeave={onCloseReactionPicker}
          >
            {CHAT_REACTIONS.map((emoji) => (
              <button
                key={emoji}
                type="button"
                onClick={() => onPickReaction(emoji)}
                data-testid={`chat-react-${msg.id}-${emoji}`}
                className="min-w-9 min-h-9 inline-flex items-center justify-center text-lg rounded hover:bg-primary-700"
              >
                {emoji}
              </button>
            ))}
          </div>
        )}
      </div>

      {grouped.length > 0 && (
        <div className="flex flex-wrap gap-1 mt-1 px-1">
          {grouped.map((g) => (
            <button
              key={g.emoji}
              type="button"
              onClick={() => onPickReaction(g.emoji)}
              title={g.names.join(", ")}
              data-testid={`chat-reaction-${msg.id}-${g.emoji}`}
              className={[
                "inline-flex items-center gap-1 text-xs px-1.5 py-0.5 rounded-full border",
                g.mine
                  ? "bg-accent-500/20 border-accent-500/50 text-slate-100"
                  : "bg-primary-800 border-primary-700 text-slate-200",
              ].join(" ")}
            >
              <span>{g.emoji}</span>
              <span className="text-[10px] text-slate-300">{g.count}</span>
            </button>
          ))}
        </div>
      )}

      <div className="text-[10px] text-slate-500 mt-0.5 px-1">
        {new Date(msg.sent_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
      </div>
    </div>
  );
}
