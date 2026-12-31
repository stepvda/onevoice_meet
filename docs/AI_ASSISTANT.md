# Meet AI assistant

How the TI Assistant joins a Meet meeting as a participant, as specified in
*Meet AI assistant – functional specification* (30 December 2026). This
document is the report the specification asks for in §1, written after the
implementation:

- (a) how Meet worked before;
- (b) what was reused;
- (c) the plan by phase and where each requirement stands;
- (d) the questions.

It also lists the TI One Voice changes separately, for approval, with the
measurements, the tests and what was not tested.

**State on 30 December 2026**

- **Meet:** branch `meet-ai-assistant`, not committed.
- **TI One Voice:** branch `feat/meet-assistant` in the worktree
  `~/Dev/wt-meet-assistant`, made from `origin/main` 71487b62c. Not
  committed, not merged and not deployed.
- **onevoice-ai:** not changed.
- **Production:** nothing is deployed.
- **Switches:** both are off by default. In Meet, `ASSISTANT_ENABLED=false`.
  In TI One Voice, `MEET_ASSISTANT_ENABLED=false`.

**Process:** §1 asks for this report before any code, and for approval of
the plan. The request was "implement these specs fully in one go", so the
work went ahead. Everything that touches TI One Voice is on its own branch,
waiting for approval (section 9).

## Contents

1. How Meet worked before (a)
2. What was reused (b)
3. Architecture
4. Security: the delegated session (SEC-1..4)
5. Plan by phase and status per requirement (c)
6. Measurements (ANS-6, ANS-3)
7. Conflicts in the specification, and decisions taken
8. Questions (d) and the defaults used (Q-1..Q-6)
9. Changes in TI One Voice, for approval
10. Settings and how to switch it on
11. Tests, and what was not tested
12. Files

---

## 1. How Meet worked before (a)

**Audio.** LiveKit carries one microphone track per participant.

- The browser does echo cancellation and noise suppression.
- `RoomAudioRenderer` plays every remote track.
- Meet++ (`meetpp-agent`) joins as a hidden participant (`meetpp-…`) and
  subscribes to each participant's track separately, but only for
  participants who consented.
- `TrackConsumer` → Silero VAD → tier-1 Whisper on turn → tier-2 Whisper
  large-v3-turbo on the Mac Studio (`meetpp-speech`), which replaces the
  first line.

**Chat.** Stored in `chat_messages` (SQLite) by meeting-api.

- Posting trusted a `sender_identity` the browser chose.
- `GET /rooms/{room}/chat` needed no token: anyone who knew a room name could
  read it and post as anyone. This is what SEC-3 fixes.
- One request returned at most 1,000 messages, with no paging.
- Clients refetched when a LiveKit data message on topic `meet-chat` said so.

**Chat history.** Kept after the meeting. The host reads it at
`/meetings/{id}/chat` with their TI One Voice login.

**Recording.** LiveKit egress, either a composite recording or the 24/7 TITV
stream. It is independent of the chat. The assistant's voice is a normal
participant track, so a composite recording includes it.

**Single sign-on.**

- `sso-bootstrap.html` on one.witysk.org hands the platform access token to
  Meet in a hidden iframe.
- meeting-api verifies it against the TI One Voice JWKS (ES256).
- Because web sessions are DPoP-bound, Meet's own code cannot call TI One
  Voice APIs: the key is non-extractable and lives in one.witysk.org's
  IndexedDB. The iframe proxies a few allow-listed GETs.

**End meeting.**

- The host's `DELETE /v1/meetings/{id}` deletes the LiveKit room and marks
  the meeting inactive.
- The chat is kept.
- The browser asked with `confirm()`.

## 2. What was reused (b)

### TI One Voice endpoints

These are called by meeting-api with the delegated session (section 4),
unchanged:

| Function | Endpoint(s) |
|---|---|
| Chat and answers | `POST chatbot/chat/stream` (SSE), with `voice_mode`, `map_pins`, `vision_events`, `client_timezone`, `document_context` (the meeting transcript) and `conversation_history` |
| Write | `POST chatbot/compose/stream` (`/compose`), then `GET chatbot/compose/runs/{id}/stream`, `GET compose/drafts/{id}/docx\|preview-html` and `POST chatbot/convert-to-docx\|pdf\|md` |
| Generate | `POST chatbot/generate-image/stream` and `generate-video/stream`, then `GET chatbot/generated-videos/{id}` for progress, and `…/video\|poster` and `generated-images/{id}/image` |
| Collect data | `GET chatbot/collect/{job}` and `GET chatbot/collect/files/{id}` |
| Attachments | `POST chatbot/upload-context`, with the TI Assistant's own file-type list and the 300 MB cap |
| Card targets | `GET documents/{id}/download`, `knowledge-base/{id}/download` and `wiki/articles/{slug}` |
| Conversation | `POST chatbot/conversations` creates one per meeting, titled "Meeting: …"; `DELETE` removes it when the assistant leaves |

Web search, the knowledge base, fact checks, statistics, the library, diary,
My Story, interviews and memory are all inside `chat/stream`. Meet adds no
search of its own, so the TI Assistant's rules apply unchanged (CAP-14).

Cards are parsed from the TI Assistant's own markers: `[PREVIEW_DOC]`,
`[WEATHER]`, `[MAP_PINS]`, image, video, draft, data file, wiki and link. They
are rendered with the same card types.

### Voice components

- **Wake name (LIS-2, LIS-7):** a port of `react/frontend/src/agent/wake`'s
  `nameMatcher`, with the same thresholds and the same 10-second follow-up
  window. It is `meetpp-agent/agent/assistant/wake.py`.
- **Echo guard (LIS-8):** the voice-mode rule. A line is dropped when it is
  at least 6 words with an LCS share of at least 0.8, or at least 3 words
  with a similarity of at least 0.8, against what the assistant just said.
- **Sentence chunking (ANS-3):** the voice-mode limits, 12 characters for
  the first piece and 40–160 after that.
- **Meet++:** the agent infrastructure (`TrackConsumer`, the Silero
  segmenter, the STT worker, `Tier2Client`, reconnects) and `meetpp-speech`
  for Whisper and Kokoro.

**Not reused: TI One Voice's voice service** (`voiced`, Parakeet, its
end-of-question model).

- It is built for one speaker per session and allows two sessions.
- Parakeet runs where Meet cannot reach it.
- Using it would mean changing TI One Voice's voice service.

Its logic was ported instead, as §14 allows.

## 3. Architecture

```
 browser (any participant)          meeting-api (turn)                     TI One Voice
 ───────────────────────            ───────────────────                    ────────────
 Chat panel ── room token ───────▶  chat API (sender from token)
 Invite ──▶ prepare (Bearer) ─────▶ pending session + DPoP key (memory)
          ◀── signed request ─────  ES256 JWS, own key, JWKS published
 SSO iframe (one.witysk.org) ── same-origin POST /api/meet-assistant/delegations ──▶ verify request,
          ◀────────────────────────────────────────────── delegated token (bound to meeting-api's key)
 activate (token) ────────────────▶ verify, keep in memory ─── every call: token + DPoP proof ──▶ TI Assistant
                                    │   ▲  SSE answers, cards                                  (local models
                                    ▼   │                                                       via AI gateway)
                                 meetpp-agent (turn): joins visibly as ai-assistant-…, listens to every
                                 participant, transcribes, wake name, barge-in, speaks (Kokoro via
                                 meetpp-speech on the Mac Studio)
```

The flow, step by step:

1. **Joining.** meeting-api mints a LiveKit token for `ai-assistant-<id>`.
   The agent joins visibly as "Chatbot (AI assistant)" and publishes its
   voice as a microphone track. The room metadata key `assistant` drives the
   indicator for everyone, late joiners included. It has no camera, so it
   gets no tile on the stage nor in recordings (`hasNoTile` in
   `frontend/src/lib/stage.ts`), and its voice never makes it the speaker
   the stage follows.
2. **Transcription.** The agent subscribes to every human participant's
   microphone. Each utterance goes to tier-2 Whisper first, with the
   glossary prompt from TRA-11, and falls back to tier 1. It is posted to
   meeting-api as a `transcript` chat row with the speaker's name. The
   audio is kept in the agent's memory for 180 seconds, for correction, and
   never written to disk.
3. **Addressing.**
   - A line that starts with the wake name, or ends with it after a comma,
     is a question.
   - Without the name, only a reply to a question the assistant just asked
     that person ("Would you like me to open it?", not "Anything else?"),
     within 10 seconds of the end of its speech; anyone else speaking ends
     that window. "Yes" and "no" count as replies there, and also after the
     name ("Chatbot, yes.") for two minutes. The name alone ("Chatbot?") gets
     "Yes?" and the same 10-second window. Everything else needs the name.
     (Until 2026-12-31 every answer opened a 30-second window, and every
     answer in it opened a new one: the assistant answered everything its
     asker said near it.)
   - The name alone after a question ("…? Chatbot?"), or a pointer back
     ("there was a question for you"), takes the speaker's unanswered words
     of the last minute as the question; a question that stops on "the",
     "and"… waits 2 s for the rest of the sentence.
   - The end of a turn is decided by Smart Turn v3 at a 300 ms pause, and a
     likely question is answered speculatively (spoken only once the final
     words match): [AI_ASSISTANT_LATENCY.md](AI_ASSISTANT_LATENCY.md) §8.
   - Every typed chat message is a question.
4. **Answer.**
   - meeting-api adds the question's context (the transcript, the last 12
     answers, the participants and the title) and streams the TI Assistant
     reply into an `assistant` chat row as it arrives.
   - It sends the speakable text to the agent, which cuts it into sentence
     pieces, synthesises them one after another and plays them in 20 ms
     frames.
5. **Barge-in.** Every 30 ms the agent checks whether a human is talking.
   If so, it drops the queued audio and the pending pieces and reports the
   answer as "interrupted". Talking over it opens no window without the
   name. The full answer stays in the chat.
6. **Live text and the orb (§Live).**
   - While a person speaks, the agent recognises their words so far every
     0.7 s (tier 2 only, `priority=interim`: run only on free capacity, never
     queued, so it never delays a transcript line) and sends them to the
     meeting's people over the LiveKit data channel, topic
     `meet-assistant-live`. The chat shows them in italics under the last
     line; the stored transcript line replaces them when the person stops.
     Live text is not stored as such.
   - Everything said is written down and stays in the chat, addressed to the
     assistant or not. When the person stops, the agent stores the line and
     sends a final packet with its id; the chat fetches that line at once
     (besides meeting-api's `chat-refetch` hint) and keeps the live words
     until it is there. If the final recognition finds nothing usable (a
     dropped or degenerate result, a known hallucination) after live words
     were shown, those words are stored as the line (`stt: "live"`). Only
     the assistant's own voice, heard back through someone's speakers, is
     not kept: its live words go.
   - The same channel carries the assistant's state every time it changes
     and every 5 s: listening (with who speaks), transcribing, thinking,
     speaking or idle. The chat's assistant bar shows it as an orb (voice
     mode's sphere from TI One Voice, three.js, a CSS orb without WebGL)
     that follows the level of the voice it attends to, with the state in
     words next to it. Only thinking spins: transcribing (writing a line
     down, after every sentence) looks like listening, so the orb does not
     seem about to answer what was not said to it.
   - Destinations: the human participants the agent sees (no viewers, no
     recorders), the same people who may read the chat. Browsers accept
     these packets only from the assistant's identity.
7. **Correction (TRA-6..10).**
   1. After each line, meeting-api asks the local model for
      recognition-only fixes over the last 5 lines or 60 seconds.
   2. It rejects anything that changes more than a third of the words.
   3. The agent re-transcribes the kept audio with the proposed words as a
      hint, at background priority.
   4. A fix is applied only if the audio supports it. The line changes in
      place, carries a "corrected" mark with the original text, and the
      download uses the corrected text.
8. **End.**
   - When the assistant was in the meeting, End shows a dialog: download and
     end, end without saving, or cancel.
   - The download is a text file, using the room token, so no login is
     needed.
   - If the download fails, the meeting stays open.
   - After End, all chat rows of that meeting (transcript, answers and typed
     chat) are deleted. The agent drops its audio and the delegation is
     revoked.

## 4. Security: the delegated session (SEC-1..4)

TI One Voice web sessions are DPoP-bound and tied to the browser's IP and
user agent. Meet therefore cannot use the inviter's session, and SEC-2 also
forbids it. TI One Voice mints a separate credential instead:

1. **Prepare.** The inviter's browser calls `POST /assistant/prepare` with
   the room token and the TI One Voice token. meeting-api checks four
   things:
   - the feature is on;
   - the inviter is signed in (`user-<sub>` identity, valid TI One Voice
     JWT);
   - there is no other assistant in the meeting (Q-3);
   - the inviter is not a guest (INV-2: guests get the reason instead).

   It then creates a P-256 DPoP key in memory and returns a **request** that
   it signed with its own ES256 key. The request names the room, the inviter
   (`sub`), the key thumbprint (`jkt`) and the assistant id, and lives 180
   seconds. The public key is published at
   `/api/v1/assistant/jwks.json`.
2. **Mint.** The SSO iframe on one.witysk.org POSTs the request
   **same-origin** to `/api/meet-assistant/delegations`, with the user's own
   token and DPoP proof. The user's token does not leave one.witysk.org on
   this path. TI One Voice:
   - verifies the request against Meet's JWKS;
   - checks that `sub` is the signed-in user;
   - burns its `jti`;
   - caps live delegations at 3 per user;
   - mints a token: `aud=meet-assistant`, `type=meet_assistant`, `did`,
     `room`, `cnf.jkt` set to **meeting-api's** key, 15 minutes.
3. **Activate.** The browser hands that token to meeting-api. It is useless
   to the browser, which lacks the key. meeting-api checks the signature
   (TI One Voice JWKS), audience, user, room and key. It keeps the token in
   memory only: never in the database, a log, the chat or the agent. It
   renews the token before expiry, for at most 12 hours.
4. **Every call to TI One Voice** carries the token plus a fresh DPoP proof
   with `ath`. TI One Voice accepts it only if all of these hold:
   - the proof is signed by the bound key;
   - the route is on a fixed allow-list: the TI Assistant routes above and
     the delegation's own renew and revoke;
   - the delegation row is live;
   - the inviter's session has not been revoked;
   - the account is enabled.

   The regular session path does not accept these tokens:
   `verify_asymmetric` refuses any token with `aud`.
5. **Revoke.** The assistant leaving calls `DELETE` on the delegation.
   Signing out of the inviting session also ends it.

How the four security requirements are met:

- **SEC-1:** the inviter's token reaches no other browser, the chat or the
  logs (tests check the agent payload and the chat).
- **SEC-2:** DPoP is not weakened, CORS is not reopened, and Meet does not
  mint TI One Voice tokens.
- **SEC-3:** every chat call needs a room token, and the sender comes from
  it.
- **SEC-4:** history is paged in blocks of up to 1,000 (`before_id`), plus
  an incremental `sync`.

The room token is valid for 6 hours. Chat accepts it up to 18 hours past
expiry, so long meetings keep their chat (A-10). Its signature and room are
still checked.

**Local models only (§2).**

- Meet never calls an AI service itself, except the correction model. That
  model's URL must be on `ASSISTANT_LOCAL_AI_HOSTS` or the call is refused
  (`localonly.py`).
- On the TI One Voice side, the branch makes `get_provider()` fail closed
  for delegated calls: if `DEFAULT_AI` ever names a hosted provider, a
  meeting call gets "AI unavailable", not DeepSeek. The assistant then says
  the local model is unavailable.
- Web search sends only search terms, through the TI Assistant's own search.
- Delegated calls also skip two things:
  - The inviter's live voice bridge: a meeting answer is never spoken on
    their phone.
  - Memory extraction: other participants' words are not written into the
    inviter's memory.

## 5. Plan by phase and status per requirement (c)

The work followed the four phases of §11. All four are implemented. "Live"
means checked in a real meeting, which has **not** happened yet (section
11).

### Phase 1 – chat protection, invite, delegation, participant, indicator, typed questions

| Req. | Status | Notes |
|---|---|---|
| SEC-3, SEC-4 | Done, tested | Room-token principal; paging and `sync`. The old open endpoints now need the token. |
| INV-1 | Done | "Invite AI assistant" under the Chat header. |
| INV-2 | Done, tested | Guests and users who are not signed in see why they cannot invite. |
| INV-3 | Done; One Voice side on its branch | The SSO iframe does it: no second login. |
| INV-4 | Done | Visible participant "Chatbot (AI assistant)", an AI badge and red dot in People, and an "AI" badge on its answers. |
| INV-5 | Done, tested | Leaves 15 s after the inviter leaves; the grace covers a reload. The transcript stays. |
| INV-6 | Done | Guests can type or say questions; answers use the inviter's account. |
| IND-1..3 | Done | Red dot and "Listening" state under the Chat header, red dot on the top-bar Chat button, from room metadata (late joiners included). |
| SEC-1, SEC-2 | Done, tested | Section 4. |

### Phase 2 – transcription, correction, history, End dialog

| Req. | Status | Notes |
|---|---|---|
| TRA-1..4 | Done | Every speaker, live, with names; transcription continues during answers. |
| TRA-5 | Not measured | Whisper large-v3-turbo with the TRA-11 prompt; voice mode uses Parakeet. No word-error comparison was run. |
| TRA-6..10 | Done, tested (logic) | Recognition fixes only, checked against the audio, in place, "corrected" mark with the original, used in the download and as context. |
| TRA-11 | Done | Title, participants, wake name, names and terms from typed chat, and the Meet++ glossary when Meet++ runs. |
| TRA-12 | Done | Transcript rows are chat rows until End. |
| TRA-13 | Done | No opt-out; Meet++'s consent is untouched (Q-6). |
| TRA-14 | Done | Modal on join for everyone (once per assistant session), and a notice in the lobby before entry for late joiners. |
| END-1 | Unchanged | Leave never ends the meeting. |
| END-2, END-3 | Done | Three-button dialog; a failed download keeps the meeting open. |
| END-4 | Done, tested | All chat rows of that meeting are deleted at End; audio was only ever in memory; the delegation is revoked. See Q-6 for Meet++. |

### Phase 3 – voices, addressing by voice, spoken answers, interruption

| Req. | Status | Notes |
|---|---|---|
| ANS-6 | Measured for the 5 Kokoro voices (section 6) | Qwen3-TTS is not available in `meetpp-speech`, so it was not measured. |
| ANS-1, ANS-2, ANS-4, ANS-5 | Done | Speech plus chat balloon; Kokoro am_michael by default; voice and engine are settings. |
| ANS-3 | **Not met** (section 6) | Sentence-by-sentence streaming is done; the 300 ms and 1.5 s targets are not reached on this hardware. |
| LIS-1, LIS-2, LIS-3 | Done, tested | Wake name at the start, or at the end after a comma; typed messages are always questions. |
| LIS-4, LIS-5 | Done, tested with fakes | Barge-in stops and drops all queued speech; under 250 ms of speech (coughs, noise) does not interrupt. Not timed live. |
| LIS-6, LIS-7 | Done, tested | Without the name only a reply to a question it asked that person, within 10 s (2026-12-31; a 30 s window after every answer before); silent when others talk; the full answer stays in the chat. |
| LIS-8 | Done | It does not subscribe to itself, plus the echo-text guard. Barge-in relies on the listeners' browser echo cancellation. |

### Phase 4 – attachments and the capabilities in §8

| Req. | Status | Notes |
|---|---|---|
| CAP-1, CAP-2 | Done | Paperclip and paste, same types and 300 MB as the TI Assistant; HTML, XML and SVG refused; images go to vision. |
| CAP-3 | Done | Library, knowledge-base and wiki cards open in a new tab through signed, short-lived Meet links. |
| CAP-4..10 | Done | Through `chat/stream`: library, diary, My Story, interviews, memory (read), web search with sources, knowledge base, wiki, pasted links, fact checks and statistics. |
| CAP-11 | Done | `/compose` gives a Word/PDF card; `/generate` and `/generate video` with progress; data collection with progress. |
| CAP-12 | Done | Weather, map (count only, see section 7), image, video, draft and data-file cards. |
| CAP-13, CAP-14 | Done | The TI Assistant's own endpoints, rules and file limits. |

## 6. Measurements (ANS-6, ANS-3)

**Setup.**

- `meetpp-speech` on the Mac Studio (M5 Max): Kokoro-82M on the CPU (ONNX).
- Script: `meetpp-agent/scripts/ans6_voice_samples.py`. It runs on the Mac
  Studio itself, so the service secret stays there, and cuts the text
  exactly as the agent does (a test keeps the two in step).
- Measured on 30 December 2026 at 20:05. The Mac Studio's load average was
  6.8 from other work, so the times are realistic rather than best case.
- Samples are in `docs/ai-assistant-voice-samples/`: three answers per
  voice, as `.m4a`, plus `results.json` and `results.md`.

**Results.** "First audio" is the time from asking for the first sentence
piece to having its audio.

| Voice | First audio, median | First audio, max | Synthesis / audio length |
|---|---:|---:|---:|
| am_michael (default) | 689 ms | 2,104 ms | 0.24 |
| am_onyx | 782 ms | 1,396 ms | 0.21 |
| am_adam | 720 ms | 1,445 ms | 0.23 |
| bm_george | 817 ms | 1,631 ms | 0.22 |
| bm_lewis | 656 ms | 1,529 ms | 0.20 |

**What this shows.**

- **First audio grows with the length of the first piece, because Kokoro
  does not stream inside a sentence:**
  - about 0.3 s for "Good question." (14 characters);
  - 0.65–0.82 s for a 51-character sentence;
  - 1.4–2.1 s for a 120-character sentence.
- **The ANS-3 target of 300 ms per sentence is met only for very short
  first pieces.**
- **Later pieces never make the voice stall:** synthesis runs at about 0.2×
  real time, and the next piece is made while the previous one plays.
- **Question to speech (target 1.5 s) is longer**, as a sum of these parts:
  1. 800 ms of silence to know the question has ended;
  2. tier-2 Whisper, a few hundred ms;
  3. the local model's first sentence, not measured here;
  4. the first piece's synthesis, measured above;
  5. the network to turn.

  A realistic total is 2.5–4 s. Each answer logs the real figures in
  meeting-api: `ASSISTANT latency | … question→speech=… first_audio=…`.
  The first meeting measured 30–48 s, almost all of it waiting for a busy
  engine; the measurement and the changes that followed are in
  [AI_ASSISTANT_LATENCY.md](AI_ASSISTANT_LATENCY.md).
- **Choice:** am_michael stays the default, as ANS-4 says. The four
  alternatives are equally fast. The difference is how they sound: listen
  to the samples.

**Options to reach ANS-3.** These are not implemented and need a decision:

1. Kokoro on the Mac Studio's GPU through MLX, instead of ONNX on the CPU.
   This would likely be several times faster. It is a change to
   `meetpp-speech` and needs a measurement.
2. A shorter first piece, cut at a comma or after a few words. This sounds
   less natural.
3. Accept the measured times.

## 7. Conflicts in the specification, and decisions taken

1. **ANS-3 vs ANS-4 on this hardware:** see section 6.
2. **LIS-5, 300 ms barge-in vs "coughs and noise don't interrupt".**
   - Ignoring coughs needs about 250 ms of speech before the agent decides.
   - It then stops sending within about 30 ms and drops at most 200 ms of
     queued audio.
   - Listeners still hear what their jitter buffer holds, typically
     50–150 ms.

   So the stop lands at about 300–450 ms after someone starts talking. This
   was not timed live.
3. **Q-6 says "one shared agent and one transcription".** Sharing one
   transcription would either make Meet++ hear people who did not consent,
   or make the assistant's transcript depend on Meet++ consent. Both break
   a rule (TRA-13, or Meet++'s consent).
   - **Built:** the same agent process, engines and speech service, but a
     separate listener for the assistant.
   - **Cost:** in a meeting with both, consented speech is transcribed
     twice, which doubles the load on the speech service.
   - **Retention:** see Q-6 in section 8.
4. **END-4 deletes the typed chat too.** TRA-12 makes the transcript part
   of the chat, so End deletes every chat row of a meeting the assistant was
   in. The host's post-meeting chat page is empty for such meetings.
   Meetings without the assistant keep their chat as before (A-10).
5. **Map cards (CAP-12, proposed).** The TI Assistant's `[MAP_PINS]` carries
   signatories' locations. In a meeting that would show them to guests, so
   Meet shows only the count and description, no pins. Please confirm.
6. **Card links end when the assistant leaves.** Cards open through
   meeting-api with the delegated session, which is never stored. After the
   assistant leaves, old cards answer 410 ("no longer available"). Keeping
   them would mean storing a credential.
7. **TRA-5 accuracy "at least voice mode":** different engines (section 5).
   Not measured.
8. **§14 says Meet's `sso-bootstrap.html` is the one deployed.** It was not:
   the deployed copy had added Mail and Docs. The Meet copy is now the same
   as the TI One Voice branch copy, which adds only the delegate handler.
9. **Wake name.** "Chatbot" is accepted at the start of a sentence (after
   "hey", "ok", "so" and similar) and at the end after a comma ("…, Chatbot?").
   Other mid-sentence mentions do not count. Please confirm the end form.
10. **Language.** Recognition defaults to English
    (`ASSISTANT_STT_LANGUAGE=en`), and the voice is English (Q-4). For the
    voice-mode languages, set the language per deployment. Automatic
    detection per line is not wired yet.

## 8. Questions (d) and the defaults used (Q-1..Q-6)

All defaults from §10 are implemented. Please confirm.

- **Q-1** Everybody leaves: when LiveKit closes the room, the assistant
  stops. It must be invited again, and the chat stays until End.
- **Q-2** The inviter and the host can remove it. The button is under the
  Chat header, plus X in People for the host.
- **Q-3** One assistant per meeting, with a database constraint. A second
  invite gets 409.
- **Q-4** Recognition language as configured, default English. Answers
  are spoken in English.
- **Q-5** No account details and no log access: the token's route
  allow-list excludes them.
- **Q-6** Meet++ and the assistant can run in the same meeting, with the
  deviation in section 7.3. Retention:
  - The assistant's transcript lives in the chat and is deleted at End
    (END-4).
  - Meet++ keeps its own transcript of the people who consented, with its
    own 30-day rule after publishing. End does not touch it.
  - So after End, Meet++'s minutes may still contain what consenting
    people said.
  - If END-4 must cover that too, End would have to delete the Meet++
    session as well when the assistant was present. That is not done; it
    is the author's choice.

Further questions:

1. ANS-3: which option from section 6?
2. Map cards without pins (section 7.5)?
3. The wake name at the end of a sentence (section 7.9)?
4. Pilot: `ASSISTANT_PILOT_OWNER_SUBS` limits the feature to some hosts'
   meetings. Which hosts first?

## 9. Changes in TI One Voice, for approval

These are on branch `feat/meet-assistant` in `~/Dev/wt-meet-assistant`
(from origin/main 71487b62c). They are not committed, not merged and not
deployed. Nothing else in `~/Dev/onevoice` changed. `onevoice-ai` is
unchanged.

| File | Change |
|---|---|
| `react/backend/app/utils/meet_assistant.py` (new) | Verifies Meet's request, mints and verifies the delegated token, the route allow-list, and the "delegated call" context flag. |
| `react/backend/app/routers/meet_assistant.py` (new) | `POST /api/meet-assistant/delegations`, `POST …/{did}/renew` and `DELETE …/{did}`. |
| `react/backend/app/models/meet_assistant.py` (new) | `meet_assistant_delegations` table (no tokens stored). |
| `react/backend/app/dependencies.py` | `get_current_user` accepts a `meet_assistant` token only through `_meet_assistant_user`: DPoP with `ath` against `cnf.jkt`, allow-listed route, live delegation, parent session not revoked, account enabled. Other tokens follow the unchanged path. |
| `react/backend/app/routers/chatbot.py` | Delegated calls skip `_voice_begin` (the inviter's live voice bridge) and memory extraction. |
| `react/backend/app/ai_provider.py` | `get_provider()` returns a disabled provider for delegated calls when the configured one is not local: fails closed. |
| `react/backend/app/config.py` | `MEET_ASSISTANT_ENABLED` (default false), `_REQUEST_ISSUER`, `_REQUEST_JWKS_URL`, `_REQUEST_JWKS_JSON`, `_TOKEN_MINUTES` (15), `_MAX_HOURS` (12), `_MAX_ACTIVE` (3). |
| `react/backend/app/cluster/cdc/tables.py` | The new table is LOCAL_ONLY, like `user_sessions`. |
| `react/backend/app/main.py`, `routers/__init__.py`, `models/__init__.py` | Registration. |
| `react/frontend/public/sso-bootstrap.html` | The `witysk-sso-delegate` message, from meet.witysk.org only: forwards the signed request same-origin with the session's DPoP proof and posts the answer back. |
| `react/backend/tests/test_meet_assistant.py` (new) | 42 tests. |

**Also needed on TI One Voice when the feature is switched on:**

- `ONEVOICE_AI_VISION=true` on the node, if the gateway serves a vision
  model (CAP-2).
- Check that `DEFAULT_AI` is `onevoice-ai`, its default. This was not
  verified on the live node.

## 10. Settings and how to switch it on

**Meet** (`.env`; see `.env.example`):

| Setting | Meaning |
|---|---|
| `ASSISTANT_ENABLED` | The switch. False: no Invite button and invites refused. A change needs a meeting-api restart, which also ends a running assistant: its delegation lives in memory only. |
| `ASSISTANT_PILOT_OWNER_SUBS` | Limit to some hosts; `[]` means all. |
| `ASSISTANT_WAKE_NAME`, `ASSISTANT_DISPLAY_NAME` | "Chatbot" and "Chatbot (AI assistant)". |
| `ASSISTANT_TTS_ENGINE`, `ASSISTANT_TTS_VOICE` | kokoro, am_michael (ANS-5). |
| `ASSISTANT_CORRECTION_ENABLED`, `ASSISTANT_LLM_*` | Self-correction model; empty means the Meet++ `LLM_*`. It must be on `ASSISTANT_LOCAL_AI_HOSTS`. |
| `ASSISTANT_MAX_HOURS`, `ASSISTANT_TIMEZONE` | 12, Europe/Brussels. |
| `ASSISTANT_STT_LANGUAGE` (meetpp-agent) | en. |
| `ASSISTANT_LIVE_TEXT` (meetpp-agent) | 1: live text and the orb's state over the data channel; 0: neither (the orb stays idle). |
| `ONEVOICE_API_URL` | https://one.witysk.org |

It also needs Meet++'s agent and speech service (`MEETPP_INTERNAL_SECRET`,
`MEETPP_SPEECH_URL`).

**Order to switch it on.** None of these steps has been done.

1. Merge and deploy the TI One Voice branch with `MEET_ASSISTANT_ENABLED=false`.
2. Deploy `sso-bootstrap.html`.
3. Deploy Meet with `ASSISTANT_ENABLED=false`.
4. Check `https://meet.witysk.org/api/v1/assistant/jwks.json`.
5. Turn TI One Voice on, then Meet with a pilot host list.

Following the turn notes: do not restart egress (the TITV stream), and
keep in mind turn's 2 vCPUs.

## 11. Tests, and what was not tested

**Automated, all passing on 30 December 2026:**

- **meeting-api:** 276 existing tests and 19 new ones (`tests/test_assistant.py`), 295 in all.
  - Room token and sender; paging over 1,005 rows; the 18-hour grace.
  - Sign-in rule and the switch; invite, status, Q-3 and the signed request.
  - Bad tokens refused; remove permissions; inviter leaving.
  - DPoP proofs; streamed answer with cards and speech events.
  - Signed card links with HTML neutralised; agent HMAC.
  - Correction rules and the download; local-only model hosts.
  - End purge, and End without the assistant; card parsing.
- **meetpp-agent:** 133 existing tests and 26 new ones, 159 in all; the slow tests are left out.
  - Wake name, echo guard and chunking (including the fix that speaks the
    first sentence first when several arrive at once).
  - The ANS-6 script cuts exactly as the agent does.
  - Barge-in drops everything; short noise does not interrupt.
  - Follow-up and cross-talk; "Yes?"; the answer flow; correction support.
- **Frontend:** typecheck, build, 123 existing tests and 7 new ones.
  - Transcript line with the "corrected" mark; answer cards opening in a new
    tab; interrupted answer.
  - Room metadata state; notice acknowledgement; End dialog.
- **TI One Voice branch:** 42 new tests and 228 existing ones in the
  affected areas (auth, DPoP, SSO tokens, CDC tables, AI provider, case-file
  assistant).
  - Request verification and every refusal; the token is never a session.
  - Key binding; route allow-list; revoke; parent-session revoke.
  - Switch off; replay; cap; voice bridge and memory skipped; hosted
    provider refused.
  - `tests/test_ai_background_db_sessions.py` fails to collect on main as
    well (circular import), so it is not this change.

**Not tested:**

- No meeting was run with the assistant, because nothing is deployed and
  the TI One Voice side is not live. Untested as a result:
  - the SSO iframe handoff in a real browser;
  - the agent in a LiveKit room;
  - live barge-in timing, the echo of a loudspeaker, and question-to-speech
    latency;
  - A-1..A-19 end to end.
- TRA-5 accuracy against voice mode; A-14 with a scripted conversation.
- A-15 with cloud connections blocked. The code paths are local by design
  and guarded, but this was not run.
- Load: Kokoro and Whisper together on the Mac Studio. §14 warns that
  Kokoro on the CPU slowed recognition. The measurement in section 6 ran
  while the machine was busy, but recognition was not timed at the same
  time.
- Qwen3-TTS (not available in `meetpp-speech`).

## 12. Files

**Meet.**

- **meeting-api, new:** `app/assistant/`.
  - `service.py`: sessions, invite, stop, purge.
  - `routes.py`: public, file and internal endpoints.
  - `ask.py`: answers.
  - `correction.py`.
  - `onevoice.py` and `delegation.py`: delegated calls; `dpop.py`;
    `request_key.py`.
  - `cards.py`, `files.py`, `transcript.py`, `notify.py`, `agent.py`,
    `localonly.py`.
- **meeting-api, changed:**
  - `routes/chat.py`: room-token chat, paging, sync, transcript download.
  - `models.py` and `db.py`: chat `kind`, `meta` and `updated_at`;
    `assistant_sessions`.
  - `config.py`, `main.py`, `webhooks.py`, `routes/meetings.py`,
    `livekit_client.py`.
- **meetpp-agent, new:**
  - `agent/assistant/session.py`, `speech.py`, `wake.py`;
  - `scripts/ans6_voice_samples.py`.
- **meetpp-agent, changed:** `main.py` (`/assistant/sessions` endpoints),
  `tier2.py`, `config.py`.
- **Frontend, new:**
  - `lib/assistant.ts`;
  - `components/assistant/AssistantBar.tsx`, `AssistantRows.tsx`,
    `AssistantDialogs.tsx`.
- **Frontend, changed:**
  - `ChatPanel.tsx`, `Room.tsx` (dot, notice, End dialog), `Lobby.tsx`
    (notice), `ParticipantsPanel.tsx` (AI badge);
  - `lib/api.ts`, `lib/auth.ts` (delegate message);
  - `public/locales/en.json`.
- **Other:**
  - `one-witysk-integration/sso-bootstrap.html`;
  - `.env.example`, `docker-compose.yml`;
  - `docs/ai-assistant-voice-samples/`.
