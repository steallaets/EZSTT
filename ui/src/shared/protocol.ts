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
  config: Record<string, unknown>;
  resolved: {
    model_dir: string;
    model_installed: boolean;
    cache_dir: string;
    config_path: string;
    models_dir: string;
  };
  state: string;
  version: string;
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

// `level` events carry raw smoothed RMS (matching config.silence_threshold's
// unit); all display scaling lives here so the meters and the gate marker
// can never drift apart.
export const LEVEL_DISPLAY_GAIN = 8;

/** Raw RMS -> 0..1 meter position (sqrt stretches the quiet end). */
export function levelToTrack(rms: number): number {
  return Math.sqrt(Math.max(0, Math.min(1, rms * LEVEL_DISPLAY_GAIN)));
}
