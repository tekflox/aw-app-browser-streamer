# Browser Streamer

Put any web page on YouTube Live. Point the app at a URL, store your stream key
in Secrets, and it broadcasts the page: it can reload the page on a timer,
start by itself when the workspace comes up, and recover on its own when the
browser or the connection drops.

```bash
aw-workspace-cli browser-streamer start
aw-workspace-cli browser-streamer status [--json]
aw-workspace-cli browser-streamer stop
```

## Set up

1. **Secrets**: add the YouTube stream key (YouTube Studio, Go live, Stream key)
   under the name in `stream_key_secret` (default `youtube_stream_key`), and
   **turn the approval gate off for that one entry** (Apps, Secrets). Unattended
   start is impossible with a gated secret: the app reports a setup error
   instead of sending a prompt to your phone on every retry.
2. **Settings, Browser Streamer**: set `page_url`. Everything else has a default.
3. `aw-workspace-cli browser-streamer start`.

| Setting | Default | Meaning |
|---|---|---|
| `page_url` | (empty) | page to broadcast, http(s) |
| `page_auth_secret` | (empty) | NAME of a Secrets entry holding an API key for `page_url`. A loopback relay inside the container sends it as `X-Api-Key` (GET only, no redirects), so Chromium never holds it. Needs an https `page_url` without query, and `page_guard=heartbeat`. If the secret cannot be read nothing starts (`setup_error`); if the remote refuses the key the cover stays up |
| `ingest_url` | `rtmps://a.rtmps.youtube.com:443/live2` | the stream key is appended to it |
| `stream_key_secret` | `youtube_stream_key` | NAME of the Secrets entry |
| `reload_interval_s` | `0` | reload the page every N s; `0` = never. Does not interrupt the stream |
| `resolution` | `1280x720` | or `1920x1080` (see Limits) |
| `fps` | `30` | |
| `bitrate_kbps` | `4500` | constant bitrate; YouTube recommends 3000+ for 720p30, 5000+ for 1080p30 |
| `audio_enabled` | `true` | stream the sound the page plays; `false` sends silence |
| `audio_volume` | `100` | 0 to 200, percent of linear amplitude (50 = -6 dB, 200 = +6 dB, may clip); `0` mutes |
| `page_guard` | `off` | `heartbeat` opens a neutral holding page and shows `page_url` in a covered frame, lifted only while the page sends origin-checked `postMessage` heartbeats (`{aw:"heartbeat"}`). A browser error page can then never reach the stream. With a `page_auth_secret`, `page_url` may carry a query (e.g. `?source=live`); the relay serves a heartbeat shim that posts only while the Office live page reports real live data. `page_url` may contain `{workspace_host}`, expanded from the container's `AW_WORKSPACE_HOST` |
| `stream_autostart` | `false` | start when the workspace comes up |

## Status

`state` is one of `stopped`, `starting`, `sending`, `retrying`, `setup_error`.
Retries back off 2s, 4s, ... up to 60s, reset after 2 minutes of healthy
streaming, and never give up. `setup_error` is not retried; its message names
the fix (missing/gated secret, bad URL, out-of-range value, ...).

**`sending` means ffmpeg is connected to the ingest and frames are advancing.**
The app cannot see whether YouTube shows the broadcast as live. For an
unattended broadcast, enable auto-start on the YouTube side too.

## How it works

A Tier-1 plugin (control plane) owns one container (data plane):

```
aw-secrets --key--> plugin (memory) --PUT /session--> supervisor (memory) --argv--> ffmpeg
                                                       Xvfb + kiosk Chromium + ffmpeg x11grab -> FLV -> ingest
```

* The container's supervisor (`container/supervisor.py`) owns the state
  machine, the backoff, the reload timer and the only ffmpeg process.
* A page reload is a Chrome DevTools `Page.reload`; ffmpeg keeps capturing the
  X display, so the RTMP connection is untouched. A change to only `page_url` or
  `reload_interval_s` is applied the same way, without restarting ffmpeg.
* The plugin persists the desired state (`running`/`stopped`) under
  `<workspace>/.aw-workspace/data/browser-streamer/` and a leader-only tick
  (every 15 s) makes the container match it. `stop` writes `stopped` first, then
  deletes the session, then stops the container.
* Audio: the container runs PulseAudio (as the non-root user, unix socket only,
  no port) with one null sink. Chromium plays into it and ffmpeg records the
  sink's `.monitor` (AAC 128k, 44.1 kHz stereo). The monitor is a clocked source
  that yields silence when nothing plays, so the ingest never starves. If
  PulseAudio cannot start, the stream falls back to a silent AAC track and
  `/status` reports `audio_source: "silent"` (`"pulse"` normally).
* `audio_enabled` and `audio_volume` are applied live with `pactl` on the sink
  (muting the sink silences its monitor); ffmpeg is not restarted and the RTMP
  connection stays up. If `pactl` fails, the pipeline restarts instead. The
  recorded audio is delayed by a constant 215 ms (`STREAMER_AUDIO_DELAY_MS`)
  because Chromium's paint to x11grab path lags its audio by that much.
* Page reloads (CDP) do not drop audio; the sink outlives the page.

## Software rendering

The container has no GPU, so Chromium renders WebGL with SwiftShader
(`--use-angle=swiftshader`) and runs with `--disable-gpu-compositing`: the
GPU-process compositor otherwise adds kernel scheduling churn across all vCPUs
(about 85% system time measured on the libkrun VM). On a synthetic scene sized
like the AW Office (1080p, uncapped) this took 26 fps to 40 fps, on top of 14.5
to 26 fps from turning MSAA off (done page-side by the Office's software-render
mode). ffmpeg also gets `-thread_queue_size 32` before `x11grab` (about 256 MiB of raw 1080p
frames at most), so short grab bursts do not drop frames. If this container ever gets a real GPU, the
compositing flag must become conditional.

## The stream key

It travels aw-secrets, plugin memory, the request body of `PUT /session`,
supervisor memory, ffmpeg argv, and nowhere else: not the manifest, the app
config, container env, a file, a log, a status or an error. ffmpeg prints the
full output URL (key included) in connection errors, so every ffmpeg line and
every stored error goes through an exact-string redaction first.

## Limits (v1)

* One stream. No window (CLI and the standard Settings form only).
* Page audio only (no microphone, no per-tab mixing); no logged-in source pages (no VNC, no persistent
  profile); no YouTube broadcast creation or scheduling.
* The container control API has no auth beyond network isolation (same posture
  as the browser app's CDP port).
* 1080p30 with software x264 plus software-rendered Chromium may not hold real
  time on 4 CPUs; measure before relying on it.

### YouTube behaviour, as measured

_Not measured yet._ How long a drop YouTube tolerates before ending the
broadcast, and whether the watch URL survives it, needs a live test channel and
is recorded here once measured. See `docs/youtube-measurements.md`.

## Develop

```bash
python3 -m pytest tests -q          # plugin, CLI and the supervisor (no docker needed)
python3 tests/validate_manifest.py aw-app.json
docker build -t aw-bs-test container/   # then drive it against a local RTMP sink
```

The image is built and pushed by `.github/workflows/build.yml` on release bump
commits (`ghcr.io/tekflox/aw-app-browser-streamer:vX.Y.Z`); the plugin pins the
tag matching its own version. After the first push the GHCR package is private:
make it public once (org package settings, no API for it).
