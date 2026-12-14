import { selectLanguage } from "./shared/i18n";
// The overlay window: mounts the shared status pill and feeds it engine
// events. Show/hide is CSS opacity only; the OS window never moves.

import { invoke } from "@tauri-apps/api/core";
import { mountPill } from "./shared/pill";
import {
  engineRequest,
  onEngineEvent,
  sessionStartedAt,
  type ConfigPayload,
  type StreamEvent,
  type StreamStatus,
} from "./shared/protocol";

declare global {
  interface Window {
    __ezstt_ping?: () => void;
  }
}

// Liveness: the Rust watchdog eval()s __ezstt_ping periodically; answering
// over the invoke bridge proves this script is actually running. A WebView2
// that failed to initialize (seen on elevated logon-storm starts) leaves the
// window as an invisible shell; the watchdog rebuilds it when pongs stop.
// The immediate call announces page load.
const pong = () => {
  void invoke("overlay_pong");
};
window.__ezstt_ping = pong;
pong();

const stage = document.getElementById("stage")!;
const pill = mountPill(stage);

function applyConfig(payload: ConfigPayload) {
  const cfg = payload.config ?? {};
  selectLanguage(payload.locale ?? cfg.ui_language);
  pill.setEnabled(cfg.overlay !== false);
  if (typeof cfg.silence_threshold === "number") pill.setThreshold(cfg.silence_threshold);
  const opacity =
    typeof cfg.overlay_opacity === "number" ? cfg.overlay_opacity : 0.92;
  document.documentElement.style.setProperty("--overlay-opacity", String(opacity));
  // "island": the Rust side docks the window to the top edge beside the
  // yasb bar's center island; the page draws the pill as its wing
  stage.dataset.placement = cfg.overlay_placement === "island" ? "island" : "bottom";
}

onEngineEvent((e) => {
  if (e.event === "state") {
    pill.onState(e.state as string, (e.detail as string) ?? "");
  } else if (e.event === "level") {
    pill.setLevel((e.value as number) ?? 0);
  } else if (e.event === "config") {
    applyConfig(e as unknown as ConfigPayload);
  } else if (e.event === "stream") {
    const ev = e as StreamEvent;
    if (ev.kind === "started") pill.setRecording(true, Date.now());
    else if (ev.kind === "stopped" || ev.kind === "error") pill.setRecording(false);
  }
});

engineRequest<ConfigPayload>("get_config").then(applyConfig).catch(() => {
  /* engine not up yet; the config event will arrive later */
});

// A recording may already be running when this page loads: the Rust
// watchdog rebuilds the overlay window mid-session if its webview dies.
engineRequest<StreamStatus>("stream_status", { text: false })
  .then((s) => {
    if (s.live) pill.setRecording(true, sessionStartedAt(s));
  })
  .catch(() => {});
