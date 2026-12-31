/**
 * Under the chat panel's "Chat" header (INV-1, IND-1, IND-2): the Invite AI
 * assistant button, which becomes the red "listening" state while the
 * assistant is in the meeting, plus Remove (inviter or host, Q-2) and the
 * transcript download (END-2). While it is here, the orb shows what it does
 * (listening, writing it down, thinking, speaking: the live channel), moving
 * with the voice it attends to, as voice mode's orb in TI One Voice.
 */
import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Bot, Download, Loader2, X } from "lucide-react";
import type { Room } from "livekit-client";
import { getAccessToken } from "../../lib/auth";
import { assistantApi, chatApi, type AssistantRoomState } from "../../lib/assistant";
import { useOrbLevel, type AssistantLive, type OrbHandle, type OrbState } from "../../lib/assistantLive";
import AssistantOrb from "./AssistantOrb";

interface Props {
  roomName: string;
  meetingTitle: string;
  enabled: boolean;
  state: AssistantRoomState | null;
  myIdentity: string;
  isOwner: boolean;
  hasTranscript: boolean;
  /** The live channel (state + speaker); idle when absent. */
  live?: Pick<AssistantLive, "state" | "speaker">;
  room?: Room | null;
  /** The chat panel is open: only then does the orb follow audio levels. */
  active?: boolean;
}

const IDLE_LIVE = { state: "idle" as OrbState, speaker: null };

export default function AssistantBar({
  roomName, meetingTitle, enabled, state, myIdentity, isOwner, hasTranscript, live = IDLE_LIVE, room = null,
  active = true,
}: Props) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState<"invite" | "remove" | "download" | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const orbRef = useRef<OrbHandle | null>(null);
  useOrbLevel(room, live, state?.identity ?? null, orbRef, active && !!state);

  function speakerName(identity: string | null): string {
    if (!identity) return "";
    if (identity === myIdentity) return t("assistant.you", { defaultValue: "you" });
    return room?.getParticipantByIdentity(identity)?.name || identity;
  }

  const stateLabel: Record<OrbState, string> = {
    idle: t("assistant.stateIdle", { wake: state?.wake_name ?? "", defaultValue: "Say “{{wake}}” to ask" }),
    listening: t("assistant.stateListening", { name: speakerName(live.speaker), defaultValue: "Listening to {{name}}" }),
    transcribing: t("assistant.stateTranscribing", { defaultValue: "Writing it down" }),
    thinking: t("assistant.stateThinking", { defaultValue: "Thinking…" }),
    speaking: t("assistant.stateSpeaking", { defaultValue: "Speaking" }),
  };

  async function invite() {
    setMsg(null);
    // INV-2: say why, instead of failing somewhere down the line.
    if (!getAccessToken() || !myIdentity.startsWith("user-")) {
      setMsg(
        t("assistant.needsSignIn", {
          defaultValue:
            "Only a participant signed in with TI One Voice can invite the AI assistant: it works with that person's TI One Voice account. Sign in to TI One Voice and join the meeting again.",
        }),
      );
      return;
    }
    setBusy("invite");
    try {
      await assistantApi.invite(roomName);
    } catch (e) {
      setMsg((e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  async function remove() {
    setBusy("remove");
    setMsg(null);
    try {
      await assistantApi.remove(roomName);
    } catch (e) {
      setMsg((e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  async function download() {
    setBusy("download");
    setMsg(null);
    try {
      await chatApi.downloadTranscript(roomName, meetingTitle);
    } catch (e) {
      setMsg((e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  const canRemove = !!state && (state.inviter_identity === myIdentity || isOwner);
  if (!enabled && !state && !hasTranscript) return null;

  return (
    <div className="px-3 py-2 border-b border-primary-700 flex flex-col gap-1.5" data-testid="assistant-bar">
      <div className="flex items-center gap-2 flex-wrap">
        {state && (
          <div className="flex items-center gap-2 min-w-0" data-testid="assistant-live" data-state={live.state}>
            {/* One Voice's idle look is too dim to read at 40 px on the panel's navy:
                its small agent orb's boosts, for idle only (they fade, never jump). */}
            <AssistantOrb
              ref={orbRef}
              state={live.state}
              size={40}
              glowBoost={live.state === "idle" ? 0.9 : 0}
              solidBoost={live.state === "idle" ? 0.35 : 0}
            />
            <span className="text-[11px] text-slate-300 truncate max-w-[9rem]" data-testid="assistant-state">
              {stateLabel[live.state]}
            </span>
          </div>
        )}
        {state ? (
          <div
            data-testid="assistant-listening"
            role="status"
            className="inline-flex items-center gap-2 rounded-lg border border-red-500/60 bg-red-500/15 px-2.5 py-1.5 text-xs text-red-100"
            title={t("assistant.listeningTitle", {
              inviter: state.inviter_name,
              wake: state.wake_name,
              defaultValue: "Invited by {{inviter}}. Everything said is transcribed into the chat. Say “{{wake}}” or type to ask.",
            })}
          >
            <span className="relative flex h-2.5 w-2.5" aria-hidden>
              <span className="absolute inline-flex h-full w-full rounded-full bg-red-500 opacity-60 animate-ping" />
              <span className="relative inline-flex h-2.5 w-2.5 rounded-full bg-red-500" />
            </span>
            <Bot size={14} />
            {t("assistant.listening", { defaultValue: "AI assistant is listening" })}
          </div>
        ) : (
          enabled && (
            <button
              type="button"
              onClick={invite}
              disabled={busy !== null}
              data-testid="assistant-invite"
              className="inline-flex items-center gap-2 rounded-lg border border-sky-600/60 bg-sky-600/20 hover:bg-sky-600/30 px-2.5 py-1.5 text-xs text-sky-100 disabled:opacity-60"
            >
              {busy === "invite" ? <Loader2 size={14} className="animate-spin" /> : <Bot size={14} />}
              {busy === "invite"
                ? t("assistant.inviting", { defaultValue: "Inviting…" })
                : t("assistant.invite", { defaultValue: "Invite AI assistant" })}
            </button>
          )
        )}
        {canRemove && (
          <button
            type="button"
            onClick={remove}
            disabled={busy !== null}
            data-testid="assistant-remove"
            className="inline-flex items-center gap-1 rounded-lg px-2 py-1.5 text-xs text-slate-300 hover:bg-primary-700 disabled:opacity-60"
          >
            {busy === "remove" ? <Loader2 size={12} className="animate-spin" /> : <X size={12} />}
            {t("assistant.remove", { defaultValue: "Remove" })}
          </button>
        )}
        {(hasTranscript || state) && (
          <button
            type="button"
            onClick={download}
            disabled={busy !== null}
            data-testid="assistant-download"
            title={t("assistant.downloadTitle", { defaultValue: "Download the transcript and chat as a text file" })}
            className="ml-auto inline-flex items-center gap-1 rounded-lg px-2 py-1.5 text-xs text-slate-300 hover:bg-primary-700 disabled:opacity-60"
          >
            {busy === "download" ? <Loader2 size={12} className="animate-spin" /> : <Download size={12} />}
            {t("assistant.transcript", { defaultValue: "Transcript" })}
          </button>
        )}
      </div>
      {msg && (
        <p className="text-xs text-amber-200" data-testid="assistant-message">
          {msg}
        </p>
      )}
    </div>
  );
}
