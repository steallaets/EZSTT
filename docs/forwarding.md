# Forwarding a streaming session to a server

Streaming mode (continuous transcription) can **push** the live session to a server you run: a home lab following a lecture, a note-taking service, a dashboard. Settings → Streaming → *Forward to a server*, or the config keys at the end. It is outbound only (the engine makes the requests), so it works through NAT and campus Wi-Fi, and nothing is sent unless it is switched on.

## Concepts

- A **session** is one recording (`id` = local start time, `2026-09-16_10-30-00`). Its files live in `%APPDATA%\EZSTT\transcripts\` (`<id>.jsonl`, `<id>.md`, optional `<id>.wav`).
- **Committed** segments are final, append-only, numbered `seq` = 1, 2, 3… within a session. Each has `t0`/`t1` (seconds from the start of the recording, by audio clock) and `text`.
- **Segment texts concatenate verbatim.** A leading space marks a word boundary; a chunk boundary inside a word produces a piece with no leading space (`" jump"` + `"s"`). The transcript so far is `"".join(seg.text for seg in committed)`.
- **Tentative** text is the not-yet-final tail (the lookahead: ~0.6 s with Parakeet Unified). It is replaced, never appended, and may be empty. Whisper models never produce it.
- `audio_s` is how much audio has been processed, in seconds.

## The sync request

One endpoint, request/response piggyback: the engine `POST`s `<forward_url>/api/ingest/sync` with `Content-Type: application/json` and `Authorization: Bearer <forward_token>` (no header when the token is empty) whenever the session changes (at least once a second while recording, every 2 s idle as a heartbeat), and the server answers with how far it has stored and any commands.

```json
{"v": 1, "device": "aurick-g16",
 "engine": {"version": "1.2.0", "state": "READY", "model": "parakeet-unified-en-0.6b", "device": "NPU"},
 "gen": 7, "live": true,
 "session": {"id": "2026-09-17_10-30-00", "title": "Linear algebra 7", "started_at": "2026-09-17T10:30:00", "model": "…", "device": "NPU"},
 "audio_s": 65.3, "seq": 14, "since": 12,
 "committed": [{"seq": 13, "t0": 61.2, "t1": 62.9, "audio_s": 63.4, "text": " the eigenvalues"},
               {"seq": 14, "t0": 62.9, "t1": 63.8, "audio_s": 64.3, "text": " are real."}],
 "tentative": " So the", "ended": null,
 "results": [{"id": "c-12", "ok": true, "session": "2026-09-17_10-30-00"}]}
```

```json
{"ack": 14, "session": "2026-09-17_10-30-00", "commands": [{"id": "c-14", "cmd": "start", "title": "Linear algebra 7"}]}
```

- `device` is the name the engine shows up as (`forward_device`, or the computer's hostname). `engine.state` is the dictation state (`READY`, `LISTENING`, `LOADING`, `NO_MODEL`, …).
- `gen` counts session starts and stops; `live` says whether a recording is running. When idle, `session` is the last recording (or `null` before the first one) and the heartbeats carry its segments from `since` = 0, so a server that missed the recording can still store it.
- `committed` is everything after `since`; `since` is the server's last `ack`. If the answer's `ack` is lower, or names another session, the engine resends from that point, so a server restart or a dropped request costs nothing. A server that stores segments densely should answer with the highest `seq` it has for that session.
- `audio_s` is sent on every sync, including silence: that is the server's clock for pause detection.
- `ended` is sent once after a recording stops: `{"ended_at", "duration_s", "words", "error"?}`.
- `commands` (`start` with an optional `title`, `stop`) are executed by the engine and answered in the next sync's `results`: `{id, ok: true, session}` or `{id, ok: false, error, message}` with the engine's error codes (`already_recording`, `loading`, `no_model`, `mic_error`, `no_session`, `unknown_command`). The server re-sends a command until it sees its result.
- Failures back off 1 → 30 s; a `401`/`403` (bad token) or `503` (forwarding not configured on the server) is treated as definitive and retried every 30 s. The token is never written to the log.

## Configuration keys

Set through the app, or through the engine's `set_config` (these are the `config.json` keys):

| key | default | meaning |
|---|---|---|
| `forward_enabled` | `false` | push the live session |
| `forward_url` | `""` | `https://…` base URL of the server |
| `forward_token` | `""` | bearer token the server expects; empty sends no `Authorization` header |
| `forward_device` | `""` | name shown on the server; empty = this computer's hostname |
| `stream_save_audio` | `false` | also write `<id>.wav` (16 kHz mono PCM, ~115 MB/h) |

`stream_status` and the `forward` protocol event carry `{enabled, url, device, state: disabled|connecting|connected|error, error, acked_seq, last_sync_at}`; Settings shows that as the line under the toggle.

## Notes for integrators

- `seq` restarts at 1 for each session; key your storage by `session.id`.
- Timestamps come from the audio clock. If the microphone stream stalls (device sleep), the gap is filled with silence so `t0`/`t1` stay aligned with wall-clock time since the start.
- The `.jsonl` on the recording machine is flushed per segment: it holds the same data the server receives.
