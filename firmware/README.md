# Satellite firmware

The satellite is the XIAO ESP32-S3 module seated on the reSpeaker XVF3800
carrier. It captures audio and plays the spoken answer. Speech recognition, the
model and speech synthesis all run on the server.

This file is the reference: versions, pins, commands, log lines. For why any of
it is the way it is — the toolchain from zero, the task model, the bugs behind
each design choice, and a symptom→cause→fix catalogue — read
[`docs/satellite.md`](../docs/satellite.md).

| Part | Firmware | Role |
|---|---|---|
| XIAO ESP32-S3 | `satellite-xvf3800-xiao/` in this directory | Wi-Fi, WebSocket, state machine, LED policy |
| XVF3800 | `respeaker_xvf3800_i2s_slave_v1.0.9_16k.bin` | microphones, echo cancellation, beamforming, amplifier, LED ring, mute button |

Two buses connect them:

| Bus | Pins | Carries |
|---|---|---|
| I2C | SDA GPIO5, SCL GPIO6, address `0x2C` | control: version, LEDs, amplifier, mute |
| I2S | BCLK GPIO8, WS GPIO7, DIN GPIO43, DOUT GPIO44 (MCLK unused) | audio: 16 kHz, 32-bit stereo |

The ESP32 is the I2S **master**; the XVF3800 runs the I2S **slave** image and
receives the clocks. Nothing is resampled anywhere: the server contract is
16 kHz and so is the bus.

## XVF3800 firmware

Required image: `respeaker_xvf3800_i2s_slave_v1.0.9_16k.bin`, from
`github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY` under `xmos_firmwares/i2s/`.

| Field | Value |
|---|---|
| Build string | `intdev-lr16-sqr-i2c` (`intdev` = I2S mode, `lr16` = 16 kHz, `sqr` = square array, `i2c` = I2C control) |
| Version | 1.0.9 |
| DFU serial | `114993702262400687` |
| Image size | 888832 bytes |
| SHA-256 | `b606c6b7e5d2c8fa219fbbf2700fd7a939e12b68efc36c3739ce6a7f2ec74e9f` |

### Why 1.0.9 rather than the shipped image

Units ship with 1.0.4. Three changes matter here:

- **1.0.7** routed **both** I2S output channels to ASR beam 0. Before that,
  channel 0 carried the conference output and channel 1 the ASR output, so the
  channel to read depended on the firmware version.
- **1.0.7** retuned the DSP: the AEC 125 Hz high-pass filter is off by default,
  the post-processing AGC maximum gain is 32 instead of 64, and the system delay
  is -30 instead of 12. Barge-in depends on those values.
- **1.0.9** added `MUTE_FUNCTION_ENABLE`. With it set to `0` the mute button
  becomes a pure event source, so the host owns mute. The value is not persisted
  in flash and must be re-sent after every boot.

### Flashing

The I2S firmware does not enumerate as a USB device, so it cannot be reflashed
over USB DFU. The board keeps a recovery image in a **factory partition** that
supports both USB DFU and I2C DFU; that is "safe mode".

1. Disconnect the **XMOS USB-C** port (next to the 3.5 mm jack). That port
   powers the whole board; the XIAO port powers only the ESP32.
2. Hold **Mute** and reconnect the XMOS cable to the computer.
3. Release the button when the red LED blinks. The board now runs safe mode.
4. `dfu-util -l` must list both slots:

   ```text
   Found DFU: [2886:001a] ... alt=1, name="reSpeaker DFU Upgrade", serial="..."
   Found DFU: [2886:001a] ... alt=0, name="reSpeaker DFU Factory", serial="..."
   Found DFU: [2886:001a] ... alt=2, name="reSpeaker DFU Data", serial="..."
   ```

   The serial is the board's identity; the backend logs it as `device_id`.
5. Write the upgrade slot:

   ```bash
   sudo dfu-util -d 2886:001a -a 1 -D respeaker_xvf3800_i2s_slave_v1.0.9_16k.bin -R
   ```

   `-a 1` is the **upgrade** slot. `-a 0` is the factory image — writing that
   destroys the recovery path and is the one mistake that cannot be undone
   without a second board. `-R` resets into the new image when the transfer
   completes. `sudo` is needed because the DFU device node is not writable by a
   normal user; without it `dfu-util` fails with `LIBUSB_ERROR_ACCESS`.
6. Verify on the next boot: `xvf_control` logs `version 1.0.9` and the build
   string `intdev-lr16-sqr-i2c`.

## Building and flashing the ESP32 side

ESP-IDF v5.4 lives in `~/esp/esp-idf`. Load it into the current shell, then build:

```bash
cd firmware/satellite-xvf3800-xiao
source ../env.sh              # or the `esp-idf` function, see docs/satellite.md §3
idf.py build
idf.py -p /dev/ttyACM0 flash monitor
```

`env.sh` validates the paths, prepends the two entries that must come first on
`PATH` (a Python 3.12 shim, and `cmake`/`ninja` installed without root), and
echoes where each piece came from. It must be **sourced**, not executed.

Toolchain setup, the reason each `PATH` entry exists, the full `idf.py`
reference and the monitor keys are in
[`docs/satellite.md`](../docs/satellite.md) §3 and §4.

The **XIAO** USB-C port is the one that flashes and prints the console. The
**XMOS** port (next to the 3.5 mm jack) powers the whole board and is the one
used for DFU. Power the board from one source at a time.

IntelliSense reads `build/compile_commands.json`, so a build must have run once
before the editor resolves any `#include`.

## Configuration

`idf.py menuconfig` → **Satellite**. Four values, all stored in `sdkconfig`,
which is gitignored so credentials never reach the repository:

| Option | Meaning |
|---|---|
| `SATELLITE_WIFI_SSID` / `_PASSWORD` | the network to join (2.4 GHz only) |
| `SATELLITE_SERVER_URI` | `ws://<host>:8080/ws/voice` |
| `SATELLITE_API_KEY` | bearer token, sent as a query parameter |

Port **8080** is the nginx front end and expects the **production** key; port
8000 is the development uvicorn and expects the **development** key. They are
different lengths (43 vs 64 characters) and using one against the other closes
the socket with `unauthorized` — see `docs/voice.md` for the close codes.

Bump `CONFIG_ESP_MAIN_TASK_STACK_SIZE` before adding work to `app_main`. A
capture task with 2560 bytes of local buffers overflowed a 4096-byte stack and
reset the chip; audio buffers now live in `.bss` and the stack is 8192.

## LED ring

The ring is driven over I2C by the XVF3800, not by an ESP32 GPIO. Every state is
a **steady** colour: a slow pulse at low brightness is invisible across a room,
which cost an hour of debugging twice before the animation was removed.

| `led_state_t` | Value | Colour | Meaning |
|---|---|---|---|
| `LED_STATE_OFF` | 0 | — | ring dark |
| `LED_STATE_IDLE` | 1 | blue | booted, no session |
| `LED_STATE_LISTENING` | 2 | green | session ready, streaming |
| `LED_STATE_THINKING` | 3 | orange | utterance sent, waiting for the reply |
| `LED_STATE_SPEAKING` | 4 | cyan | playing the answer |
| `LED_STATE_ERROR` | 5 | red | fault |
| `LED_STATE_MUTED` | 6 | red | mute button latched |

## Reading the log

| Line | Period | Healthy value |
|---|---|---|
| `capture errors=N (stack free M bytes)` | 1 s | `errors=0`, `M` not falling |
| `uplink sent=N failed=M` | 10 s | `failed=0` |
| `heartbeat: online ready` / `offline` | 10 s | tracks the socket |
| `uplink overflow=N, playout shortfalls=M` | 60 s | both zero |
| `ring full` | on event | never — the answer exceeded the ring |
| `playout ran dry` | on event | only the final half-frame of an answer |
| `session lost` / `radio is up, connecting now` | on event | a network outage, and its recovery |
| `session ended after N s (…)` | on event | how long the lost session lived, and which layer gave up |
| `error: tcp transport` / `error: none` | on event | `none` is a send that stalled past `network_timeout_ms`; the transport error follows it |

`playout ran dry after 160 of 320 samples` at the end of an answer is the tail
half-frame, not a fault. A shortfall in the *middle* of an answer is audible as
a hole in the speech and means the ring emptied — raise `PLAYOUT_SECONDS`.

For every other symptom encountered while building this, including the ones
that look like firmware bugs but are not, see the catalogue in
[`docs/satellite.md`](../docs/satellite.md) §8.

## Bring-up results

Measured on the reference unit (`xiao-68ee8f511704`), with the backend on the
same LAN:

| Test | Result |
|---|---|
| Two-way turn, English and Portuguese | pass |
| Barge-in: speaking over the answer stops it and starts a new turn | pass |
| LED ring matches every state in the table above | pass |
| Wi-Fi down 83 s, then restored | pass — session re-established without a power cycle, and the next utterance worked |
| 19.7 h unattended soak | pass — `capture errors=0` and `uplink overflow=0` throughout, no crash or watchdog reset, stack high-water unchanged for the last 19.5 h, and no latency drift (first audio 2.2–6.4 s early, 2.2–3.9 s late) |
| Spoken length fits the playout ring | **fails on long answers** — see below |

Two things the soak found that the ad-hoc tests could not:

- **A spoken answer over ~38 s is truncated.** The ring is 30 s and playback
  drains it while it fills, so the real ceiling is about 38 seconds. Answer
  lengths across 51 replies were 2.3 s minimum, 12.8 s median, 48.1 s maximum,
  and exactly the six answers at or above 38 s hit `ring full`. Enlarging the
  ring only hides this: the fix is a cap on what the server speaks, not more
  buffer.
- **Sessions die silently and often.** 185 sessions in 19.7 h, about one every
  six minutes, with **zero Wi-Fi drops** logged: the radio never disassociated.
  Every loss is a stalled send (`transport_poll_write` after the **100 ms**
  budget passed to `esp_websocket_client_send_bin`) with **no CLOSE frame from
  the server**, so the TCP flow stopped being forwarded rather than being
  closed politely. The library treats any write failure as fatal, which is
  why one stalled poll ended the whole session. Session lifetimes
  ranged from 3 s to 1799 s with a hard ceiling at 30 minutes across two
  independent datasets. Recovery costs about 1.2 s and always succeeded, so this
  is a property of the network path, not of the firmware.

End-to-end latency, first audio, is about 4.5 s on this hardware: ~0.27 s
transcribe, ~2.5–2.8 s to the graph's first token, ~1.0–1.7 s to the first TTS
byte. `docs/voice.md` carries the budget and the measurement tool; the firmware
is not the bottleneck.


## Transport hardening and session diagnostics (O1a/F1)

The soak's 490 losses all came from a write poll that timed out after the
100 ms budget in `ws_send_audio()`. The client library aborts the socket on any
write failure, so the fix has two halves: make a single transient stall much
less likely to fail, and record enough to prove what happened when one does.

- **Audio send budget:** 100 ms → **2000 ms**. A frame is 640 bytes; the uplink
  ring holds 11 usable frames (~220 ms), so a 2 s block drops up to ~1.8 s of
  speech — deliberately cheaper than a reconnect. The 23 h soak on the earlier
  **1 s** value measured every *surviving* stall at ≤ 984 ms and all seven
  losses at the budget, in a plateau series (150/170/225/278/431/517/634/866 ms)
  that is a TCP retransmission backoff, which is why it was doubled. Holding
  `tx_lock` that long is safe: the library *skips* a PING it cannot lock
  (`Could not lock … for PING`) and its PONG watchdog is 120 s. The text budget
  stays 1 s because the supervisor sends the keepalive from the same task that
  watches for reconnects.
- **Library timeout:** `network_timeout_ms` 10000 → **2000**. In
  `esp_websocket_client` 1.8.0 the PING/PONG handlers hold both locks while
  calling `esp_transport_ws_send_raw(..., network_timeout_ms)`, so 10 s there
  could block inbound dispatch for 10 s. It also bounds TCP connect and the
  handshake; if the logs show `esp_transport_connect() failed` or
  `handshake failed`, raise it to 3000 ms.
- **TCP keepalive:** idle 20 s, interval 5 s, count 3. WS pings already run every
  10 s; TCP keepalive probes a silently dead path and keeps middlebox state
  fresh. It does **not** reset the server's application idle timer — only the
  satellite's `{"type":"keepalive"}` does.
- **Bigger lwIP send buffer:** `CONFIG_LWIP_TCP_SND_BUF_DEFAULT=11520`
  (default 5760 ≈ 180 ms of audio; 11520 ≈ 360 ms).
- **Separate TX/RX locks:** `CONFIG_ESP_WS_CLIENT_SEPARATE_TX_LOCK=y` with a
  2000 ms lock timeout, so a blocked uplink no longer holds up inbound answer
  dispatch.
- **Pinned client:** `espressif/esp_websocket_client: "1.8.0"` because the
  Kconfig symbols and lock behaviour above are version-specific.

`make soak-up` reads the working-tree nginx config (mounted over the released
frontend image), but `sdkconfig.defaults` only seeds a **fresh** checkout. On an
existing board, apply the three symbols with `idf.py menuconfig` (or edit
`sdkconfig`), then:

```bash
grep -E 'CONFIG_(LWIP_TCP_SND_BUF_DEFAULT=11520|ESP_WS_CLIENT_SEPARATE_TX_LOCK=y|ESP_WS_CLIENT_TX_LOCK_TIMEOUT_MS=2000)' sdkconfig
idf.py reconfigure && idf.py build
```

The grep is the gate: **never delete `sdkconfig`**, it holds the Wi-Fi
credentials and API key. A miss means the image does not contain the hardening.

Two lines now carry the diagnostics, and both use the same `link=N` join key:

```text
I (…) sat: session stats link=1 rssi=-63 queue=3/11 tx_audio=73500 tx_text=2     tx_audio_failed=0 rx_audio=6100 rx_text=40 tx_max_ms=120 tx_slow=1 overflow=0 shortfalls=0
W (…) ws: session ended after 1470 s (none) code=none link=1 rssi=-63 queue=3/11     tx_audio=73500 tx_text=2 tx_audio_failed=0 rx_audio=6100 rx_text=40 tx_max_ms=120 tx_slow=1
```

A failed write logs its own error line, and the session-end line keeps the last
one:

```text
E (…) ws: audio send failed after 1345 ms (returned 0 of 640 bytes, connected=1, queue=11/11)
```

That duration is the whole point: a write that **timed out** spends the full
budget (≈2000 ms), while a socket-level `poll_write` error returns sooner. The
2 s capture recorded 1345 ms and 1127 ms for its two losses — below the budget —
so the report calls those `socket error`, not `timeout`.

The periodic line is emitted **only while a link is up**; the session-end line
is authoritative for a loss. `code=none` is the transport's "no close frame"
case, and `tx_max_ms`/`tx_slow` are measured even when the send failed — they
are what a later budget decision uses.
