# Soak analysis

A soak is the only test that sees a real room: a satellite streaming for days, a television talking
over it, a Wi-Fi link that drops and a user who does not know they are being measured. It is also the
easiest test to misread, because the raw material is three logs with three clocks, three formats and
one housekeeping line per second.

This page is the procedure and the dictionary. The tool is
[`backend/scripts/soak_report.py`](../backend/scripts/soak_report.py); the numbers it produces for the
wake-word milestone are in [`voice.md`](voice.md#what-was-measured-and-what-was-not).

Looking for one specific thing? [§9](#9-worked-examples) has copy-paste recipes with real output:
a whole soak to a verdict, `ALLOW_FIRMWARE_CHANGE=1`, `make soak-forced-close`, `FORCED_CLOSE_AT`,
reporting an older or still-running capture, and how to read a passing run.

## Start to finish

One soak, from an idle machine to a report. Every command below is copy-pasteable; the outputs are
from a real run on this deployment.

**1. Attach the board and check it is visible.** The collector finds the device by its stable
`by-id` name, not by `ttyACM0`, which renumbers.

```bash
ls -l /dev/serial/by-id/
# usb-Espressif_USB_JTAG_serial_debug_unit_68:EE:8F:51:17:04-if00 -> ../../ttyACM0
```

**2. Check everything before spending three minutes on a build.** Optional — `soak-up` runs it anyway —
but useful when you have just plugged something in.

```bash
make soak-preflight
# preflight: ok (run 20261113T091500Z, plan written to /home/mini/wake-soak/20261113T091500Z/plan)
```

If it fails it names the failing check — dev stack up, `.env.prod` missing, a capture or collector
already running, no board attached, port unreadable, or port held by a leftover monitor — and stops
before the build.

**3. Start the soak.** This builds this tree's backend, starts the prod stack on `:8080` and begins
collecting all three streams. The board resets when the monitor attaches — that is expected, and its
boot banner is where the firmware version comes from.

```bash
APP_VERSION=0.4.0 make soak-up
# ...  (more setup output)
# META written to /home/mini/wake-soak/20261113T091500Z/META
#   backend: collecting into /home/mini/wake-soak/20261113T091500Z/backend.log (pgid 49129)
#   frontend: collecting into /home/mini/wake-soak/20261113T091500Z/frontend.log (pgid 49194)
#   satellite: collecting /dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_68:EE:8F:51:17:04-if00
#              into /home/mini/wake-soak/20261113T091500Z/satellite-soak.log (pgid 49239)
#   satellite: booted and connected
#
# soak running. Stop the capture with 'make soak-stop', or stop everything
# this target started — capture and stack — with 'make soak-down'.
```

`satellite: booted and connected` is the proof line: it means the board's boot banner and the first
`ws: connected` both arrived. Without it the run is not a soak.

**4. Confirm it is live.** Three streams, three lines; `collecting` with a log age in seconds is what
you want to see.

```bash
make soak-status
# run      : 20261113T091500Z (/home/mini/wake-soak/20261113T091500Z)
#   backend: collecting (pgid 49129, container af1ef694064e)
#   frontend: collecting (pgid 49194, container 3c61a3beaca1)
#   satellite: collecting (pgid 49239, log 1s ago)
```

**5. Use it, and label what you say.** This is the part that produces evidence: 10 real wakes and 10
near misses, with the clock time of each (see [§8](#8-soak-2-wants-labelled-utterances)). Leave it
running for hours or days — it needs no supervision. To watch the gate work:

```bash
cd ~/wake-soak/20261113T091500Z
tail -f backend.log | grep -E "wake word|turn (accepted|ignored)|session (open|closed)"
```

**6. Force one clean close, then stop it.** nginx writes its access line when a session
**ends**, so a healthy F1 run with one long session would otherwise contribute no `rt=`
row. `soak-forced-close` does three things in this order: it records `forced_close_utc` in
`META`, restarts the backend, and **resumes the backend follower with `--since`** —
`docker logs -f` ends when the container stops, so without the third step the rest of the
soak would be captured blind (the 23 h run's own backend collector died exactly here).
The report excludes sessions and raw transport lines inside
`[forced_close_utc, +120 s]` as `forced close (excluded)`. Verify the device line says
`close frame code=1012`; if it does not, the recorded window still covers it.

```bash
make soak-forced-close
make soak-down
#   backend: stopped (pgid 49129)
#   frontend: stopped (pgid 49194)
#   satellite: stopped (pgid 49239)
# soak-down: stopping the stack this soak started (volumes are kept)
```

**7. Report it.** No arguments: both bounds of the window come from the run's `META`.

```bash
make soak-report
# until: 2026-11-13T18:40:02+00:00 (from META capture_ended_utc)
# Soak report — window = [2026-11-13T09:15:06.410000+00:00, 2026-11-13T18:40:02+00:00)  ·  schema v2
# anchor: device boot 2026-11-13T09:15:06.410000+00:00 (spread 0.41 s over connect/accept pairs)
# ...  (the sections below)
# written  : /home/mini/wake-soak/20261113T091500Z/report.json
```

An exit code of **1** means a section wanted a number and found none — usually a capture nobody spoke
to. It is a verdict on the capture, not a crash.

**8. Compare it with an earlier soak.** Pass the other run's `report.json`:

```bash
make soak-report COMPARE=$HOME/wake-soak/20261109T185944Z/report.json
# Comparison (previous -> current)
# window  : previous 49.5 h  |  current 9.4 h
# * Latency/first_audio_ms   p50 3387 · p90 5717 · max 8152 ms  ->  p50 3120 · p90 5402 · max 7980 ms
```

Different lengths are fine and are printed; what is refused is a different *measurement* — schema,
anchor source, threshold or firmware (see [§7](#7-comparing-two-soaks)).

## 1. Capture

Every soak gets its **own directory**, named after the moment it started, and all three streams are
written into it by `make soak-up`:

```
~/wake-soak/
  20261112T170218Z/          <- one soak, named for its UTC start
    satellite-soak.log       the serial console: idf.py monitor in a pty
    backend.log              docker logs -t -f, with api_key= redacted
    frontend.log             the same for nginx, with one rt= line per closed session
    META                     what the run actually was
    report.json              written by soak_report.py
  20261109T185944Z/          <- the 47-hour soak, named for its clock anchor
  current                    a one-line pointer at the newest run
```

The frontend is the **released** image; the soak overlay mounts the working-tree
`frontend/nginx.conf` read-only and `soak-up` restarts the container so a file-only change is
picked up. That is what makes the `rt=` lines below exist without rebuilding the SPA.

The directory name is the label: a log path answers "which soak is this from" without opening
anything, two captures can never overwrite, interleave with or append to one another, and
`--compare` becomes a plain file reference between two run directories.

```bash
make soak-runs                                                    # every capture, newest first
make soak-report RUN=20261109T185944Z                             # report an older one
make soak-report COMPARE=$HOME/wake-soak/20261109T185944Z/report.json   # diff two soaks
```

`RUN` defaults to `$(cat ~/wake-soak/current)`, so the ordinary case needs no flag. A **new capture
always gets a new name**: `soak-up` mints a timestamp, and the pointer only tells `stop`, `status`,
`meta` and `report` which capture you mean. Pin `RUN=<name>` only to resume writing into an existing
directory, which is also the one case where the "already has bytes" refusal applies.

Two names to know:

- the **directory** is `<UTC start>`, `date -u +%Y%m%dT%H%M%SZ`;
- **`capture_started_utc`** in `META` is the exact moment the first byte arrived, which is what a
  server-only report uses as its window start.

| File | Produced by |
|---|---|
| `satellite-soak.log` | the serial console: `idf.py monitor` inside a pty, attached to the board on this machine |
| `backend.log` | `docker logs -t -f <backend container>`, with `api_key=` redacted |
| `frontend.log` | the same for the nginx container |

The satellite is the one stream that can be left out: `make soak-up SOAK_SATELLITE=0` starts only the
two container collectors. The report then needs a `--since` — or a `META` carrying
`capture_started_utc`, which `make soak-up` writes — and prints `n/a (no satellite log)` where the
device numbers would be. Leaving it out costs every device metric and the clock anchor, so the
default is to include it.

### The satellite stream

`backend/scripts/soak_collectors.sh` starts all three and records a process group for each, so
`make soak-stop` can end them. The satellite cannot use the container recipe, and the reasons were
measured rather than assumed:

- **`screen` cannot start this.** The recipe in
  [`satellite.md`](satellite.md#capturing-a-log-you-can-keep) is the right way for a human to *watch*
  the device, but `screen` refuses to run without a TTY (`Must be connected to a terminal.`). Behind
  `>/dev/null 2>&1` that failure is invisible and leaves a zero-byte capture.
- **`script` provides the pty** the monitor needs, from any context. Three of its defaults then
  matter: without `-f` it writes the typescript only at exit; with stdin at `/dev/null` the child sees
  EOF and exits at once (so a FIFO feeder holds stdin open); without `-a` it truncates an existing
  file.
- **The capture opens with `Script started on …` and closes with `Script done on …`** — `script`'s own
  bookkeeping, in English because the collector exports `LC_ALL=C`. The report ignores both lines.
- **Attaching resets the board.** `idf.py monitor` pulls DTR/RTS, so the satellite reboots when the
  collector starts. That is desirable at the beginning of a soak: the boot banner it prints is where
  the firmware version comes from.
- **The port is discovered, not assumed.** The collector uses `${SOAK_SATELLITE_PORT}` if set,
  otherwise the single `/dev/serial/by-id/*` device (stable across renumbering, and it carries the
  MAC). Two devices are refused rather than guessed, because a soak attributed to the wrong board is
  worse than no soak.
- **A capture is never appended by accident.** Each run has its own directory, so a new soak cannot
  touch an old one — and if you pin `RUN=<name>` to re-enter an existing one, `soak-up` refuses when
  any log already has bytes. `SOAK_APPEND=1` is the deliberate override, and it passes `-a` to
  `script` so the satellite log appends too.
- **`soak-up` waits for proof**: a boot banner and a `ws: connected` within `SOAK_SATELLITE_S`
  (default 120 s — attach runs cmake, then the chip boots, then Wi-Fi associates). If either is
  missing it prints the tail of the log and `.err`, and fails, instead of leaving a capture that looks
  healthy and is empty.

The backend and frontend collectors need two properties that a naive `nohup … &` does not give them.
To do those two by hand, the shape is:

```bash
R='s/\(api_key=\)[^ &"]*/\1REDACTED/g'
setsid nohup bash -c "docker logs -t -f taylored-assistant-prod-backend-1 2>&1 \
  | sed -u '$R' >> ~/wake-soak/backend.log" >/dev/null 2>&1 &
```

- **`-t`** puts a UTC timestamp on every line. Without it the backend log cannot be placed on a
  timeline at all.
- **`setsid`** gives the collector its own process group, which is what makes `make soak-stop` able
  to kill it later. Record the **group** id, not `$!`: with `setsid` the recorded pid is the wrapper
  and the writer is its child, which is how the first soak ended up with stale `.pid` files that
  killed nothing.
- **`sed -u`** keeps the redaction unbuffered, so a crash still leaves a readable tail.

Two rules while a soak runs:

- **Do not recreate the containers.** `docker logs -f` follows a *container*: a `up -d` that replaces
  it silently ends the capture, and you find out days later. Restarting in place is fine.
- **Do not run dev and prod together.** Both publish `langfuse-web` on `:3000`
  (`docker-compose.dev.yml`, `docker-compose.prod.yml`); the frontends use `5173` and `8080` and do
  not collide.

## 2. Serving a pre-release backend on the prod URL

The flashed satellite's server URI is a **compile-time constant**
(`SATELLITE_SERVER_URI` in its Kconfig; on this deployment
`ws://192.168.2.132:8080/ws/voice`). It cannot be pointed at a dev stack, so a soak of a branch has
exactly two options:

| Option | Cost |
|---|---|
| reflash the device with a new URI | ends the baseline the soak is comparing against, and adds a variable |
| bring the branch's backend to the prod URL | one container is rebuilt; the device never notices |

The second is what `docker-compose.soak.yml` does, and it is what the first 47-hour soak did by hand.
From the repo root:

```bash
APP_VERSION=0.4.0 make soak-up     # build this tree's backend, start on :8080, begin capture
make soak-status                   # git sha, image, container, META, collector state
make soak-stop                     # stop the capture (leaves the stack running)
make soak-down                     # stop the capture AND the stack soak-up started

make soak-up SOAK_SATELLITE=0      # the same, without the device
```

### `soak-down` undoes `soak-up` — including the stack

`soak-up` starts the whole prod stack: backend, frontend, Langfuse, Postgres, ClickHouse, MinIO and
Redis. `soak-stop` deliberately only stops the *collectors*, so the stack keeps serving while you keep
talking to the device. When you are finished, **`make soak-down`** stops both.

It will not stop a stack it did not start. `soak-up` records who owns the stack in
`$(SOAK_DIR)/stack.owner`:

| Value | Meaning | `soak-down` does |
|---|---|---|
| `soak` | nothing was running, so this soak started it — or a previous soak left it running | stops it |
| `preexisting` | it was already up and no soak claims it, so it is yours | leaves it, and prints `make prod-down` |

`SOAK_FORCE_STACK_DOWN=1 make soak-down` stops it either way. **Volumes are never removed** — the prod
Postgres and ClickHouse volumes hold the conversations the soak produced. The marker is ignored while
nothing is running, so a stale `preexisting` cannot outlive the stack it described.

`make soak-up` **recreates the backend container**, so it also ends any capture already following
it. That is the right first step and the wrong mid-soak step — check `make soak-status` first.

What `make soak-up` does, in order:

1. **Preflights before building anything** (`make soak-preflight`). It fails in about a second,
   instead of after a three-minute image build, when the dev stack is up, `.env.prod` is missing, a
   log already has bytes, a collector is still running, or the board is absent, unreadable or held by
   a leftover monitor. A `.env.prod`-shaped remedy is printed for each. The resolved device facts go
   to `~/wake-soak/plan`, which `META` then folds in.
2. **Builds only the backend** from the working tree, tagged `taylored-assistant-backend:soak-local`.
   The frontend stays the released GHCR image — it is nginx, it owns `:8080`, and `/ws` is already
   proxied.
3. **Starts the prod stack** with the soak overlay (`--no-build`, so nothing else is compiled).
4. **Writes `META`**: git sha and dirty flag, app version, image and container ids, and the
   **effective** `VOICE_*` settings read out of the running container rather than from a file. It has
   to run *after* the stack is up, or it would describe the container it is about to replace.
5. **Starts the collectors** through `backend/scripts/soak_collectors.sh`, which records a process
   *group* — not `$!` — so `make soak-stop` can actually end the `docker logs -f | sed` pipeline, and
   which refuses to lose a capture silently when a container is recreated. It then waits for the
   satellite's boot banner and first `ws: connected`, and appends `capture_started_utc`,
   `satellite_firmware` and `satellite_idf` to `META`.

`make soak-status` reports `collecting UNMANAGED` when the capture was started by hand; that is the
honest state, because `soak-stop` cannot kill a group it did not create. For the satellite it also
distinguishes `collecting (log 3 s ago)`, `SILENT (log idle 412 s)`, `monitor exited (rc=…)`,
`capture process gone` and `DEVICE GONE` — a group that survives its writer is exactly how a dead
capture comes to look alive, so liveness is checked against the `script` process and the log's age,
never against the group alone.

**What this is not.** The image is built from the working tree: not CI-tested, not Trivy-scanned, and
it writes to the **prod volumes and the prod Postgres**. That is acceptable for a soak — the data is
what the release would write anyway — but it must not be left running as *the* deployment. Finish with
`make soak-down` to stop it, and `APP_VERSION=<release> make prod-up` to return to a published image.

## 3. The window

Every section is measured over one window, `[window_start, until)`, and `until` is **exclusive**. That
is not pedantry: a running soak is a moving target, and a report whose sections were measured at
different moments cannot be compared with anything.

You do not have to supply it. `make soak-stop` (and `soak-down`) record `capture_ended_utc` in the
run's `META`, and the report uses it:

```bash
make soak-stop        # or: make soak-down
make soak-report      # -> until: 2026-11-13T18:40:02+00:00 (from META capture_ended_utc)
```

Pass it only in these two situations:

| Situation | Command |
|---|---|
| report a **running** capture up to now, without stopping it | `make soak-report UNTIL=$(date -u +%Y-%m-%dT%H:%M:%SZ)` |
| reproduce a window quoted somewhere | `make soak-report RUN=20261109T185944Z UNTIL=2026-11-11T17:45:00Z` |

A run with no recorded end at all — stopped by an older build, or killed outright — needs nothing
either: the report falls back to one second past the last timestamped line and says so.

`UNTIL` takes ISO-8601 UTC to the second, always ending in `Z`: `2026-11-11T17:45:00Z`. A bound
without `Z` is read as UTC anyway, but writing it makes the intent obvious.

## 4. The device clock

The serial log has no wall clock, only `I (uptime_ms)`, so every line is placed with
`boot_epoch + uptime`. The tool derives `boot_epoch` from **matched events**: a satellite
`ws: connected` and a backend `WebSocket /ws/voice … [accepted]` are the same moment seen from both
ends, so `accept − uptime` is the boot time. It takes the median of the newest pairs.

Do **not** derive it from the `START` file. On the first soak `START` was written 35 minutes before
`idf.py` ran, and the capture opened with cmake output — the naive anchor put every device line 35
minutes early, and every satellite metric with it. The tool refuses an anchor whose pairs disagree by
more than **2 s**, because placing hours of events on a guess is worse than refusing to report.

## 5. Produce the report

```bash
make soak-report                                                      # the run in `current`
make soak-report RUN=20261109T185944Z                                 # a named run
make soak-report RUN=20261109T185944Z UNTIL=2026-11-11T17:45:00Z      # a specific window
make soak-report COMPARE=$HOME/wake-soak/20261109T185944Z/report.json # diff two soaks
```

Calling the tool directly needs `--dir`, because `~/wake-soak` is the parent of the runs, not a run:

```bash
cd backend

uv run python scripts/soak_report.py --dir ~/wake-soak/20261109T185944Z --until 2026-11-11T17:45:00Z
# -> prints the sections below, writes ~/wake-soak/20261109T185944Z/report.json

uv run python scripts/soak_report.py --dir ~/wake-soak/20261113T091500Z \
  --compare ~/wake-soak/20261109T185944Z/report.json
# -> refuses if the two captures are not comparable (schema, anchor source, threshold, firmware)

uv run python scripts/soak_report.py --dir ~/wake-soak/20261113T140000Z --since 2026-11-13T14:00:00Z
# -> a server-only capture: no satellite-soak.log to anchor to; --until still comes from META
```

Exit code is **1** when a section produced no number at all, or the anchor is unusable, so a silent
zero cannot pass a check. A section with *some* numbers is never a failure: a gate that saw 9
rejections and 0 detections reported the 9. A capture with no device is not a failure either — its
device rows read `n/a (no satellite log)` and the run exits 0. `report.json` carries its own `meta` — schema version, window, anchor source,
anchor spread, git sha, app version, firmware and boot count, and every non-secret `voice_*` setting —
which is what makes `--compare` honest.

Two rows read `n/a`, and they mean different things:

| Text | Meaning |
|---|---|
| `n/a (0 matching lines)` | the log was there and nothing matched. Counts as a failure: the exit code becomes 1 |
| `n/a (no satellite log)` | this capture had no device by design. Does **not** fail the run |

`--since` defaults to `capture_started_utc` in `META`, so a server-only capture does not need a
hand-typed timestamp — retyping it is the `START` mistake in a new hat. It is required only when
neither a serial log nor a `META` exists.

**The window end is recorded, not retyped.** `make soak-stop` writes
`capture_ended_utc` into `META`, and `soak_report.py` uses it as `--until` when the flag is
omitted — so `make soak-report` after a soak takes no arguments. A capture with no such record (stopped
by an older build, or killed outright) falls back to **one second past the last timestamped line**,
which is observed rather than guessed and is printed as such. Pass `UNTIL=` to freeze an earlier
moment of a running capture, or to reproduce a value quoted in a document (the 47-hour figures above
use `UNTIL=2026-11-11T17:45:00Z`, not the capture's true end).

**META is written once per run.** `make soak-meta` regenerates it only for a run that has none
(`SOAK_META_FORCE=1` overrides), because rewriting it after the capture would drop the facts `start`
appended and describe a container that has since been replaced.

**A rebooted device is refused.** `derive_anchor` pairs the newest connect/accept events, and a boot
resets the uptime clock, so a second boot can silently move the window start to the reboot and report
nothing about the hours before it. The tool therefore refuses a capture with more than one
`app_init: Project name:` line; `--allow-reboot` reports the segment after the last boot and says how
much it ignored.

## 6. Metric dictionary

Units, the line each metric comes from, its denominator, and the mistake it exists to catch.
Percentiles are **linear interpolation on the (n−1) basis** everywhere; nearest-rank would report a
different p50 on the same data.

| Section | Metric | Source line | Denominator | Why it matters |
|---|---|---|---|---|
| Sessions | `device sessions ended` | `session ended after N s` | — | the device's own count of socket lifetimes |
| Sessions | `loss signature` | `transport_poll_write` | sessions | **raw line** count, outside the forced-close window; diagnostic, not the acceptance unit |
| Sessions | `losses (predicate)` | `session ended after …` | device sessions | a session end matching the loss predicate: `(none)`, `tcp transport`, `pong timeout`, `handshake`, `unknown`, `disconnected`, or `close frame`/`server close` with a code outside 1000/1001/1012 |
| Sessions | `losses/hour (predicate)` | same | window hours | the reconnect rate in sessions/hour |
| Sessions | `close codes` | `session ended … code=…` | sessions | device close code preferred; the server line may be absent after a forced backend restart |
| Sessions | `forced close (excluded)` | `forced_close_utc` + `session ended` | — | sessions and raw lines the deliberate restart removed from the loss count |
| Sessions | `server sessions closed (deduplicated)` | `voice session closed:` | same window | one per socket; `server sessions opened` may exceed it by one at the window end |
| Sessions | `server rx audio frames p50`, `server max active gap p90`, `server gaps > 1 s (total)` | `voice session stats:` | sessions | last cumulative line per session; gaps are audio-only and counted while a turn is in flight |
| Sessions | `server tx max ms p50/max`, `server slow sends`, `server audio sends failed` | `voice session stats:` | sessions | audio sends only; the last line per session wins |
| Sessions | `device RSSI p50` | `session stats` / `session ended` | samples | every periodic line is a sample; this p50 is across sessions/lines, not time-weighted |
| Sessions | `uplink queue at loss p50/max` | `session ended` matching the loss predicate | losses | never taken from a periodic line; the capacity is 11 usable frames |
| Sessions | `device tx max ms p50/max`, `device slow sends`, `device audio sends failed` | both device lines | links | a session-end line supersedes the last periodic line for its `link=` |
| Sessions | `device failing write` | `session ended … tx_fail_ms=… tx_fail_len=…` | failed sends | `timeout` when the failed write spent the budget (≥1900 ms of 2000), `socket error` when it returned sooner — the distinction decides whether the budget or the network is the lever |
| Sessions | `nginx session p50/p90` | `"GET /ws/voice" … rt=` | closed sessions | `$request_time` is the whole upgraded-connection duration; no `rt=` means the old nginx format, which reports absent |
| Sessions | `no close frame received` | `close frame` | losses | zero proves the peer never closed cleanly, so the teardown is local or on the path |
| Sessions | `uplink frames failed` | `failed=1` | losses | the counter that increments while the transport is down |
| Sessions | `p50` / `p90` / `max` | duration list | `n=` | p50 near 60 s means idle timeouts, not user behaviour |
| Sessions | `>=1790 s sessions` | duration list | `n=` | sessions clustering on a round number name a timer, not jitter |
| Sessions | `busiest hour` | loss timestamps | — | separates "flaky link" from "someone was using it" |
| Gate | `detections`, `score p50/p90` | `wake word detected (score=…)` | detections | the margin over `VOICE_WAKE_WORD_THRESHOLD` |
| Gate | `accepted turns` | `voice turn accepted (wake_lead=…)` | turns | how many detections became work |
| Gate | `one-breath turns` | negative `wake_lead` | turns | the phrase and the command in one breath — the common case |
| Gate | `rejections` + buckets | `ignored: no wake word (… since_arm=…)` | rejections | `never` = asleep; `0.5-6 s` = permit spent; `10-60 s` = you paused |
| Gate | `rejected audio` | `speech=` of rejections | turns | the saving: audio that never reached STT |
| Latency | `stt_ms`, `graph_ttft_ms`, `tts_ttfb_ms`, `first_audio_ms`, `turn_ms` | `voice turn timing` | turns with audio | `first_audio_ms` is what the user waits for |
| Playback | `size p50/p90/max` | `reply audio: N bytes` | replies | at 32 kB/s, compare against the ring capacity |
| Playback | `ring full (truncated)` | `ring full` | replies | the answer was longer than the ring: deterministic truncation |
| Playback | `underruns` | `playout ran dry` | replies | audible gaps and clicks |
| Device | `LED transitions` | `leds: state -> N` | — | 1 IDLE, 2 LISTENING, 3 THINKING, 4 SPEAKING |
| Device | `boots` | `app_init: Project name:` | — | more than one means the uptime clock restarted; the anchor refuses |
| Device | `transcript frames` | `heard:` | — | what the device actually received |
| Server errors | `ASGI exceptions` | `Exception in ASGI application` | closed sessions | must be one per vanished client at most, never more |

## 7. Comparing two soaks

1. One variable per soak. Two changes at once and the delta is uninterpretable.
2. Keep `META` with the logs, and keep `report.json` with the capture it describes.
3. `--compare` prints `*` next to every metric that moved. It refuses when the **measurement**
   differs — schema, anchor source, or the wake-word threshold/window — because a "delta" across
   different settings is not a delta. A firmware bump is a bigger variable than any of them, so it is
   refused last: `--allow-firmware-change` says you meant it.
4. The two **windows** may differ, and usually will: they start at different device boots and end at
   different moments. The comparison prints both lengths and warns that the counts below are totals,
   not rates. Two soaks of 2 h and 47 h are comparable in shape, not in totals — normalise before you
   conclude anything.
5. **One deliberate exception:** a run that validates O1a + F1 together changes the firmware by
   definition, so pass `ALLOW_FIRMWARE_CHANGE=1` (or `--allow-firmware-change`). It validates the
   combination, not F1 alone; the per-label evidence is what separates the causes if losses remain.

## 8. Soak #2 wants labelled utterances

Scores are not labels. A score distribution says how confident the detector was; only a recording with
a known answer says whether it was right. Before the next soak, record on the device:

- 10 real wakes ("Hey Jarvis" said normally, from the intended distance),
- 10 near misses ("hey service", "okay Travis", "hey Jervis"),

and keep them with the capture. That is what turns detections into precision and recall; without it
the honest report stays "the gate rejects the room and accepts the phrase".

## 9. Worked examples

Copy-paste recipes with the outputs from real captures on this deployment. The
run names are the ones in `~/wake-soak`; substitute your own.

### 9.1 One soak, start to verdict

```bash
# 1. build this tree's backend, start the stack, attach all three collectors
APP_VERSION=0.5.0 make soak-up
#   META written to /home/mini/wake-soak/20261201T195052Z/META
#     backend: collecting into …/backend.log (pgid 1152616)
#     frontend: collecting into …/frontend.log (pgid 1152750)
#     satellite: collecting /dev/serial/by-id/usb-… into …/satellite-soak.log (pgid 1152797)
#     satellite: booted and connected
#
# "booted and connected" is the proof line. Without it the run is not a soak.

# 2. …wait. Use it, say "Hey Jarvis" a few times, leave it running.

# 3. one deliberate close, so nginx writes an rt= line for a session that ENDS
make soak-forced-close
#   forced close recorded at 2026-12-02T18:55:08Z; restarting taylored-assistant-prod-backend-1
#   backend: follower resumed from 2026-12-02T18:55:08Z (pgid 1099215)

# 4. end the capture
make soak-stop
#   backend: stopped (pgid 1099215)
#   frontend: stopped (pgid 394741)
#   satellite: stopped (pgid 394793)

# 5. report it — no arguments, both bounds come from META
make soak-report
#   until: 2026-12-02T18:55:11+00:00 (from META capture_ended_utc)
#   Soak report — window […] · schema v2
#   …
#   written  : /home/mini/wake-soak/20261201T195052Z/report.json
```

`make soak-forced-close` does three things **in this order**, and each matters:

1. writes `forced_close_utc=<now>` into `META` — before the restart, because the
   report excludes `[t, t + 120 s]` and a timestamp taken afterwards would sit
   *past* the close line and miss it;
2. restarts the backend container;
3. **resumes the backend follower with `--since`** — `docker logs -f` ends when
   the container stops, so without this the rest of the soak is captured blind.

### 9.2 Comparing two captures (and the flag you will need)

Every capture of a changed firmware needs the override, because the version
string differs by definition. Without it the report still gets written, then
refuses the comparison:

```bash
make soak-report COMPARE=$HOME/wake-soak/20261130T180620Z/report.json
#   written  : /home/mini/wake-soak/20261201T195052Z/report.json
#
#   NOT COMPARABLE — the two captures differ in:
#     firmware_version: 'v0.5.0-5-g9d9aeb0' -> 'v0.5.0-7-gffab138' (pass --allow-firmware-change to compare anyway)
#   make: *** [Makefile:206: soak-report] Fehler 1
```

The exit status is 1 and the report itself was still written, so you can inspect
it before deciding whether the two runs *should* be compared.

Add the flag (the Make variable is the same one, upper-cased):

```bash
ALLOW_FIRMWARE_CHANGE=1 make soak-report COMPARE=$HOME/wake-soak/20261130T180620Z/report.json
#   Comparison (previous -> current)
#   window  : previous 25.5 h  |  current 23.1 h
#   * Sessions/loss signature         2 transport_poll_write  ->  0 transport_poll_write
#   * Sessions/losses (predicate)     2  ->  0
#   * Sessions/device tx max ms max   1345 ms  ->  921 ms
#   * Sessions/device failing write   —  ->  n/a (no failed send)
```

A `*` marks a row that moved; rows without one did not change. Direct invocation
works the same way when you are not going through `make`:

```bash
cd backend && uv run python scripts/soak_report.py \
  --dir ~/wake-soak/20261201T195052Z \
  --compare ~/wake-soak/20261130T180620Z/report.json \
  --allow-firmware-change
```

### 9.3 I forgot `make soak-forced-close`

What is actually lost, in order of importance:

- **The nginx `rt=` row for the last session.** nginx writes its access line when
  the request ends; a session still open when the collectors stop never gets one.
  Nothing can reconstruct it afterwards.
- **The `forced close (excluded)` row.** Without `forced_close_utc` in `META` it
  reads `n/a (0 matching lines)`.
- **A loss count you cannot correct.** A *graceful* restart arrives at the device
  as `close frame code=1012` and is not a loss anyway. A restart that is *not*
  graceful (SIGKILL, container recreate, host reboot) arrives as `1006` or
  `(none)` — a real entry in `losses (predicate)` that you cannot exclude.

If you know when it happened, exclude the window instead of editing logs:

```bash
make soak-report FORCED_CLOSE_AT=2026-12-02T18:55:08Z
#   Sessions
#     forced close (excluded)   1 sessions, 0 raw lines
```

`FORCED_CLOSE_AT` is the override; the default comes from `forced_close_utc` in
`META`, and a repeated key resolves **last-wins**, so re-running the target is
harmless. On a capture that never recorded one, the same isolation works by
hand — quote the timestamp of your restart.

### 9.4 Report an older capture, or freeze a running one

```bash
make soak-runs                                  # every capture, newest first
make soak-report RUN=20261129T182358Z           # the whole of an older run
make soak-report UNTIL=2026-11-30T12:00:00Z     # only the first 17 h of a running capture
```

`RUN=` changes which directory every target reads; `UNTIL=` freezes the window
end without stopping anything. Both are rarer than the plain `make soak-report`,
which needs neither. On a capture that is **still running** `META` has no end
yet, so the report falls back to the last timestamped line and says so:

```text
until: 2026-12-02T18:55:11+00:00 (from the last line in the capture)
```

That is a valid report of a partial window — `UNTIL=` is only needed to freeze a
specific earlier moment, e.g. to reproduce a number quoted in a document.

### 9.5 A capture with no satellite (`SOAK_SATELLITE=0`)

Server-only runs have no device log to anchor the window on, so the start has to
be stated — or taken from `META`, which `soak-up` wrote:

```bash
SOAK_SATELLITE=0 make soak-up
make soak-report
#   since: 2026-12-01T19:51:05+00:00 (from META capture_started_utc)
#   anchor: none — no serial log, window starts at the --since bound
```

`SINCE` is only needed when `META` has no `capture_started_utc` (a capture
started outside `soak-up`); then pass it yourself:

```bash
make soak-report SINCE=2026-12-01T19:51:05Z
```

Device rows read `n/a (no satellite log)` by design; the section is not counted
as empty, so the exit code still means "the capture answered".

### 9.6 Reading a passing run

This is the 23.1 h capture that closed the O1a/F1 milestone, abridged:

```text
Sessions
  device sessions ended                  1
  close codes                            1012 ×1
  loss signature                         0 transport_poll_write  [0 sessions]
  losses (predicate)                     0  [0 sessions]
  losses/hour (predicate)                0.0/h  [23.1 h]
  forced close (excluded)                1 sessions, 0 raw lines
  uplink queue at loss p50               n/a (0 matching lines)  [n=0]
  device tx max ms p50                   921 ms  [n=1]
  device slow sends (>100 ms, total)     194
  device audio sends failed (total)      0
  device failing write                   n/a (no failed send)
  server tx max ms max                   1.9 ms  [n=1]
  nginx session p50                      41527 s  [n=2]
  max                                    83034 s  [n=1]
```

How to read it, row by row:

| Row | Meaning here |
|---|---|
| `loss signature 0` | no raw `transport_poll_write` line at all — the raw count is what catches a device that died before writing its session-end line |
| `losses (predicate) 0` | the same, in **sessions**: nothing matched the loss predicate |
| `losses/hour 0.0/h` | zero over the 23.1 h window; the unit matters, see §6 |
| `uplink queue at loss` | `n/a (0 matching lines)` means **no loss happened** — there is no queue sample to take, which is the pass outcome, not a missing log |
| `device tx max ms 921` | the path still stalls: 194 writes took > 100 ms and the worst took 921 ms. They no longer end a session |
| `device failing write` | every failed write logs its duration; none did, so there is no mode to classify |
| `server tx max ms 1.9` | the server was never the bottleneck — it pushed audio in ~2 ms |
| `nginx session p50 41527 s` | the hop held the socket for 11.5 h; `n=2` because the deliberate close created a second, short one |
| `max 83034 s` | 23.07 h in one socket, ended by the deliberate close (`1012`), not by a failure |
