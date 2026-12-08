# YouTube behaviour, as measured

Status: **not measured yet.** Needs a channel with live streaming enabled, the
stream key in Secrets (gate off) and a test broadcast watch URL.

To record here, measured (not from memory):

1. Whether YouTube requires an audio track for ingest (this app sends a silent one).
2. How long a dropped feed YouTube tolerates before ending the broadcast.
3. Whether the watch URL survives a drop and a reconnect.
4. Whether the broadcast comes back live after a workspace restart with
   YouTube-side auto-start on.
