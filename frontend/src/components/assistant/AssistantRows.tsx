/**
 * Chat rows of the AI assistant (docs/AI_ASSISTANT.md): transcript lines
 * (TRA-1, with the "corrected" mark, TRA-8), answers with their cards
 * (ANS-1, CAP-5/11) and the joined / left notices (TRA-13).
 */
import { useState } from "react";
import { useTranslation } from "react-i18next";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  Bot, BookOpen, CloudSun, Download, ExternalLink, FileSpreadsheet, FileText, Info, Loader2, Map as MapIcon,
  Mic, PencilLine, Video,
} from "lucide-react";
import type { ChatCard, ChatMessageDTO } from "../../lib/api";
import type { LiveLine } from "../../lib/assistantLive";

function time(iso: string): string {
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

const linkProps = { target: "_blank", rel: "noopener noreferrer" } as const;

function Markdown({ text }: { text: string }) {
  return (
    <div className="prose prose-invert prose-sm max-w-none [&_p]:my-1 [&_pre]:my-1 [&_ul]:my-1 [&_ol]:my-1">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{ a: ({ node: _node, ...props }) => <a {...props} {...linkProps} /> }}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}

// ─── transcript line ────────────────────────────────────────────────────

export function TranscriptLine({ msg }: { msg: ChatMessageDTO }) {
  const { t } = useTranslation();
  const [showOriginal, setShowOriginal] = useState(false);
  const corrected = msg.meta?.corrected;
  return (
    <div data-testid={`chat-msg-${msg.id}`} data-kind="transcript" className="px-1 text-[13px] leading-snug text-slate-300">
      <span className="text-[10px] text-slate-500 mr-1.5 tabular-nums">{time(msg.sent_at)}</span>
      <Mic size={10} className="inline text-slate-500 mr-1 -mt-0.5" aria-hidden />
      <span className="font-medium text-slate-200">{msg.sender_name}:</span> <span>{msg.message}</span>
      {corrected && (
        <>
          {" "}
          <button
            type="button"
            onClick={() => setShowOriginal((v) => !v)}
            title={t("assistant.correctedTitle", {
              original: corrected.original,
              defaultValue: "Corrected from what was first recognised: “{{original}}”",
            })}
            data-testid={`chat-corrected-${msg.id}`}
            className="inline-flex items-center gap-0.5 text-[10px] uppercase tracking-wide text-sky-300/90 hover:text-sky-200 align-baseline"
          >
            <PencilLine size={10} />
            {t("assistant.corrected", { defaultValue: "corrected" })}
          </button>
          {showOriginal && (
            <span className="block pl-4 text-[11px] text-slate-500 line-through decoration-slate-600">
              {corrected.original}
            </span>
          )}
        </>
      )}
    </div>
  );
}

// ─── live line (the words so far, while the person still speaks) ────────

export function LiveTranscriptLine({ line }: { line: LiveLine }) {
  const { t } = useTranslation();
  return (
    <div
      data-testid={`chat-live-${line.uid}`}
      data-kind="live"
      className="px-1 text-[13px] leading-snug text-slate-400"
      title={t("assistant.liveTitle", { defaultValue: "Being recognised while it is said: the transcript line replaces it" })}
    >
      <span className="text-[10px] text-slate-500 mr-1.5 tabular-nums">{time(new Date(line.at).toISOString())}</span>
      <Mic size={10} className="inline text-sky-400 mr-1 -mt-0.5 animate-pulse" aria-hidden />
      <span className="font-medium text-slate-300">{line.name}:</span> <span className="italic">{line.text}</span>
      <span className="inline-block ml-0.5 w-1.5 animate-pulse text-sky-300" aria-hidden>
        …
      </span>
    </div>
  );
}

// ─── notice ─────────────────────────────────────────────────────────────

export function NoticeRow({ msg }: { msg: ChatMessageDTO }) {
  const level = msg.meta?.level;
  const tone =
    level === "joined"
      ? "border-red-500/40 bg-red-500/10 text-red-100"
      : level === "error"
        ? "border-amber-500/40 bg-amber-500/10 text-amber-100"
        : "border-primary-600 bg-primary-800/70 text-slate-300";
  return (
    <div
      data-testid={`chat-msg-${msg.id}`}
      data-kind="notice"
      role="status"
      className={`mx-2 my-1 rounded-md border px-3 py-2 text-xs flex gap-2 ${tone}`}
    >
      <Info size={14} className="flex-shrink-0 mt-0.5" />
      <span>{msg.message}</span>
    </div>
  );
}

// ─── answer ─────────────────────────────────────────────────────────────

export function AssistantBubble({ msg, parent }: { msg: ChatMessageDTO; parent: ChatMessageDTO | null }) {
  const { t } = useTranslation();
  const meta = msg.meta ?? {};
  const thinking = meta.status === "thinking" || (meta.status === "streaming" && !msg.message);
  const q = meta.question;
  return (
    <div data-testid={`chat-msg-${msg.id}`} data-kind="assistant" className="self-start max-w-[92%] w-full">
      <div className="text-xs text-slate-400 mb-0.5 px-1 flex items-center gap-1">
        <Bot size={12} className="text-sky-300" />
        <span>{msg.sender_name}</span>
        <span className="text-[9px] uppercase tracking-wide bg-sky-500/20 text-sky-200 rounded px-1">
          {t("assistant.aiBadge", { defaultValue: "AI" })}
        </span>
      </div>
      <div className="rounded-lg px-3 py-2 text-sm break-words bg-sky-950/60 text-slate-100 border border-sky-800/60">
        {(parent || q) && (
          <div className="mb-1 pl-2 border-l-2 border-sky-700/60 text-xs text-slate-400">
            <div className="font-medium text-slate-300 truncate">
              {parent?.sender_name ?? q?.name}
              {q?.source === "voice" && (
                <Mic size={10} className="inline ml-1 -mt-0.5" aria-label={t("assistant.spoken", { defaultValue: "spoken" })} />
              )}
            </div>
            <div className="truncate">{parent?.message || q?.text}</div>
          </div>
        )}
        {thinking && (
          <div className="flex items-center gap-2 text-slate-300 text-xs py-0.5" data-testid="assistant-thinking">
            <Loader2 size={14} className="animate-spin" />
            {meta.progress?.label || t("assistant.thinking", { defaultValue: "Thinking…" })}
          </div>
        )}
        {msg.message && <Markdown text={msg.message} />}
        {!thinking && meta.progress?.label && (
          <div className="flex items-center gap-2 text-sky-200 text-xs mt-1" data-testid="assistant-progress">
            <Loader2 size={12} className="animate-spin" />
            {meta.progress.label}
          </div>
        )}
        {meta.cards && meta.cards.length > 0 && (
          <div className="mt-2 flex flex-col gap-2">
            {meta.cards.map((c, i) => (
              <Card key={`${c.type}-${c.id ?? c.slug ?? i}`} card={c} videoStatus={meta.video_status} />
            ))}
          </div>
        )}
        {meta.speech === "interrupted" && (
          <div className="mt-1 text-[11px] text-slate-400 italic">
            {t("assistant.interrupted", { defaultValue: "Spoken answer interrupted — the full answer is above." })}
          </div>
        )}
      </div>
      <div className="text-[10px] text-slate-500 mt-0.5 px-1">{time(msg.sent_at)}</div>
    </div>
  );
}

function CardShell({ icon, title, children }: { icon: React.ReactNode; title: string; children?: React.ReactNode }) {
  return (
    <div className="rounded-md border border-sky-800/60 bg-primary-900/70 p-2 text-xs">
      <div className="flex items-center gap-2 font-medium text-slate-100">
        {icon}
        <span className="truncate">{title}</span>
      </div>
      {children && <div className="mt-1.5">{children}</div>}
    </div>
  );
}

function OpenLink({ href, label }: { href?: string; label: string }) {
  if (!href) return null;
  return (
    <a
      href={href}
      {...linkProps}
      className="inline-flex items-center gap-1 rounded bg-sky-600/30 hover:bg-sky-600/50 px-2 py-1 text-sky-100"
    >
      <ExternalLink size={12} />
      {label}
    </a>
  );
}

function Card({ card, videoStatus }: { card: ChatCard; videoStatus?: string }) {
  const { t } = useTranslation();
  const open = t("assistant.openNewTab", { defaultValue: "Open in new tab" });
  switch (card.type) {
    case "document":
    case "saved_doc":
      return (
        <CardShell icon={<FileText size={14} className="text-sky-300" />} title={card.title || t("assistant.document", { defaultValue: "Document" })}>
          <OpenLink href={card.url} label={open} />
        </CardShell>
      );
    case "wiki":
      return (
        <CardShell icon={<BookOpen size={14} className="text-sky-300" />} title={card.title || card.slug || "Wiki"}>
          <OpenLink href={card.url} label={open} />
        </CardShell>
      );
    case "link":
      return (
        <CardShell icon={<ExternalLink size={14} className="text-sky-300" />} title={card.title || card.url || ""}>
          <OpenLink href={card.url} label={open} />
        </CardShell>
      );
    case "image":
      return card.url ? (
        <a href={card.url} {...linkProps} className="block" title={open}>
          <img src={card.url} alt={card.prompt || ""} className="max-w-full max-h-72 rounded-md border border-sky-800/60" />
        </a>
      ) : null;
    case "video":
      return (
        <CardShell icon={<Video size={14} className="text-sky-300" />} title={card.prompt || t("assistant.video", { defaultValue: "Video" })}>
          {videoStatus === "draft" || videoStatus === "saved" ? (
            <video src={card.url} poster={card.poster_url} controls className="w-full rounded" preload="none" />
          ) : videoStatus === "failed" || videoStatus === "cancelled" || videoStatus === "expired" ? (
            <span className="text-amber-200">{t("assistant.videoFailed", { defaultValue: "The video could not be made." })}</span>
          ) : (
            <span className="text-slate-400">{t("assistant.videoRendering", { defaultValue: "Rendering…" })}</span>
          )}
          {(videoStatus === "draft" || videoStatus === "saved") && (
            <div className="mt-1">
              <OpenLink href={card.url} label={open} />
            </div>
          )}
        </CardShell>
      );
    case "draft":
      return (
        <CardShell icon={<FileText size={14} className="text-sky-300" />} title={card.title || t("assistant.draft", { defaultValue: "Document draft" })}>
          <div className="flex gap-2">
            <a href={card.docx_url} {...linkProps} className="inline-flex items-center gap-1 rounded bg-sky-600/30 hover:bg-sky-600/50 px-2 py-1 text-sky-100">
              <Download size={12} /> Word
            </a>
            <a href={card.pdf_url} {...linkProps} className="inline-flex items-center gap-1 rounded bg-sky-600/30 hover:bg-sky-600/50 px-2 py-1 text-sky-100">
              <ExternalLink size={12} /> PDF
            </a>
          </div>
        </CardShell>
      );
    case "data_file":
      return (
        <CardShell icon={<FileSpreadsheet size={14} className="text-sky-300" />} title={card.title || t("assistant.dataFile", { defaultValue: "Collected data" })}>
          <a href={card.url} {...linkProps} className="inline-flex items-center gap-1 rounded bg-sky-600/30 hover:bg-sky-600/50 px-2 py-1 text-sky-100">
            <Download size={12} /> {t("assistant.download", { defaultValue: "Download" })}
          </a>
        </CardShell>
      );
    case "weather":
      return <WeatherCard data={card.data ?? {}} />;
    case "map": {
      const d = (card.data ?? {}) as { desc?: string; total?: number; shown?: number };
      return (
        <CardShell icon={<MapIcon size={14} className="text-sky-300" />} title={d.desc || t("assistant.map", { defaultValue: "Map" })}>
          <span className="text-slate-300">
            {t("assistant.mapSummary", {
              total: d.total ?? 0,
              defaultValue: "{{total}} members. Their locations are shown to signed-in members on TI One Voice only.",
            })}
          </span>
          <div className="mt-1">
            <OpenLink href="https://one.witysk.org/" label={t("assistant.openOneVoice", { defaultValue: "Open TI One Voice" })} />
          </div>
        </CardShell>
      );
    }
    default:
      return null;
  }
}

function WeatherCard({ data }: { data: Record<string, unknown> }) {
  const cur = (data.current ?? {}) as Record<string, unknown>;
  const days = (Array.isArray(data.daily) ? data.daily : []) as Record<string, unknown>[];
  const unit = (data.unit as string) || "°";
  const place = (data.location as string) || (data.place as string) || (data.city as string) || "";
  return (
    <CardShell icon={<CloudSun size={14} className="text-sky-300" />} title={place || "Weather"}>
      {cur.temp != null && (
        <div className="text-slate-200">
          <span className="text-lg font-semibold">
            {String(cur.temp)}
            {unit}
          </span>{" "}
          {String(cur.label ?? "")}
        </div>
      )}
      {days.length > 0 && (
        <div className="mt-1 grid grid-cols-4 gap-1 text-[11px] text-slate-300">
          {days.slice(0, 8).map((d, i) => (
            <div key={i} className="rounded bg-primary-800/70 px-1 py-0.5 text-center">
              <div className="text-slate-400">{String(d.day ?? "")}</div>
              <div>
                {String(d.lo ?? "")}–{String(d.hi ?? "")}
                {unit}
              </div>
            </div>
          ))}
        </div>
      )}
    </CardShell>
  );
}
