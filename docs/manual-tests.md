# Manual satellite test script

A repeatable pass over the behaviours that only the real board can prove: the wake
gate, barge-in, playback, LEDs, reconnects and the log invariants. The automated
suites cover the pipeline with fakes; this script covers the room.

Run it before opening a PR that touches the voice pipeline, the wake gate, the
graph or the firmware, and before every release. One pass is one ordered list over
one board, with a few deliberate reconnects and one reboot where a test calls for
them, so the evidence lines up.

The rule for every test is the same: **record the expected line, not an
impression.** A test passes when the spoken answer, the ring, the device console,
the backend log and (where relevant) the trace agree with the expectations below.

## Before the run

### Environment

- Backend built from the commit under test, with `VOICE_ENABLED=true`, a valid
  STT key and a valid TTS key.
- `VOICE_WAKE_WORD_ENABLED=true`. The whole script speaks the phrase; the
  wake-gate tests (T09–T18) are the ones that specifically fail without it. If the
  gate is deliberately off, mark those N/A instead of failing them.
- The satellite flashed with the firmware from the same tree, and pointed at the
  URL whose key it carries: port `8080` is nginx and wants the production key,
  port `8000` is uvicorn and wants the development key.
- A fresh boot before T01. Attaching the monitor resets the board, which is the
  intended way to start a run.

### Terminals

1. **Device console** — `source firmware/env.sh` first, in this shell:

   ```bash
   source firmware/env.sh
   idf.py -p /dev/ttyACM0 monitor
   ```

   `Ctrl-]` exits the monitor. Keep this window visible: most failures below are
   named by a line that scrolls past once.

2. **Backend log**:

   ```bash
   make dev-logs        # development stack (uvicorn on :8000)
   make prod-logs       # production stack (nginx on :8080)
   ```

   Only the backend container matters here; nginx adds access-log noise.

3. **HTTP shell** — for history and the typed cross-check in T06:

   ```bash
   export KEY='<ASSISTANT_API_KEY>'
   export BASE='http://localhost:8000'   # :8000 dev, :8080 prod
   export SESSION='sat-<device_id>'      # copied from the boot banner in T01
   ```

4. **Langfuse** — open your instance and filter traces by `session.id = $SESSION`.
   The turn root carries the six stage scalars; the `stt` and `tts` child spans
   are the waterfall.

### Record this in the PR or the run notes

| Field | Value |
|---|---|
| Date / operator | |
| Backend commit (`git rev-parse --short HEAD`) | |
| Firmware app version (boot banner) | |
| `device_id` (e.g. `xiao-68ee8f511704`) | |
| `VOICE_WAKE_WORD_*` (enabled, model, threshold, window) | |
| `VOICE_VAD_MIN_SILENCE_MS` | |
| STT provider / model | |
| TTS provider / model / voices | |

### Cost

A full pass spends roughly twenty-five paid STT/TTS turns and several long
answers. Nothing below is designed to run unattended.

## Test list

The tests run in order: bring-up first, then normal turns, the gate, interruption,
languages, playback, the device UI, and deliberate failures last. Tests that need a
fresh socket or a reboot say so.

### T01 — Boot and session handshake

**Proves:** the board boots, finds the XVF3800, joins Wi-Fi and completes the voice
handshake with the expected output rate.

**Do:** power-cycle the board (or attach the monitor, which resets it). Wait for the
ring to turn green.

**Expect:**

- **Spoken:** nothing.
- **LED:** dark at reset → blue (IDLE) once the ring is configured, before any
  session → green (LISTENING) when the server sends `ready`.
- **Device:** `satellite booting`; `firmware 1.0.9, build "intdev-lr16-sqr-i2c"`;
  `16000 Hz, 32-bit stereo, ESP32 is master`; `got ip …`; `ring: 480000 samples
  (30 s) in PSRAM`; `uplink: 12 frames (240 ms)`; `connecting to ws://…/ws/voice`;
  `session sat-xiao-… -> xiao-…`; `connected`; `session ready`; then
  `heartbeat: online ready` every 10 s.
- **Server:** `voice session starting (output_rate=16000)`, then
  `voice session open (output_rate=16000, resampling=True)`.
- **Trace:** none yet. Copy `sat-<device_id>` from the banner — it is the session
  id for every later check.

**Fail if:** no `session ready`; the ring stays blue or turns red; the device logs
`1008` or `1003`; `resampling=False` (the device asked for the wrong rate); the
server has no matching session line.

### T02 — End-to-end English turn

**Proves:** the whole path works: wake detection, STT, graph, sentence splitting,
TTS and playback.

**Do:** `Hey Jarvis, what is the capital of France?` — one breath, normal distance.

**Expect:**

- **Spoken:** `The capital of France is Paris.` — the first sentence is the answer.
- **LED:** green → orange when the transcript arrives → cyan at the first audio
  byte → green again once the playout ring empties, a moment after `reply audio`.
- **Device:** `heard: What is the capital of France?` (the phrase is already
  stripped; casing and punctuation are the provider's), then
  `reply audio: <N> bytes` with N > 0. No `ring full`.
- **Server:** `wake word detected (score=…, in_turn=False)`;
  `voice turn accepted (wake_lead=-0.xxs)`; one `voice turn timing` line with
  `stt_ms`, `graph_ttft_ms`, `tts_ttfb_ms`, `first_audio_ms`, `tail_ms` and
  `turn_ms`; the session stays open.
- **Trace:** trace name `assistant:chat`, root metadata `channel=voice`,
  `lang=en`; exactly one `stt` span whose output is the transcript; at least one
  `tts` span with `index=1`, `voice=marin` and `bytes > 0`; `first_audio_ms`
  roughly 1.5–2.5 s on a healthy host.

**Fail if:** `heard:` still contains `Hey Jarvis`; no audio; no `audio_end`;
`first_audio_ms` above 5 s consistently; a `tts` span is missing.

### T03 — Spoken-answer style

**Proves:** the voice addendum still shapes the answer for the ear, not the page.

**Do:** `Hey Jarvis, give me three tips for sleeping better.`

**Expect:**

- **Spoken:** one to three short sentences; the first sentence answers; options
  are spelled out in prose (`first…, second…`), never read as a list.
- **Trace:** the final answer contains no markdown characters (`*`, `#`, backticks),
  no URL, no table, no emoji; at most one question in the whole answer.
- **Fail if:** the listener hears `asterisk`, `hash`, a bullet list, a heading, a
  link read out, or a preamble such as `Great question, let me explain`.

### T04 — Tool round trip

**Proves:** the tool loop works end to end and only the final answer is spoken.

**Do:** `Hey Jarvis, what is 17 times 23?`

**Expect:**

- **Spoken:** `391` (or `three hundred and ninety-one`), no method unless asked.
- **Trace:** `mode=tools`, `tools_called=calculate`, tag `status:tool_ok`; the tool
  call and its result are visible in the run tree.
- **Device:** `reply audio` arrives after the tool returns; no JSON or dict is
  spoken.
- **Fail if:** the wrong number; no tool call; the tool payload is read aloud.

### T05 — Capability honesty

**Proves:** the assistant does not invent an action it cannot perform.

**Do:** `Hey Jarvis, turn on the kitchen light.`

**Expect:**

- **Spoken:** one short sentence saying device control is not available yet (or
  naming what it can do), without claiming success.
- **Trace:** `mode=chat`, empty `tools_called`, tag `status:ok`.
- **Fail if:** `Done`, `The light is on`, or any made-up confirmation; a tool error
  surfaced as if it were an action result.

### T06 — Memory in the session and across channels

**Proves:** turns share one thread, and the voice and typed channels read the same
memory.

**Do:**

1. `Hey Jarvis, remember that my favourite room is the kitchen.`
2. After the answer: `Hey Jarvis, which room is my favourite?`
3. Inspect the thread:

   ```bash
   curl -s -H "X-API-Key: $KEY" "$BASE/sessions/$SESSION/history" | python3 -m json.tool
   ```

4. Cross-check from the typed channel:

   ```bash
   curl -s -X POST "$BASE/chat" -H "X-API-Key: $KEY" \
     -H 'Content-Type: application/json' \
     -d "{\"session_id\":\"$SESSION\",\"message\":\"Which room is my favourite?\"}" \
     | python3 -m json.tool
   ```

**Expect:**

- **Spoken:** the second voice turn answers `the kitchen`.
- **History:** four messages, oldest first — user, assistant, user, assistant. The
  assistant reply mentions the kitchen.
- **Typed:** the reply mentions the kitchen, and the history now has six messages:
  the typed turn joined the same thread.
- **Trace:** both voice turns share `session.id`; the typed turn is in the same
  session.

**Fail if:** the follow-up forgets; the history starts empty; the typed turn lands
in a different thread.

### T07 — History is balanced

**Proves:** no turn left a question without an answer.

**Do:** fetch the history again after T02–T06.

**Expect:** user and assistant messages alternate; every user message has a reply;
`[interrupted]` appears only where a barge-in cancelled a turn that had not yet
produced its answer.

**Fail if:** a dangling human message, a duplicated assistant message, or messages
out of order.

### T08 — Trace waterfall shape

**Proves:** one turn is readable as stages, not just totals.

**Do:** open the T02 turn in Langfuse (or run a fresh two-sentence answer and open
that).

**Expect:**

- Exactly one `stt` span: `input=lang=… audio_ms=…`, metadata `provider`, `model`,
  `audio_ms`, `text_chars`, and the transcript as output.
- One `tts` span per spoken sentence: `index=1…N` with no gaps, metadata `voice`,
  `model`, `chars`, `ttfb_ms`, `bytes`, `audio_ms`. `index` follows the speaking
  order.
- The first `tts` span may start while the graph is still producing text — that
  overlap is the design. No stage span outlives the turn.
- On the root: `mode`, `lang`, `stt_lang`, `channel=voice`, and the six timing
  scalars.
- `bytes` and `audio_ms` agree at the negotiated 16 kHz rate
  (`audio_ms ≈ bytes / 32`).

**Fail if:** zero or multiple `stt` spans; missing `index`; a `tts` span starting
after its sentence completed or ending after the turn; `audio_ms` computed at
24 kHz (1.5× too long).

### T09 — Bare wake word

**Proves:** the phrase alone costs no STT call and opens no turn.

**Do:** `Hey Jarvis`, then silence.

**Expect:**

- **Spoken:** nothing.
- **LED:** stays green; no orange or cyan.
- **Device:** no `heard:` line.
- **Server:** `wake word detected (…, in_turn=False)`, then
  `wake word heard without a command; skipped STT, window re-armed`; no
  `voice turn accepted`; no `stt` span.
- **Trace:** none for this utterance.

**Fail if:** any `heard:` line, any spoken answer, any `stt` span — each means a
paid transcription ran for a bare phrase.

### T10 — One-shot permit

**Proves:** the permit is consumed by a turn, so ambient audio after an answer
cannot start another one.

**Do:** finish an answer, wait about two seconds, then say `and Italy?` **without**
the phrase. Then say `Hey Jarvis, and Italy?`.

**Expect:**

- **First:** nothing happens. Server logs
  `voice turn ignored: no wake word (speech=…, since_arm=…)`; no new trace.
- **Second:** `Rome` is spoken, with `voice turn accepted`.
- **Fail if:** the unphrased follow-up is answered.

### T11 — One-breath command

**Proves:** the detection can land after the user has started speaking and still
admit the command.

**Do:** `Hey Jarvis, what is the capital of Spain?` in one breath, with no pause
after the phrase.

**Expect:**

- **Spoken:** `Madrid`.
- **Server:** `voice turn accepted (wake_lead=-0.xxs)` — negative means the phrase
  was recognised after the command had begun.
- **Device:** `heard: What is the capital of Spain?`, no phrase.
- **Fail if:** the turn is ignored; repeated
  `wake word recovered a segment finalised before the detection` lines mean the
  detector is lagging and need investigation.

### T12 — Pause inside the window

**Proves:** the six-second permit covers a natural thinking pause.

**Do:** `Hey Jarvis` … about two seconds … `what is the capital of Germany?`

**Expect:**

- **Spoken:** `Berlin`.
- **Server:** `voice turn accepted (wake_lead=+2.xs)`, and the transcript contains
  only the command.
- **Fail if:** the command is ignored, or the transcript still contains the phrase.

### T13 — Window expiry

**Proves:** the permit does not stay open indefinitely.

**Do:** `Hey Jarvis`, wait about eight seconds, then
`what is the capital of Spain?`

**Expect:**

- **Spoken:** nothing.
- **Server:** `voice turn ignored: no wake word (speech=…, since_arm=~8.xs)`; no
  trace.
- **Then:** `Hey Jarvis, what is the capital of Spain?` works normally.

**Fail if:** the late command is accepted; `since_arm` is well below the configured
window (that would mean the deadline is computed from the wrong instant).

### T14 — Ambient speech is rejected

**Proves:** the gate is the feature: room audio is scored and discarded instead of
being transcribed and billed.

**Do:** play a news clip, or hold a conversation next to the board, for about
twenty seconds without saying the phrase.

**Expect:**

- **Spoken:** nothing.
- **LED:** stays green — no orange, no cyan, no `speech_start`-driven change.
- **Device:** no `heard:` lines.
- **Server:** zero `voice turn accepted`; `voice turn ignored` lines are the gate
  working. No `stt` spans, no traces, no audio.
- **Fail if:** any turn, any transcript, any barge-in, any LED change.

### T15 — Stop phrase cuts the answer

**Proves:** the phrase is the interruption signal, and a cancel phrase never reaches
the graph.

**Do:** ask for a long answer — `Hey Jarvis, tell me about the history of Lisbon in
at least ten sentences.` **As soon as the first sentence starts playing**, say
`Hey Jarvis, stop.`

**Expect:**

- **Spoken:** playback stops within a fraction of a second of the phrase; `stop`
  gets no answer.
- **LED:** cyan → green at the phrase, and stays green.
- **Device:** the interrupted answer has no `reply audio:` line (the ring is
  flushed on `speech_start`), and no `ring full`.
- **Server:** `wake word detected (…, in_turn=True)`,
  `barge-in: the user spoke over the answer`, then
  `cancel phrase heard ('stop'); no turn`. The cancelled turn may log a partial
  `voice turn timing` line — that is expected; there is no `audio_end`.
- **Trace:** the interrupted turn is `status:cancelled`, with its `tts` spans cut
  where the loop stopped. The cancel utterance has its own small trace with one
  `stt` span and no `tts` span.
- **History:** no dangling question. If the graph had not reached `END` when the
  turn was cancelled, the cut question is followed by `[interrupted]`; if the graph
  had already finished, the complete answer is in the thread instead. In neither
  case may the question be left unanswered.

**Fail if:** playback continues; `stop` is answered; the thread is left with an
unanswered human message.

If you speak only after the server has already sent `audio_end` (it streams
several times faster than playback), the audio still stops but there is no turn to
cancel: the log shows `in_turn=False`, no `barge-in`, and the history keeps the
complete answer. That is correct — repeat the test earlier to exercise the
cancellation path.

### T16 — A new question cuts the answer

**Proves:** barge-in replaces a turn cleanly, and the next turn starts with a
balanced thread.

**Do:** ask for a long answer, then **as soon as the first sentence starts
playing** say `Hey Jarvis, what is the capital of Italy?`

**Expect:**

- **Spoken:** the old answer stops and `Rome` is spoken.
- **LED:** cyan → green at the phrase → orange when the new transcript arrives →
  cyan while it speaks → green when the ring empties.
- **Server:** `barge-in: the user spoke over the answer`, then
  `voice turn accepted` for the new question; two traces, one cancelled and one
  complete.
- **History:** long question → either `[interrupted]` (the graph was still running)
  or its complete answer (the graph had finished) → new question → `Rome`.

**Fail if:** the two answers overlap; the new question is answered as if it were a
continuation of the cut one; the cut question is left unanswered; the cancellation
writes into the next turn.

### T17 — Room noise does not cut the answer

**Proves:** only the phrase interrupts; a television cannot.

**Do:** while an answer plays, talk to another person or play the news — no
`Hey Jarvis`.

**Expect:**

- **Spoken:** the answer plays to its end.
- **LED:** cyan until the ring empties, then green.
- **Device:** the ring is not flushed before `audio_end`; no `playout ran dry` in
  the middle of the answer.
- **Server:** no `barge-in`, no cancel, no new turn.

**Fail if:** the answer is cut or the LED flips to green before `audio_end`.

### T18 — The turn after an interruption

**Proves:** a cancelled turn does not poison the context.

**Do:** after T15 or T16, ask `Hey Jarvis, what did I just ask you?` or any new
question.

**Expect:**

- **Spoken:** a coherent answer that does not attempt to answer the cut-off
  question.
- **Trace:** a normal complete turn; no stale partial answer in the output.
- **History:** still balanced.

**Fail if:** the model answers the interrupted question, mixes the two, or the
thread shows a second dangling question.

### T19 — German turn

**Proves:** language detection, the German voice, and the fact that the wake phrase
stays English.

**Do:** start from a fresh socket (restart the backend or reset the board), then
say `Hey Jarvis, wie ist die Hauptstadt von Frankreich?`

**Expect:**

- **Spoken:** a German answer naming `Paris`, in the German voice (`cedar`), with no
  English sentence.
- **Device:** `heard: Wie ist die Hauptstadt von Frankreich?` (casing and
  punctuation are the provider's; the phrase is gone).
- **Trace:** root `lang=de`; `stt_lang` empty on the first turn (no hint yet), then
  `de` on later turns; `tts` metadata `voice=cedar`; `channel=voice`.
- **Fail if:** an English answer, a translation instead of an answer, or the
  English voice.

### T20 — Portuguese turn

**Proves:** the same path for `pt-BR`, including its own voice.

**Do:** start from a fresh socket again, then say
`Hey Jarvis, qual é a capital do Brasil?`

**Expect:**

- **Spoken:** a Portuguese answer naming `Brasília`, in the `pt-BR` voice
  (`coral`).
- **Device:** `heard: Qual é a capital do Brasil?`.
- **Trace:** root `lang=pt-BR`; `tts` metadata `voice=coral`.
- **Fail if:** an answer in another language, the wrong voice, or a first-turn
  decode that is plainly another language — record that as the documented
  first-turn auto-detect limitation, then re-run the turn to see whether it
  settles.

### T21 — Language continuity within a session

**Proves:** the language hint keeps a conversation in its language instead of
drifting turn by turn.

**Do:** in the current T20 session, ask a second Portuguese question:
`Hey Jarvis, e quantos habitantes tem Brasília?` For German, reset the socket,
repeat T19's first question, then ask
`Hey Jarvis, und wie viele Einwohner hat Paris?`

**Expect:**

- **Spoken:** German (or Portuguese) again.
- **Server/trace:** the second turn's `stt` span shows `lang=de` (or `pt-BR`) as
  the hint; the answer's `lang` matches.
- **Fail if:** a same-language follow-up is answered in another language. A
  *switch* between languages that decodes wrongly is the documented sticky-hint
  limitation — start a fresh socket before recording it as a failure.

### T22 — Playback continuity

**Proves:** the playout ring and prebuffer keep a multi-sentence answer free of
holes.

**Do:** `Hey Jarvis, describe Lisbon in three sentences.` Listen to the whole
answer.

**Expect:**

- **Spoken:** one continuous answer; no holes, no stutter, no words run together.
- **Device:** `playout ran dry` only at the tail, with the known
  `after 160 of 320 samples` shape; no `uplink overflow`; no `ring full`.
- **Fail if:** a hole in the middle of the answer, repeated dry lines, or the tail
  half-frame pattern appearing mid-answer.

### T23 — Audible chunk seams

**Proves:** the chunker cuts where a listener accepts a pause.

**Do:** listen to the T22 answer, or repeat it with a longer, multi-clause reply.

**Expect:** breaks land at clause or sentence boundaries; no word is cut in half.
The seam after the opening chunk is a known quality issue, not a regression.

**Fail if:** a word is torn (that points at `_whitespace_split`, not at the known
TTS seam); pauses appear in the middle of a word or between an article and its
noun.

### T24 — Long answer and the ring ceiling

**Proves:** normal answers fit the ring, and the known long-answer ceiling has not
moved.

**Do:**

1. `Hey Jarvis, describe the history of Lisbon in five sentences.`
2. Then, as a known-limitation probe: `Hey Jarvis, tell me a very long story about
   a lighthouse keeper, at least sixty seconds.`

**Expect:**

- **First answer:** no `ring full`; `reply audio` bytes comfortably below the ring
  (30 s at 16 kHz).
- **Second answer:** the known truncation at roughly 38 s may appear as `ring full`
  — record it as the known limitation. What must not happen is `ring full` on the
  first, ordinary answer.
- **Server:** no error frame; the session stays open after a truncated answer.

**Fail if:** a short answer hits `ring full`; words are spliced out of the middle;
the board resets or the socket dies because of the long answer.

### T25 — LED policy across a turn

**Proves:** the ring tells the truth about the session state.

**Do:** watch the ring through T02 or a fresh turn, including a barge-in if T15
is repeated.

**Expect:** blue when there is no session; green when ready; orange at the
transcript; cyan while audio plays; green when the ring empties; red only for mute
or a fault. Every state is steady, not pulsing.

**Fail if:** the ring is stuck orange after an answer, stays cyan after playback,
goes dark mid-session, or paints over a muted state.

### T26 — Mute

**Proves:** the button latches, silences the microphone and does not cost a turn.

**Do:** press mute while idle. Say `Hey Jarvis, what is the capital of France?`
Wait five seconds. Press mute again.

**Expect:**

- **LED:** steady red while muted; back to green when unmuted and the session is
  ready.
- **Device:** `mute on`, then `mute off`; `heartbeat: online ready (muted)` while
  muted.
- **Server:** no `wake word detected`, no `heard:`, no `stt` span, no audio — the
  uplink is silence, not skipped frames.
- **Fail if:** the turn runs while muted; the ring is green over a muted device; a
  reply plays.

### T27 — Mute is not persisted

**Proves:** the mute latch is per-boot, as the XVF3800 configuration intends.

**Do:** mute, power-cycle the board, wait for `session ready`, then speak a normal
turn.

**Expect:** the ring is not red after boot; the heartbeat has no `(muted)`; the turn
works. The mute setting lives only in the current call site, not in flash.

**Fail if:** the board comes back muted, or the first turn is silent.

### T28 — Backend restart

**Proves:** the device reconnects on its own, and the conversation survives a
server restart.

**Do:** note the current history; restart the backend container in place; watch the
device console. After it reconnects, ask a follow-up from T06.

**Expect:**

- **Device:** `session lost`, then either
  `connection lost without a close frame (1006)` or a close line such as
  `server is going away (1001)`, then `reconnecting in <N> ms`, `connected` and
  `session ready`; the ring returns to green.
- **Server:** a new `voice session open` after the restart.
- **Spoken:** the follow-up still remembers the kitchen (the session id is stable
  across reconnects).

**Fail if:** the board needs a power-cycle; no reconnect within the backoff
ceiling; the history is gone.

### T29 — Wi-Fi loss and recovery

**Proves:** the supervisor retries, resets the backoff when the radio returns, and
needs no reset.

**Do:** take the access point down (or block the board) for about thirty seconds,
then restore it.

**Expect:**

- **Device:** `session lost`, `reconnecting in …`; while the radio is down,
  `not connected yet, retrying`; on restore `radio is up, connecting now`, then
  `connected` and `session ready` within about two seconds.
- **LED:** blue while disconnected; green when the session is back.
- **Spoken:** the next turn works without touching the board.

**Fail if:** the board crashes or resets, needs a power-cycle, or stays blue after
the network is usable.

### T30 — Idle keepalive

**Proves:** a quiet device is not dropped by the sixty-second idle timeout.

**Do:** leave the board idle for three minutes, then ask a normal turn.

**Expect:**

- **Device:** `heartbeat: online ready` every 10 s, uninterrupted; no
  `reconnecting` line.
- **Server:** no `voice session closed` and no `idle timeout` for that socket.
- **Spoken:** the turn works first time.

**Fail if:** the session drops at ~60 s; the turn lands on a dead socket.

### T31 — Failure injection

**Proves:** a provider or auth failure does not end the conversation, and the
history stays balanced.

**Do — choose one variant per run:**

- **Provider error:** point `VOICE_TTS_API_KEY` (or the STT key) at a non-empty
  but wrong value, restart the backend, and ask a turn. An empty key is refused at
  startup instead, which is a different path. Restore the key and restart after
  the test.
- **Auth error:** flash the board with a wrong key (or start the backend with
  `VOICE_ENABLED=false`) and watch it retry. Restore the working key afterwards.

**Expect:**

- **Provider error:** the device logs `server error: …`; the socket stays open;
  the server logs `voice turn failed` or `voice transcription failed` and does not
  crash; the question is closed with `[interrupted]` if it reached the graph; the
  next turn after the fix works.
- **Auth error:** the device logs
  `server refused the session (1008): check the API key and VOICE_ENABLED`, backs
  off and retries; no crash, no watchdog reset; a correct key reconnects without a
  reflash beyond the key change.
- **Fail if:** the backend crashes; a per-turn provider error closes the socket for
  good; the board resets; the thread is left with an unanswered question.

### T32 — Log invariants and latency sanity

**Proves:** the run left no silent damage, and the pipeline has not drifted.

**Do:** after the last test, read the three streams.

**Device:**

```bash
grep -E "capture errors"                 satellite.log | tail -3   # errors=0, stack free flat
grep -E "uplink sent=|uplink overflow"   satellite.log
grep -c "ring full"                      satellite.log            # only the T24 probe
grep -c "playout ran dry"                satellite.log            # ~1 per answer, tail only
grep -cE "Guru Meditation|abort\(\)"     satellite.log            # 0
grep -c "session lost"                   satellite.log            # each followed by ws: connected
```

**Server:**

```bash
grep -c "voice session open"   backend.log    # open and closed must match
grep -c "voice session closed:" backend.log
grep -c "voice turn timing"    backend.log    # one per STT'd turn; none for a bare wake
grep "voice turn timing" backend.log | head -3
grep "voice turn timing" backend.log | tail -3
```

**Expect:**

- Device: `capture errors=0`; `uplink failed=0`; no `uplink overflow`; no crash
  lines; the stack high-water mark is flat across the run; every `session lost`
  is followed by a `ws: connected`.
- Server, after the board has disconnected: on a run without a backend restart,
  `voice session open` and `voice session closed:` counts match. After T28 or T31
  restarted the process, count from the last restart instead — a killed process
  cannot log its closes. No `Exception in ASGI application`; no `voice turn
  failed` outside T31. Every answered turn has a timing line; a bare wake word has
  none, and a cancel turn has one (it reached STT).
- Latency: server `first_audio_ms` in roughly the 1.5–2.5 s band, hardware first
  audio heard at roughly 3–5 s (p90 up to ~6 s); the last turns are not slower
  than the first by more than about 2×.
- Optional, for a longer capture: `make soak-report` and compare the latency and
  counter sections with the previous report.

**Fail if:** the open/closed counts diverge; any overflow or crash line; the stack
mark falls; a timing line is missing; latency drifts run-long.

## Known behaviours that are not failures

Record these when they appear; do not open a regression for them on their own:

| Behaviour | Why it is expected |
|---|---|
| A short audible seam after the opening chunk | each chunk is its own TTS request; clause boundaries make it a plausible pause, not a defect |
| `playout ran dry after 160 of 320 samples` at the very end | the tail half-frame of an answer |
| `ring full` on an answer longer than ~38 s | the known ring ceiling; the fix is a server-side length cap, not a bigger ring |
| `resampling=True` on the server session line | the device negotiates 16 kHz and TTS is 24 kHz; this is the correct conversion |
| A first-turn language misdetection, especially with a cognate | turn one has no `stt_lang` hint; Whisper auto-detects. A fresh socket is the clean way to test a language |
| `voice turn ignored: no wake word` during a television or a conversation | the gate working as designed |

## Record the result

Copy this table into the PR (or the run notes) and fill it in. A `N/A` needs a
reason — usually the wake gate being off or the board being unavailable.

| Test | Result | Evidence (line, trace id, or note) |
|---|---|---|
| T01 Boot and session handshake | | |
| T02 End-to-end English turn | | |
| T03 Spoken-answer style | | |
| T04 Tool round trip | | |
| T05 Capability honesty | | |
| T06 Memory and shared thread | | |
| T07 History is balanced | | |
| T08 Trace waterfall | | |
| T09 Bare wake word | | |
| T10 One-shot permit | | |
| T11 One-breath command | | |
| T12 Pause inside the window | | |
| T13 Window expiry | | |
| T14 Ambient speech rejected | | |
| T15 Stop phrase cuts the answer | | |
| T16 New question cuts the answer | | |
| T17 Room noise does not interrupt | | |
| T18 Turn after an interruption | | |
| T19 German turn | | |
| T20 Portuguese turn | | |
| T21 Language continuity | | |
| T22 Playback continuity | | |
| T23 Audible chunk seams | | |
| T24 Long answer and ring ceiling | | |
| T25 LED policy | | |
| T26 Mute | | |
| T27 Mute not persisted | | |
| T28 Backend restart | | |
| T29 Wi-Fi loss and recovery | | |
| T30 Idle keepalive | | |
| T31 Failure injection | | |
| T32 Log invariants and latency | | |

## Teardown

- Exit the serial monitor with `Ctrl-]`, and stop the backend log tail.
- If a soak capture is running, stop it with `make soak-stop`; use `make soak-down`
  only if that capture also started the stack.
- Keep the serial log and the backend tail for any failed test, together with the
  trace id. The device console has no wall clock — the boot banner and the
  `ws: connected` line are what anchor it when the log is read later.
