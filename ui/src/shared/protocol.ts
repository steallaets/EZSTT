// Thin bridge to the Python engine: requests go through the Rust
// `engine_request` command; engine events arrive as one Tauri event.

import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";

export interface EngineEvent {
  event: string;
  [key: string]: unknown;
}

export interface EngineError {
  code: string;
  message: string;
}

export interface ConfigPayload {
  locale?: string;
  config: Record<string, unknown>;
  resolved: {
    model_dir: string;
    model_installed: boolean;
    cache_dir: string;
    config_path: string;
    models_dir: string;
    transcripts_dir: string;
  };
  state: string;
  version: string;
}

/* ---- streaming mode ------------------------------------------------------- */

export interface StreamSession {
  id: string;
  title: string;
  started_at: string; // local ISO time
  model: string;
  device: string;
  ended_at?: string;
  duration_s?: number;
  words?: number;
  error?: string;
  files?: { jsonl: string; md: string; wav: string | null };
}

/** `{"event": "stream", "kind": ...}`: one recording's lifecycle. */
export interface StreamEvent extends EngineEvent {
  kind: "started" | "committed" | "tentative" | "stopped" | "error";
  session?: StreamSession;
  seq?: number;
  t0?: number;
  t1?: number;
  audio_s?: number;
  text?: string; // committed/tentative pieces concatenate verbatim
  message?: string;
}

export interface StreamStatus {
  live: boolean;
  session: StreamSession | null;
  seq: number;
  elapsed_s: number | null;
  audio_s: number;
  text: string; // committed text so far
  tentative: string;
  last_session_id: string | null;
  forward?: ForwardStatus;
}

/** `{"event": "forward", ...}` and stream_status.forward. */
export interface ForwardStatus {
  enabled: boolean;
  url: string;
  device: string;
  state: "disabled" | "connecting" | "connected" | "error";
  error: string | null;
  acked_seq: number;
  last_sync_at: number | null;
}

export function engineRequest<T = unknown>(
  cmd: string,
  params?: Record<string, unknown>,
): Promise<T> {
  return invoke<T>("engine_request", { cmd, params });
}

export function onEngineEvent(handler: (e: EngineEvent) => void): void {
  void listen<EngineEvent>("engine-event", (e) => handler(e.payload));
}

export function quitApp(): Promise<void> {
  return invoke("quit_app");
}

/** Elapsed seconds as m:ss / h:mm:ss (the pill chip, Settings, and the
 *  transcript's paragraph stamps all use this shape). */
export function formatClock(seconds: number): string {
  const t = Math.max(0, Math.floor(seconds));
  const h = Math.floor(t / 3600);
  const m = Math.floor((t % 3600) / 60);
  const pad = (n: number) => String(n).padStart(2, "0");
  return h ? `${h}:${pad(m)}:${pad(t % 60)}` : `${pad(m)}:${pad(t % 60)}`;
}

/** When a running session started, as a ms epoch, from stream_status. */
export function sessionStartedAt(s: { elapsed_s: number | null }): number {
  return Date.now() - (s.elapsed_s ?? 0) * 1000;
}

// `level` events carry raw smoothed RMS (matching config.silence_threshold's
// unit); all display scaling lives here so the meters and the gate marker
// can never drift apart.
export const LEVEL_DISPLAY_GAIN = 8;
export const DEFAULT_SILENCE_THRESHOLD = 0.0045; // config.py's default

/** Raw RMS -> 0..1 meter position (sqrt stretches the quiet end). */
export function levelToTrack(rms: number): number {
  return Math.sqrt(Math.max(0, Math.min(1, rms * LEVEL_DISPLAY_GAIN)));
}
