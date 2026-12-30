# Meet AI assistant: response time and conversation quality

Analysis of the first live meeting with the assistant (2026-12-30, 20:29–20:45 UTC) and a plan to make it
answer about as fast as a person would. Status: all phases approved on 2026-12-30 and built; §8 lists what
was built, its switches and how to check it. Companion to [AI_ASSISTANT.md](AI_ASSISTANT.md).

## 1. What the meeting measured

Seven answers. "Speech end" is the end of the asker's last utterance (the transcript line's `t1`); the rest
comes from the meeting-api log (`ASSISTANT latency`), One Voice's `requests.log`, the macstudio Caddy access
log and the AI engine log.

| Answer | Speech end → question at meeting-api | Question → first audio | One Voice stream (Caddy) | Stream size |
|---|---|---|---|---|
| "say hello" | 0.9 s | 39.6 s | 37.6 s | 87 B |
| sycophancy | 1.0 s | 33.4 s | 32.1 s | 262 B |
| "there was a question for you" | 0.9 s | 31.4 s | 30.5 s | 57 B |
| find the report, read a summary | 2.1 s | 40.8 s | 44.2 s | 2,525 B |
| "go and find the flaws in…" | 1.3 s | 30.5 s | 29.2 s | 57 B |
| flaws in the report | 1.4 s | 40.6 s | 60.9 s | 1,817 B |
| "what have you found?" | 1.2 s | 48.6 s | 46.8 s | 254 B |

Per stage:

| Stage | Time | Share |
|---|---|---|
| Silence before the agent closes the utterance (`END_SILENCE_MS`, [vad.py:49](../meetpp-agent/agent/vad.py#L49)) | 0.8 s, fixed | 2% |
| Recognition (tier 2, Mac Studio), wake name, line + question posted | 0.1–1.3 s | 2% |
| **One Voice `chat/stream`: request → first byte** | **29–47 s** (and up to 61 s to the end) | **~95%** |
| First spoken chunk synthesised (Kokoro) | 0.5–1.2 s | 2% |

So the speech side is not the problem today. Speech in, speech out and the network add about 2 s together;
One Voice's answer pipeline adds 30–60 s.

## 2. Where the 30–60 s goes

What the logs prove:

- One Voice answers the HTTP request in about 30 ms (`requests.log`, `duration_ms` 30–36, the time to the
  response headers). Its first **byte** arrives at the very end: meeting-api receives the headers at the
  moment the stream ends. The macstudio Caddy (`encode zstd gzip`, One Voice `react/Caddyfile.macstudio:169`) holds the
  headers until the first body byte, so the delay is One Voice writing nothing for 30–60 s. The streams carry
  no progress or keep-alive events at all (87 bytes for "say hello"), and the Turris router proxy streams
  straight through (`flush_interval -1`).
- The model is fast when it has the engine to itself (time to first token 0.25–0.9 s, ~100 tokens/s). It did
  not have it: see "Measured cause" below. (A first reading of the log in the wrong time zone, an hour
  early, showed an idle engine; the meeting ran 21:29–21:45 in the Mac Studio's local time.)
- The engine's prompt cache is on (`APC_ENABLED=1`, exact-prefix reuse from 4,096 tokens, 24 checkpoint
  entries, tuned by the owner on a 14-day replay). On the meeting day it was used for 45 of 1,909 eligible
  prompts (2%), most likely pushed out by the job below; its settings are left as they are.

What happens inside One Voice before the first byte, for a delegated voice-mode call (code reading, file
references in One Voice `react/backend/app/`):

1. Turn engine `plan` → a **decide** model call (220 tokens, thinking off, 6 s voice timeout, one retry on bad
   JSON) — `services/turn/decide.py:334–351`.
2. Knowledge-base index search (MiniLM/FAISS; about 3 s when the index is cold) —
   `chatbot_service.py:12318`, 5393–5466.
3. An intent-router call when no keyword gate matched (40 tokens), a search-query call before a KB/web
   search (40 tokens), SearXNG web search when the web gate is on (30 s timeout) — 6352–6394, 6491–6503,
   12649.
4. Pinned documents, profile, community, statistics, memory context, the meeting transcript as
   "UPLOADED DOCUMENT CONTENT" (database and local vectors; no model calls).
5. The answer call (streams, thinking off, max_tokens 8192) — 12873–12888.
6. Then the **guards hold the text back**: `PlanningLeakGuard` holds the first paragraph (up to 700
   characters or a blank line) — `services/answer_guards.py:510–529`, so a one-to-three-sentence voice reply
   is held whole until generation ends; `RepeatGuard` holds the opening and regenerates once when it
   repeats an earlier one (311–323; every answer opened with the same greeting, see C1); `[FETCH:…]` markers
   trigger up to 3 more full rounds.
7. On a 429/503 from the gateway, `llm_switchboard.py:416–433` sleeps up to 20 s and retries; the whole
   pipeline is retried once when it fails before any text (`generate_response_stream_with_retry`, 12103).

**Measured cause: the engine was busy with a long background job in the interactive lane.** The AI engine's
log for "say hello" (Mac Studio local time):

| Call | Arrived | Prompt → generated | Done | Time |
|---|---|---|---|---|
| decide (One Voice turn engine) | 21:30:04.2 | 1,349 → 116 tokens | 21:30:24.2 (prefill ended 17.9) | 20.4 s |
| intent router | 21:30:24.2 | 380 → 4 | 21:30:25.0 | 0.9 s |
| answer (streamed) | 21:30:24.2 | 9,899 → 22 | 21:30:41.6 (first token 36.9) | 17.4 s, 4.4 tok/s |

Together 38 s, the 37.6 s Caddy measured. Running next to them, back to back: a one-off KB Wiki
entity-extraction script (`run_wiki_ner.py`, started 20:59) sending 60,000-character excerpts (~15k tokens,
up to 2,500 generated) **with One Voice's interactive key**, because a script outside a KB Wiki job is not
marked as background work. Each of its calls took the engine's prompt processing for ~10–20 s, and a short
call that arrived behind it waited. Meet's transcript self-correction added more calls on the same key. So
about 95% of the delay was waiting for the engine, not One Voice's own steps, which add 1–3 s (the decide
call, KB search, the router, the guards holding the first paragraph).

## 3. What fast voice assistants do

**Claude's voice mode.** Anthropic has not published how it is built or how fast it is. Public: it is
turn-based ("Claude listens, pauses to think, and then responds"), hands-free mode "responds to natural
pauses", you interrupt by speaking, it uses "the fastest version of whichever model you've selected", and in
2025 Anthropic listed ElevenLabs as its text-to-speech subprocessor
([help center](https://support.claude.com/en/articles/11101966-use-voice-mode),
[changelog](https://claude.com/changelog/voice-mode-models-tools-languages),
[The Decoder](https://the-decoder.com/anthropics-claude-uses-elevenlabs-technology-for-speech-features-rather-than-an-in-house-model/)).
That points to a cascade like ours (speech-to-text → model → text-to-speech) built for speed, but there is no
implementation to copy. What makes such cascades feel instant is well documented:

| Technique | What it saves | Source |
|---|---|---|
| Semantic end-of-turn detection: VAD pause of 200 ms, then a small model decides "finished?" (Smart Turn v3: 8 MB, 12–60 ms on CPU; LiveKit turn detector) | 300–600 ms, and no more answers to half sentences | [Smart Turn v3](https://www.daily.co/blog/announcing-smart-turn-v3-with-cpu-inference-in-just-12ms/), [LiveKit](https://docs.livekit.io/agents/logic/turns/turn-detector.md) |
| Recognition while the person speaks, or a very fast final pass (Parakeet TDT 0.6B v3: ~150× real time on Apple Silicon, a 5 s utterance in ~40 ms) | 200–600 ms | [FluidAudio benchmarks](https://raw.githubusercontent.com/FluidInference/FluidAudio/main/Documentation/Benchmarks.md), [parakeet-mlx](https://github.com/senstella/parakeet-mlx) |
| Speculative answer: start the model on the transcript at the first pause, cancel if the person goes on, keep it if the final transcript matches (costs 30–70% extra model calls) | 100–500 ms | [Deepgram eager end of turn](https://developers.deepgram.com/docs/flux/voice-agent-eager-eot), [LiveKit preemptive generation](https://docs.livekit.io/agents/build/speech/), [arXiv 2606.13450](https://arxiv.org/abs/2606.13450) |
| Prompt-prefix caching (stable system prompt first, the question last) | ~0.3–1.5 s per 1–3k uncached tokens | [MLX on M4 Max](https://gist.github.com/awni/c1790e4c3a39be6e8f1c4afd42423d2d) |
| Reasoning off for voice | 1–10 s | [Qwen3 template](https://huggingface.co/blog/qwen-3-chat-template-deep-dive) (already off here) |
| First spoken piece = first clause, not first sentence; streaming TTS (Qwen3-TTS first packet ~100 ms) | 150–300 ms | [Qwen3-TTS](https://arxiv.org/html/2601.15621), [Kyutai TTS](https://huggingface.co/kyutai/tts-1.6b-en_fr) |
| Instant acknowledgement or a spoken preamble before a tool call ("Let me look that up…"), pre-synthesised | the perceived wait on tool turns, 1–5 s | [OpenAI voice prompting](https://developers.openai.com/api/docs/guides/voice-prompting), [LiveKit `say(audio=)`](https://docs.livekit.io/agents/multimodality/audio/) |

Reference points: people leave ~230 ms between turns; under ~800 ms reads as good, under 1.5 s as
acceptable ([voice agents primer](https://voiceaiandvoiceagents.com/)). Apple's fully local cascade on an
M2 Ultra Mac Studio (streaming STT, Mixtral, streaming TTS) reaches ~920 ms to first audio, against more than
4 s for the naive version ([ChipChat](https://arxiv.org/html/2509.00078v1)). Vendor figures are
self-reported.

**One Voice's own voice mode already does most of this** (voice V2, `ONEVOICE_VOICE_V2=1`): audio streams to
the server in 80 ms frames while the user speaks; parakeet-mlx (tdt-0.6b-v3) recognises during speech;
Smart Turn v3 decides the end of the turn (commit at p ≥ 0.72 after 500 ms of silence, otherwise wait
1.1 s / 1.8 s / 2.0 s depending on how the sentence ends); from 6 words on, the page sends speculative
`chat/stream` requests with the partial text and resubmits when the text grows; nothing unconfirmed is ever
spoken; the reply is spoken clause by clause (first piece ≥ 12 characters at a comma). Its sidecar `voiced`
(One Voice `react/backend/voiced/`, `voice/bridge.py`) is the part to reuse.

A note on "sending a few words to the model while the person is still talking": a model cannot answer a
question it has not heard to the end, and feeding words into a running generation is not something these
engines do. What works is (a) speculative runs at pauses, thrown away when the person goes on (One Voice V2
does this), and (b) warming the prompt cache with everything but the last words, so the final run only has
to read a few new tokens.

## 4. Targets

From the end of the asker's speech to the first word spoken:

| Stage | Today | After phase 1 | After phase 2 |
|---|---|---|---|
| End of turn decided | 0.8 s fixed, and half sentences answered | 0.8 s, half sentences merged | 0.2–0.5 s (semantic) |
| Final transcript | 0.1–1.3 s | same | 0.05–0.15 s (already recognised during speech) |
| Meet → One Voice → first token | 29–47 s | 1–2.5 s | 0.4–1.0 s (prefix cache, speculative start) |
| First chunk synthesised | 0.5–1.2 s | 0.5 s | 0.15–0.3 s (first clause) |
| **Total** | **31–49 s** | **~2.5–4.5 s** | **~0.8–1.5 s** |

With phase 3's instant acknowledgement, the perceived wait becomes ~0.3 s. Zero is not possible in a
cascade with a 35B model, but under a second for the real answer is.

## 5. Plan

### Phase 0 — measure (½ day)
- Meet: log per answer the time to first byte, first text and first audio from meeting-api's side, and
  the agent's recognition time; add them to the `ASSISTANT latency` line. *(Meet; no approval needed.)*
- One Voice: a `TURN_TIMING` INFO line for delegated calls with the duration of each stage of §2 (no
  content), and an early SSE comment (`: working`) so the first byte is not held. *(One Voice — needs
  approval.)*

### Phase 1 — remove the big waits (1–2 days)
One Voice, all limited to delegated voice calls *(needs approval)*:
1. Speech fast path: skip the decide call and the intent router when the question is plain chat, run the
   KB search, pinned documents and memory **in parallel** instead of one after another, and give web search
   a 3 s budget instead of 30 s.
2. Release text sentence by sentence: in voice mode the planning-leak and repeat guards check each sentence
   as it completes instead of holding the first paragraph; no regeneration for a repeated opener.
3. Emit `tool_progress` before a KB search or fetch round, so Meet can say "Let me look that up" (phase 3).
4. Order the prompt for caching: fixed rules first, then history, then the meeting transcript, the question
   last; no timestamps in the fixed part.

Meet *(no approval needed)*:
5. Pause the transcript self-correction while a question is waiting or being answered, and run it at most
   every 30 s otherwise, so it does not compete with answers.
6. Merge half sentences: a wake utterance that ends with "…" or a continuation word ("in", "the", "and",
   "of", "to"…) waits up to 2 s for the same speaker's next utterance and is merged with it (C3).
7. The conversation fixes C1–C5 below.

Gateway / engine *(owner configuration)*:
8. The Meet assistant's key in the interactive lane, the correction calls in the batch lane (built as an
   `X-OVAI-Lane: batch` request header, which can only lower a lane, rather than a second key).
9. ~~Turn on the engine's prompt cache~~: it is on (§2); left as tuned.
10. *(added after the measurement)* Background work gives way: batch-lane requests wait while interactive
    ones run, and a running batch request is stopped and sent again when an interactive one arrives; the
    wiki entity extraction runs as background work wherever it is started from.

### Phase 2 — streaming speech in (3–4 days, Meet + Mac Studio)
*Built differently (§8): meetpp-speech runs as a root-owned LaunchDaemon on the Mac Studio, which only the
owner can reinstall, so item 10 waits. Smart Turn v3 runs in meetpp-agent on turn's CPU instead, and the
"recognition during speech" is a tier-2 recognition at each likely-final pause, reused when the utterance
ends there.*

10. A streaming endpoint in meetpp-speech (WebSocket, 16 kHz PCM per speaker), backed by the same engines as
    One Voice's `voiced`: parakeet-mlx tdt-0.6b-v3 for partial and final text, Smart Turn v3 for the end of
    turn. meetpp-agent streams each speaking participant's frames from the first VAD frame. Whisper stays
    for the meeting transcript where its accuracy is better.
11. End of turn: VAD pause 200–300 ms, then Smart Turn (commit at p ≥ 0.72 after 500 ms, else wait
    1.1–2.0 s — One Voice V2's thresholds), replacing the fixed 800 ms.
12. Wake name on partial text: as soon as "Chatbot" is heard, prepare the answer path (fresh delegated
    token, conversation, participant list) so nothing is left to set up when the question ends.
13. Speculative ask at the first pause with p ≥ 0.35: start the answer with the partial question; keep it
    if the final text matches, cancel and resubmit if not; never speak an unconfirmed answer. Needs a
    cancel path in meeting-api's `ask` (close the One Voice stream).
14. First spoken piece cut at the first clause (≥ 12 characters at a comma), as One Voice V2 does; today
    the first piece waits for a sentence end ([speech.py:58](../meetpp-agent/agent/assistant/speech.py#L58)).

### Phase 3 — feel instant (1 day)
15. When addressed, an acknowledgement in the assistant's voice, pre-synthesised ("Mm-hm.", "One moment.",
    "Let me look that up in the Knowledge Base."): played only if no answer audio is ready ~700 ms after the
    end of the turn, at most once per question, and the tool phrase on `tool_progress`.
16. Optional later: streaming TTS (Qwen3-TTS through the gateway, ~100 ms first packet) instead of
    clip-per-chunk Kokoro.

## 6. Conversation fixes (from the transcript)

- **C1 Every answer opens with a greeting by name.** The question reaches One Voice as `<full name>
  (said in the meeting): …` ([ask.py:147](../meeting-api/app/assistant/ask.py#L147)) and voice mode asks for
  a two-to-five-word opener, so the model greets every time — and the repeat guard may then regenerate.
  Fix: tell it in the meeting context to greet only on the first answer and otherwise answer directly; keep
  the name for who asked, not as a cue to greet.
- **C2 A question without the name is ignored, and "there was a question for you" gets "I am listening".**
  Follow-ups without the name are only taken within 10 s of the last answer
  ([session.py:55](../meetpp-agent/agent/assistant/session.py#L55)), and a pointer back ("there was a question
  for you", "answer that", "what I just asked") is sent as the question itself. Fix: when the wake utterance
  points back or carries no question, send the same speaker's last unanswered utterances of the past
  60 s as the question; tell the model in the context that a pointer back refers to the transcript.
- **C3 Half sentences are answered.** "go and find the flaws in…" was closed at a pause; "…that reports"
  arrived as a separate line. Fix: phase 1 item 6 now, Smart Turn in phase 2.
- **C4 "I will search the Knowledge Base…" without doing it, and the answer twice.** The reply announced a
  search that never ran, then a second, near-identical paragraph followed (a regenerated or continued
  answer appended to the first). Fix (One Voice): in delegated voice mode the model must use the tool before
  answering or say plainly what it did not do; a regenerated answer replaces the first instead of being
  appended.
- **C5 A "five-minute summary" came out at one minute, with two different document counts for the same
  report.** Voice mode caps answers at one to three short sentences; an explicit length ("five minutes",
  "in detail") should lift that cap (about 130 spoken words a minute), and long readings should be built
  from the retrieved text, not from the model's memory of it.
- **C6 Mis-heard words** ("a five minute lasting", "that reports"). Parakeet in phase 2 may do better; the
  glossary already feeds recognition.

## 7. Decisions needed

1. Approval for the One Voice changes in phase 0 and phase 1 items 1–4 (One Voice repository; the spec asks
   for approval before changing it).
2. The gateway keys and the prompt cache (phase 1 items 8–9) are configuration on the Mac Studio that only
   the owner edits.
3. Speculative answers cost an extra 30–70% model calls for questions only. Acceptable?
4. Acknowledgement: a short phrase in the assistant's voice, a soft sound, or nothing?
5. Follow-ups without the name: keep the 10 s window, or widen it to 30 s for the person who asked last
   (more natural, with a small risk of answering talk that was not meant for it)?

## 8. What was built (2026-12-30)

### AI gateway (onevoice-ai, Mac Studio)
- **Batch work gives way** (`[lanes] batch_yield = true`, config/gateway.toml). While an interactive request
  runs or waits, batch-lane admissions wait (`batch_quiet_s` 2 s after the last one ends; at most
  `batch_max_hold_s` 60 s, so background work is never starved). A batch request without streaming runs as an
  internal engine stream; when an interactive request arrives it is stopped (the engine stops generating
  when its stream closes), its lane slot freed, and it is sent again later, at most `batch_max_yields` 3
  times; its caller gets one whole reply as before. Off by default in the code.
- **`X-OVAI-Lane: batch`** request header: a key's request goes to a lower lane (never a higher one).
- Tests: `tests/test_batch_yield.py`.

### TI One Voice (delegated Meet voice calls only)
- `TURN_TIMING` INFO line per call with the time of each stage (no content); an SSE comment `: working` at
  once and every 5 s, so the first byte is never held.
- Fast path: no decide call when the question needs no tool; the knowledge-base search, pinned documents and
  memory in parallel; a 3 s budget for web search.
- The guards release the text sentence by sentence (no regeneration round for a repeated opener).
- `tool_progress` events before a KB search, web search or fetch round (Meet speaks "Let me look that up.").
- C4: no announced search that is not run, a regenerated answer replaces the first one; C5: an explicit
  length ("five minutes", "in detail") lifts the voice brevity cap (~130 spoken words a minute).
- Wiki entity extraction is background work wherever it is started from (`wiki_ner._ner_call`).

### Meet
- **meeting-api**: speculative answers (`POST …/ask` with `"speculative": true` gives a `spec_id` and no chat
  balloon; `POST …/answers/spec/{id}/confirm` with the final question creates the balloon, already filled;
  `…/cancel` stops it and its One Voice stream; unconfirmed runs expire after 30 s); an `ASSISTANT timing`
  log line per answer (first byte, first text, total); the timing fields from the agent in `ASSISTANT
  latency`; corrections in the batch lane; C1 (greet only in the first answer), C2 (a pointer back means
  the asker's last words), C5 (asked length) in the meeting context.
- **meetpp-agent**:
  - End of turn: at a 300 ms pause, Smart Turn v3 (`agent/assistant/turn.py`, vendored model checked by
    SHA-256 at build) reads the utterance: p ≥ 0.72 closes it at 500 ms of silence, p < 0.35 (or text that
    ends on "the", "and"…) waits up to 2 s for the rest, in between the 800 ms default stays. Without the
    model, the 800 ms decides as before. Meet++ is unchanged (the hooks are off there).
  - At a likely-final pause the audio is recognised by tier 2 at once; when the utterance closes there, that
    text is the line's (no second recognition).
  - Speculation: when that text is a question for the assistant, the answer starts at once (speculative);
    it is confirmed and spoken only if the final question has the same words, otherwise cancelled and asked
    again. Nothing unconfirmed is ever spoken.
  - Fillers, pre-synthesised at join: "One moment." when no answer audio is ready 0.7 s after the question
    ended, "Let me look that up." on a search (once each, spoken questions only, never once the answer
    speaks).
  - First spoken piece at the first clause of 12+ characters.
  - C2: follow-ups without the name for 30 s (was 10 s; cross-talk still closes the window); "Chatbot?" after
    a question, or "there was a question for you", takes the asker's unanswered words of the last minute.
    C3: a question that stops mid-sentence waits 2 s for the same speaker's next utterance and is merged.
  - Self-correction pauses while a question waits or is answered, and runs at most every 30 s.

### Switches
| Where | Setting | Default | Off |
|---|---|---|---|
| Gateway | `[lanes] batch_yield` | true on the Mac Studio | `false` + gateway restart |
| meetpp-agent | `ASSISTANT_SMART_TURN` | on | `0`: the 800 ms silence alone |
| meetpp-agent | `ASSISTANT_SPECULATE` | on | `0`: no recognition or answer at pauses |
| meetpp-agent | `ASSISTANT_ACK_PHRASE`, `ASSISTANT_TOOL_PHRASE` | "One moment.", "Let me look that up." | empty: no filler |

### Checking it
- turn: `docker logs meet-meeting-api-1 | grep -E "ASSISTANT (latency|timing|speculative)"` —
  `speech_end_to_speech_ms` is the number that matters (target under 1,500 ms; filler included in the
  perceived wait, not in this number). The agent's `/health` has `speech_end_to_speech_ms_p50`,
  `speculative`, `speculative_used`, `smart_turn_ms_p50`.
- Mac Studio: `TURN_TIMING` lines in One Voice's app log; the gateway's `/ai/health` shows `_batch_yield`
  (`batch_held`, `batch_yields`) in the lane stats.
