# YouTube behaviour, as measured

Status: **not measured yet.** Needs a channel with live streaming enabled, the
stream key in Secrets (gate off) and a test broadcast watch URL.

To record here, measured (not from memory):

1. Whether YouTube requires an audio track for ingest (this app sends a silent one).
2. How long a dropped feed YouTube tolerates before ending the broadcast.
3. Whether the watch URL survives a drop and a reconnect.
4. Whether the broadcast comes back live after a workspace restart with
   YouTube-side auto-start on.

## Audio capture (measured locally against an ffmpeg RTMP listener, not YouTube)

Test pages served locally: a WebAudio 440 Hz oscillator, and a page that flashes
white and beeps 1 kHz together every 2 s. 720p30, 3000 kbit/s. Recordings analysed
with ffprobe, `volumedetect`, `astats` and `signalstats`.

| Check | Result |
|---|---|
| Streams in the recording | h264 + aac, 44100 Hz, stereo, 128 kbit/s |
| Tone page, volume 100 | mean -9.1 dB, steady for 45 s |
| Volume 50 / 200 (live, same ffmpeg pid) | -15 / -3 dB RMS (-6 dB / +6 dB vs 100) |
| `audio_enabled=false` or volume 0, live | digital silence (-inf dB) |
| `audio_enabled=false` from the first frame | -91 dB (AAC floor), AAC track present |
| Page reload every 8 s (4 reloads) | audio continuous (one 1 s window at -12 dB), same ffmpeg pid, attempt 0 |
| PulseAudio unavailable (stub exits 1) | AAC track present, silent, `audio_source: silent` |
| A/V sync, flash+beep page, 24 flashes | audio led video by about 215 ms before compensation; with the 215 ms delay the video-audio offset is 20 to 30 ms |
| Listening sockets in the container | 8080 (control API) and 127.0.0.1:9222 (CDP) only |

Not measured: YouTube's own handling of this audio (needs the live test channel).

## Xvfb on the workspace engine (found while verifying the installed app)

On the real workspace the container's `/tmp/.X11-unix` is root-owned and not
writable by the non-root user, so Xvfb serves only its abstract socket. v0.2.1
and v0.3.0 waited for the socket FILE and failed every start with "Xvfb did not
start". v0.3.1 probes both socket kinds (and the image bakes the dir as 1777).
Verified by simulating the root-owned dir locally: the full pipeline streams
video and audio.
