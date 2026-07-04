// Status pill logic — a direct port of the tkinter Overlay state machine:
// visible while LOADING/LISTENING/TRANSCRIBING, brief flash for results,
// hidden otherwise. Show/hide is CSS opacity only; the OS window never moves.

import {
  engineRequest,
  levelToTrack,
  onEngineEvent,
  type ConfigPayload,
} from "./shared/protocol";

const pill = document.getElementById("pill")!;
const label = document.getElementById("label")!;
const bars = Array.from(document.querySelectorAll<HTMLElement>(".meter i"));

const SHOW = new Set(["LOADING", "LISTENING", "TRANSCRIBING"]);
const FLASH: Record<string, number> = {
  INJECTED: 1100,
  ERROR: 4000,
  NOSPEECH: 1200,
  NO_MODEL: 2000,
};
const LABELS: Record<string, string> = {
  LOADING: "loading model…",
  LISTENING: "listening",
  TRANSCRIBING: "transcribing",
  INJECTED: "inserted",
  NOSPEECH: "no speech",
  NO_MODEL: "no model — open Settings",
};

// `base` is the persistent app state (LISTENING/READY/...); flash states
// (INJECTED/NOSPEECH/...) only overlay it briefly. Keeping them separate
// means a result flash that lands mid-hold falls back to "listening"
// instead of hiding the pill while the mic is still hot.
let base = "IDLE";
let level = 0;
let enabled = true;
let hideTimer: number | undefined;
const heights = bars.map(() => 0.12);

function render(s: string, detail: string) {
  pill.dataset.state = s;
  if (s === "ERROR") {
    const text = detail || "error";
    label.textContent = text.length > 42 ? text.slice(0, 41) + "…" : text;
  } else {
    label.textContent = LABELS[s] ?? "";
  }
}

function disappear() {
  pill.classList.remove("visible");
}

function show(s: string, detail = "") {
  render(s, detail);
  if (enabled) pill.classList.add("visible");
}

function onState(s: string, detail: string) {
  if (s in FLASH) {
    // engine-level errors (e.g. failed model load) have no follow-up state;
    // never fall back to a stale LOADING/LISTENING after the flash
    if (s === "ERROR") base = "IDLE";
    if (hideTimer !== undefined) clearTimeout(hideTimer);
    show(s, detail);
    hideTimer = window.setTimeout(() => {
      hideTimer = undefined;
      if (SHOW.has(base)) {
        show(base); // e.g. still listening behind an "inserted" flash
      } else {
        disappear();
      }
    }, FLASH[s]);
    return;
  }
  base = s;
  if (SHOW.has(s)) {
    if (hideTimer !== undefined) {
      clearTimeout(hideTimer);
      hideTimer = undefined;
    }
    show(s, detail);
  } else if (hideTimer === undefined) {
    disappear(); // READY/IDLE hide; a running flash finishes first instead
  }
}

// level bars: fast attack / slow decay with per-bar jitter; levelToTrack's
// sqrt curve stretches quiet speech so the bars visibly track the voice
setInterval(() => {
  if (base !== "LISTENING" || !enabled) return;
  const display = levelToTrack(level);
  for (let i = 0; i < bars.length; i++) {
    const target = 0.12 + display * (0.5 + Math.random() * 0.7);
    heights[i] = heights[i] * 0.6 + Math.min(1, target) * 0.4;
    bars[i].style.transform = `scaleY(${heights[i].toFixed(3)})`;
  }
}, 60);

function applyConfig(payload: ConfigPayload) {
  const cfg = payload.config ?? {};
  enabled = cfg.overlay !== false;
  const opacity =
    typeof cfg.overlay_opacity === "number" ? cfg.overlay_opacity : 0.92;
  document.documentElement.style.setProperty("--overlay-opacity", String(opacity));
  if (!enabled) disappear();
}

onEngineEvent((e) => {
  if (e.event === "state") {
    onState(e.state as string, (e.detail as string) ?? "");
  } else if (e.event === "level") {
    level = (e.value as number) ?? 0;
  } else if (e.event === "config") {
    applyConfig(e as unknown as ConfigPayload);
  }
});

engineRequest<ConfigPayload>("get_config").then(applyConfig).catch(() => {
  /* engine not up yet; the config event will arrive later */
});
