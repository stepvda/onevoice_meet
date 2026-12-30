/**
 * The two dialogs of the Meet AI assistant (docs/AI_ASSISTANT.md):
 *
 *  - AssistantNotice (TRA-13/14): everyone in the meeting is told, once per
 *    assistant session, that an AI assistant is listening and transcribing.
 *    Late joiners already saw it in the lobby; the acknowledgement is kept
 *    per session id so they are not asked twice.
 *  - EndMeetingDialog (END-2/3): when the meeting has a transcript, End
 *    offers "Download transcript and end", "End without saving" and Cancel.
 *    A failed download does not end the meeting.
 */
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Bot, Download, Loader2, Power } from "lucide-react";
import { Button, Card } from "../ui";

const ACK_PREFIX = "meet:assistant-ack:";

export function acknowledgeAssistant(sessionId: string) {
  try {
    sessionStorage.setItem(ACK_PREFIX + sessionId, "1");
  } catch {
    /* private mode */
  }
}

export function assistantAcknowledged(sessionId: string): boolean {
  try {
    return sessionStorage.getItem(ACK_PREFIX + sessionId) === "1";
  } catch {
    return false;
  }
}

export function AssistantNotice({
  sessionId,
  notice,
  name,
}: {
  sessionId: string | null;
  notice: string;
  name: string;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  useEffect(() => {
    setOpen(!!sessionId && !assistantAcknowledged(sessionId));
  }, [sessionId]);
  if (!open || !sessionId) return null;
  const ok = () => {
    acknowledgeAssistant(sessionId);
    setOpen(false);
  };
  return (
    <div
      data-testid="assistant-notice"
      className="fixed inset-0 z-50 flex items-start justify-center bg-black/60 backdrop-blur-sm pt-16 px-4"
      role="alertdialog"
      aria-modal="true"
      aria-labelledby="assistant-notice-title"
    >
      <Card className="w-full max-w-lg">
        <h2 id="assistant-notice-title" className="text-lg font-semibold mb-3 flex items-center gap-2 text-slate-50">
          <span className="relative inline-flex">
            <Bot size={18} className="text-accent-500" />
            <span className="absolute -top-0.5 -right-0.5 w-2 h-2 rounded-full bg-red-500 animate-pulse" aria-hidden />
          </span>
          {t("assistant.noticeTitle", { defaultValue: "{{name}} is listening", name })}
        </h2>
        <p className="text-sm text-slate-200 leading-relaxed mb-5">{notice}</p>
        <Button type="button" onClick={ok} data-testid="assistant-notice-ok" autoFocus>
          {t("assistant.noticeOk", { defaultValue: "I understand" })}
        </Button>
      </Card>
    </div>
  );
}

export function EndMeetingDialog({
  open,
  onCancel,
  onEnd,
  download,
}: {
  open: boolean;
  onCancel: () => void;
  /** Ends the meeting; rejects when ending failed. */
  onEnd: () => Promise<void>;
  /** Downloads the transcript; rejects on any failure (END-3). */
  download: () => Promise<void>;
}) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState<"download" | "end" | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    if (open) {
      setErr(null);
      setBusy(null);
    }
  }, [open]);
  if (!open) return null;

  async function downloadAndEnd() {
    setErr(null);
    setBusy("download");
    try {
      await download();
    } catch {
      // END-3: no transcript in hand, so the meeting stays open.
      setErr(
        t("assistant.downloadFailed", {
          defaultValue:
            "The transcript could not be downloaded, so the meeting was not ended. Try again, or end without saving.",
        }),
      );
      setBusy(null);
      return;
    }
    await end();
  }

  async function end() {
    setBusy("end");
    try {
      await onEnd();
    } catch (e) {
      setErr((e as Error).message);
      setBusy(null);
    }
  }

  return (
    <div
      data-testid="end-meeting-dialog"
      className="fixed inset-0 z-50 flex items-start justify-center bg-black/60 backdrop-blur-sm pt-16 px-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="end-meeting-title"
    >
      <Card className="w-full max-w-lg">
        <h2 id="end-meeting-title" className="text-lg font-semibold mb-2 text-slate-50">
          {t("assistant.endTitle", { defaultValue: "End the meeting for everyone?" })}
        </h2>
        <p className="text-sm text-slate-300 mb-5 leading-relaxed">
          {t("assistant.endBody", {
            defaultValue:
              "Ending the meeting permanently deletes its transcript, chat and the assistant's audio. Download the transcript first if you want to keep it.",
          })}
        </p>
        {err && (
          <p role="alert" className="text-sm text-red-300 mb-4">
            {err}
          </p>
        )}
        <div className="flex flex-wrap items-center gap-3">
          <Button type="button" onClick={downloadAndEnd} disabled={!!busy} data-testid="end-download">
            {busy === "download" ? <Loader2 size={16} className="animate-spin" /> : <Download size={16} />}
            {t("assistant.endDownload", { defaultValue: "Download transcript and end" })}
          </Button>
          <Button type="button" variant="danger" onClick={end} disabled={!!busy} data-testid="end-no-save">
            {busy === "end" ? <Loader2 size={16} className="animate-spin" /> : <Power size={16} />}
            {t("assistant.endNoSave", { defaultValue: "End without saving" })}
          </Button>
          <Button type="button" variant="ghost" onClick={onCancel} disabled={!!busy} data-testid="end-cancel">
            {t("assistant.endCancel", { defaultValue: "Cancel" })}
          </Button>
        </div>
      </Card>
    </div>
  );
}
