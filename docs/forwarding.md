# Outbound streaming

Offline Only blocks Forward. To opt in, disable Offline Only, configure an HTTPS
base URL, optionally set a bearer token, then enable Forward. Changing the URL
clears the old token. Start a new recording locally. Only committed segments
produced during this live session are eligible. An offline or previous session
is never replayed. There are no idle requests or remote recording controls.

POST `/api/ingest/sync` with JSON fields `v`, `device` (default Rechnik),
`live`, `gen`, `session` (id, title, start, model, processor and sample rate),
`committed` (sequence, text and timing), `since`, `seq`, `audio_s`.
Return JSON with an integer `ack` for the last stored segment. Deduplicate
retries by session id and sequence. A stop may leave the final segments
unsent. A request already on the wire cannot be recalled. No WAV is sent.
