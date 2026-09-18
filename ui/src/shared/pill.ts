// The status pill: markup, state machine, and the two level meters. Used by
// the overlay window (driven by engine events) and by the Settings placement
// previews (driven by a scripted dictation), so both look and move the same.
//
// State model is a direct port of the tkinter Overlay: visible while
// LOADING/LISTENING/TRANSCRIBING, brief flash for results, hidden otherwise.
// `base` is the persistent app state (LISTENING/READY/...); flash states
// (INJECTED/NOSPEECH/...) only overlay it briefly. Keeping them separate
// means a result flash that lands mid-hold falls back to "listening" instead
// of hiding the pill while the mic is still hot. A streaming session is a
// third layer under both: while it runs the pill never hides, resting as a
// small "● mm:ss" chip that dictation states and flashes play over.

import { DEFAULT_SILENCE_THRESHOLD, formatClock } from "./protocol";

const SHOW = new Set(["LOADING", "LISTENING", "TRANSCRIBING"]);
const REST = new Set(["IDLE", "READY"]); // where a recording keeps its meter running
const FLASH: Record<string, number> = {
  INJECTED: 1100,
  ERROR: 4000,
  NOSPEECH: 1200,
  NO_MODEL: 2000,
};
const LABELS: Record<string, string> = {
  LOADING: "loading model…",
  LISTENING: "", // the meter alone is the listening state
  TRANSCRIBING: "transcribing",
  INJECTED: "inserted",
  NOSPEECH: "no speech",
  NO_MODEL: "no model · open Settings",
};

// The wave is styled as a twin of the yasb audio visualizer (20 bars, cyan
// gradient, faded edges). It only has one number to show - the mic level -
// so a fixed spectrum-like profile times per-bar jitter stands in for the
// frequency bins, low end on the left like a real spectrum.
const WAVE_SHAPE = [
  0.7, 0.85, 1, 0.95, 0.8, 0.9, 1, 0.85, 0.7, 0.8,
  0.9, 0.75, 0.6, 0.7, 0.8, 0.65, 0.55, 0.6, 0.5, 0.4,
];
const SPOKES = 16; // the island's circular meter
const ORB_INNER = 7; // ring radius the spokes start from (viewBox units)
const ORB_REACH = 5; // how far a full-level spoke flares
const CYAN_A = [0x22, 0xd3, 0xee];
const CYAN_B = [0x67, 0xe8, 0xf9];

/** yasb's fillbrush gradient (#22d3ee → #67e8f9 → #22d3ee) at 0..1. */
function cyan(t: number): string {
  const c = CYAN_A.map((v, k) => Math.round(v + (CYAN_B[k] - v) * t));
  return `rgb(${c.join(",")})`;
}

/** Raw RMS -> 0..1 meter drive, relative to the engine's gate (sqrt
 *  stretches the quiet end). */
function flare(rms: number, threshold: number): number {
  const floor = threshold * METER_FLOOR;
  const t = (rms - floor) / (threshold * METER_FULL - floor);
  return Math.sqrt(Math.max(0, Math.min(1, t)));
}

// Result icons share one slot and morph into each other. Hand-drawn
// primitives, so no icon-set license rides along. The logo is the app icon
// (MingCute "Microphone with Sparkle", credited in About).
export const PILL_HTML = `
<div class="pill asleep" data-state="IDLE">
  <i class="fillet"></i>
  <svg class="logo" viewBox="0 0 24 24" aria-hidden="true">
    <path fill="currentColor" d="M 4.9960937,12.001953 A 1.000132,1.000132 0 0 0 4.0800781,13.142578 8.004,8.004 0 0 0 11,19.9375 V 21 a 1,1 0 0 0 2,0 v -1.0625 a 8.004,8.004 0 0 0 6.919922,-6.794922 1.0004462,1.0004462 0 0 0 -1.980469,-0.285156 6.002,6.002 0 0 1 -11.8789061,0 1.000132,1.000132 0 0 0 -1.0644532,-0.855469 z"/>
    <path fill="currentColor" d="M 12,2 A 5,5 0 0 0 7,7 v 5 a 5,5 0 0 0 10,0 v -2 a 1,1 0 0 0 -2,0 v 2 A 3,3 0 0 1 9,12 V 7 A 3,3 0 0 1 12.75,4.09375 1,1 0 1 0 13.25,2.1582031 5,5 0 0 0 12,2 Z"/>
    <path fill="var(--accent)" d="m 19,1 a 1,1 0 0 0 -0.947266,0.6777344 l -0.128906,0.3769531 a 3,3 0 0 1 -1.869141,1.8710938 l -0.376953,0.1289062 a 1,1 0 0 0 0,1.890625 l 0.376953,0.1308594 a 3,3 0 0 1 1.871094,1.8691406 l 0.126953,0.3769531 a 1,1 0 0 0 1.892578,0 l 0.13086,-0.3769531 a 3,3 0 0 1 1.86914,-1.8710938 l 0.376954,-0.1289062 a 1,1 0 0 0 0,-1.890625 L 21.945312,3.9238281 A 3,3 0 0 1 20.074219,2.0546875 L 19.945312,1.6777344 A 1,1 0 0 0 19,1 Z m 0,3.1953125 C 19.236667,4.4939792 19.505354,4.7626667 19.804687,5 A 5,5 0 0 0 19,5.8046875 5,5 0 0 0 18.195312,5 C 18.493979,4.7633333 18.762667,4.4946458 19,4.1953125 Z"/>
  </svg>
  <span class="rec" aria-label="recording"><i class="rec-dot"></i><span class="rec-time">00:00</span></span>
  <span class="icon">
    <svg class="check" viewBox="0 0 14 14" fill="none">
      <polyline points="2.5,7.5 6,11 11.5,3.5" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
    </svg>
    <svg class="spin" viewBox="0 0 24 24" fill="none">
      <circle cx="12" cy="12" r="9" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-dasharray="40 17"/>
    </svg>
    <svg class="micoff" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
      <rect x="9" y="2.5" width="6" height="11" rx="3" fill="currentColor" stroke="none"/>
      <path d="M6 11a6 6 0 0 0 12 0"/>
      <path d="M12 17v4M9 21h6"/>
      <path class="knockout" d="M4 4l16 16" stroke-width="4.5"/>
      <path d="M4 4l16 16"/>
    </svg>
    <svg class="alert" viewBox="0 0 24 24">
      <circle cx="12" cy="12" r="10" fill="currentColor"/>
      <rect class="knockout" x="10.9" y="6" width="2.2" height="7.5" rx="1.1"/>
      <circle class="knockout" cx="12" cy="16.8" r="1.35"/>
    </svg>
    <svg class="warn" viewBox="0 0 24 24">
      <path d="M12 2.5 22.5 20.5H1.5Z" fill="currentColor" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>
      <rect class="knockout" x="10.9" y="8.5" width="2.2" height="6.5" rx="1.1"/>
      <circle class="knockout" cx="12" cy="17.6" r="1.3"/>
    </svg>
  </span>
  <span class="label"><span class="label-text"></span></span>
  <span class="wave">${"<i></i>".repeat(WAVE_SHAPE.length)}</span>
  <span class="orb"><svg viewBox="0 0 24 24" aria-hidden="true"><circle class="ring" cx="12" cy="12" r="6.5"/><circle class="rec-core" cx="12" cy="12" r="3"/>${Array.from(
    { length: SPOKES },
    (_, i) =>
      `<g transform="translate(12 12) rotate(${(i * 360) / SPOKES})"><line x1="${ORB_INNER}" y1="0" x2="${ORB_INNER}" y2="0"/></g>`,
  ).join("")}</svg></span>
</div>`;

// The meters are visualizers, not a scale (that is the Settings meter, with
// its gate marker): they wake at half the engine's silence gate, so the quiet
// lecture speech that streaming still transcribes moves them, and flare fully
// a few times above it. Below that floor the meter goes grey after a short
// hold (no flicker between syllables); after a longer one the pause is real
// and the island's resting orb withdraws to its red dot (.silent).
const METER_FLOOR = 0.5; // x silence_threshold
const METER_FULL = 4; // x silence_threshold
const QUIET_HOLD_MS = 260;
const SILENT_HOLD_MS = 1200;
// the island's logo introduces the wing, then folds away so a long dictation
// or a streaming session is not wearing the app icon for minutes
const LOGO_LINGER_MS = 5000;

export interface Pill {
  /** An engine `state` event. */
  onState(state: string, detail?: string): void;
  /** An engine `level` event: raw smoothed RMS. */
  setLevel(rms: number): void;
  /** config.silence_threshold: the meter is grey below it. */
  setThreshold(rms: number): void;
  /** config.overlay: when off the pill never shows. */
  setEnabled(on: boolean): void;
  /** A streaming session started (with its start time, ms epoch) / ended:
   *  the pill rests as a "● mm:ss" chip instead of hiding. */
  setRecording(on: boolean, startedAtMs?: number): void;
  readonly state: string;
}

/** Mounts the pill into `stage` (a `.pill-stage`) and returns its controls. */
export function mountPill(stage: HTMLElement): Pill {
  stage.innerHTML = PILL_HTML;
  const pill = stage.querySelector<HTMLElement>(".pill")!;
  const label = pill.querySelector<HTMLElement>(".label")!;
  const bars = Array.from(pill.querySelectorAll<HTMLElement>(".wave i"));
  const spokes = Array.from(pill.querySelectorAll<SVGLineElement>(".orb line"));
  const heights = bars.map(() => 0.12);
  const spokeLen = spokes.map(() => 0);
  let base = "IDLE";
  let level = 0;
  let threshold = DEFAULT_SILENCE_THRESHOLD;
  let lastVoiced = 0;
  let enabled = true;
  let hideTimer: number | undefined;
  let logoTimer: number | undefined;
  let recording = false;
  let recStartedAt = 0;
  const recTime = pill.querySelector<HTMLElement>(".rec-time")!;

  // one gradient can't span separate elements, so each bar gets its stop
  // (as a custom property, so the CSS can swap in grey while quiet); yasb's
  // edge_fade [10, 10]: the outer 10% of bars ease out
  bars.forEach((bar, i) => {
    const n = bars.length;
    bar.style.setProperty("--bar", cyan(1 - Math.abs(i / (n - 1) - 0.5) * 2));
    const edge = Math.min(i, n - 1 - i) / (n * 0.1);
    bar.style.opacity = String(Math.min(1, 0.3 + edge * 0.7));
  });
  spokes.forEach((spoke, i) => {
    spoke.style.setProperty("--spoke", cyan((1 + Math.cos((i / spokes.length) * Math.PI * 2)) / 2));
  });

  // Label change while visible: the old text rolls up and out, the new one
  // rolls in from below (a leaving copy is parked absolute so the new text
  // takes over the layout immediately). While hidden the text just swaps.
  function setLabel(text: string, animate: boolean) {
    const current = label.querySelector<HTMLElement>(".label-text:not(.leave)")!;
    if (current.textContent === text) return;
    for (const stale of label.querySelectorAll(".leave")) stale.remove();
    current.classList.remove("enter");
    if (!animate) {
      current.textContent = text;
      return;
    }
    current.classList.add("leave");
    const done = () => current.remove();
    // cancel: the pill went to sleep mid-roll (its rule strips animations)
    current.addEventListener("animationend", done, { once: true });
    current.addEventListener("animationcancel", done, { once: true });
    const next = document.createElement("span");
    next.className = "label-text enter";
    next.textContent = text;
    next.addEventListener("animationend", () => next.classList.remove("enter"), {
      once: true,
    });
    label.append(next);
  }

  // The pill and the label are content-sized, so a longer/shorter word would
  // snap both widths (and the centered group with them); FLIP them instead:
  // pin the old widths, then let CSS transition to the new ones. Targets are
  // measured on a transition-free clone, since the live pill is mid-morph
  // (meter still folding etc.) and would report in-between widths.
  function targetWidths(): { pill: number; label: number } {
    const ghost = pill.cloneNode(true) as HTMLElement;
    ghost.classList.add("asleep");
    ghost.style.cssText = "position:absolute;visibility:hidden;width:auto";
    ghost.querySelector<HTMLElement>(".label")!.style.width = "";
    stage.append(ghost);
    const w = {
      pill: ghost.offsetWidth,
      label: ghost.querySelector<HTMLElement>(".label")!.offsetWidth,
    };
    ghost.remove();
    return w;
  }

  pill.addEventListener("transitionend", (e) => {
    if (e.target === label && e.propertyName === "width") {
      label.style.width = ""; // back to content-sized
    } else if (e.target !== pill) {
      return;
    } else if (e.propertyName === "width") {
      pill.style.width = "";
    } else if (e.propertyName === "opacity" && !pill.classList.contains("visible")) {
      pill.classList.add("asleep"); // fade finished: halt everything inside
      level = 0; // a stale level must not drive the next appearance
    }
  });

  function render(s: string, detail: string, animate: boolean) {
    const from = { pill: pill.offsetWidth, label: label.offsetWidth };
    // pin while the content changes so nothing below can snap the widths
    pill.style.width = animate ? `${from.pill}px` : "";
    label.style.width = animate ? `${from.label}px` : "";
    pill.dataset.state = s;
    let text = LABELS[s] ?? "";
    if (s === "ERROR") {
      text = detail || "error";
      if (text.length > 42) text = text.slice(0, 41) + "…";
    }
    setLabel(text, animate);
    if (animate) {
      const to = targetWidths();
      pill.style.width = to.pill === from.pill ? "" : `${to.pill}px`;
      label.style.width = to.label === from.label ? "" : `${to.label}px`;
    }
    if (metering(s)) {
      hush(); // wear the right silence classes before the state shows
    } else {
      // the meter loop stops driving; let the bars settle to the baseline
      // (CSS lengthens the transition) rather than freeze at their last height
      pill.classList.remove("quiet", "silent");
      for (let i = 0; i < bars.length; i++) {
        heights[i] = 0.12;
        bars[i].style.transform = "scaleY(0.12)";
      }
      spokes.forEach((spoke, i) => {
        spokeLen[i] = 0;
        spoke.setAttribute("x2", String(ORB_INNER));
      });
    }
  }

  // "nothing to show": hide, unless a recording keeps the chip up
  function rest() {
    if (recording) show(base);
    else disappear();
  }

  // the recording changed or the pill was re-enabled: re-settle, unless a
  // flash is running (its timeout lands on rest()) or the state shows itself
  function settle() {
    if (hideTimer === undefined && !SHOW.has(base)) rest();
  }

  // the meter runs while listening, and while a recording rests
  function metering(s: string): boolean {
    return s === "LISTENING" || (recording && REST.has(s));
  }

  function disappear() {
    pill.classList.remove("visible");
    clearTimeout(logoTimer);
    logoTimer = undefined;
    // the logo stays folded through the exit; show() unfolds it while asleep
  }

  function show(s: string, detail = "") {
    if (pill.classList.contains("visible")) {
      render(s, detail, enabled);
      return;
    }
    // Snap the contents to the new state (asleep disables their transitions)
    // and flush before the entrance, so the pill rises already wearing it
    // instead of morphing on the way in.
    pill.classList.add("asleep");
    pill.classList.remove("logo-folded"); // every appearance opens with the logo
    render(s, detail, false);
    if (!enabled) return;
    void pill.offsetWidth;
    pill.classList.remove("asleep");
    pill.classList.add("visible");
    clearTimeout(logoTimer);
    logoTimer = window.setTimeout(() => {
      logoTimer = undefined;
      pill.classList.add("logo-folded");
    }, LOGO_LINGER_MS);
  }

  function onState(s: string, detail = "") {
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
          rest();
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
      rest(); // READY/IDLE hide; a running flash finishes first instead
    }
  }

  function setRecording(on: boolean, startedAtMs = Date.now()) {
    recording = on;
    recStartedAt = startedAtMs;
    pill.classList.toggle("recording", on);
    recTime.textContent = formatClock(on ? (Date.now() - startedAtMs) / 1000 : 0);
    settle();
  }

  setInterval(() => {
    if (recording) recTime.textContent = formatClock((Date.now() - recStartedAt) / 1000);
  }, 1000);

  // the silence classes from the level; true when the meter is quiet
  function hush(): boolean {
    const now = performance.now();
    if (level >= threshold * METER_FLOOR) lastVoiced = now;
    const quiet = now - lastVoiced > QUIET_HOLD_MS;
    pill.classList.toggle("quiet", quiet);
    pill.classList.toggle("silent", now - lastVoiced > SILENT_HOLD_MS);
    return quiet;
  }

  // meters: fast attack / slow decay with per-bar jitter; flare()'s sqrt
  // curve stretches quiet speech so the bars visibly track the voice.
  // Only the placement's meter is driven, and a quiet meter settles once.
  let quietSettled = false;
  setInterval(() => {
    if (!metering(pill.dataset.state ?? "") || !enabled || !pill.classList.contains("visible")) return;
    const quiet = hush();
    if (quiet && quietSettled) return;
    quietSettled = quiet;
    const display = quiet ? 0 : flare(level, threshold);
    if (stage.dataset.placement === "island") {
      for (let i = 0; i < spokes.length; i++) {
        const target = display * (0.35 + Math.random() * 0.75);
        spokeLen[i] = spokeLen[i] * 0.6 + Math.min(1, target) * 0.4;
        spokes[i].setAttribute("x2", (ORB_INNER + spokeLen[i] * ORB_REACH).toFixed(2));
      }
    } else {
      for (let i = 0; i < bars.length; i++) {
        const target = 0.12 + display * WAVE_SHAPE[i] * (0.4 + Math.random() * 0.8);
        heights[i] = heights[i] * 0.6 + Math.min(1, target) * 0.4;
        bars[i].style.transform = `scaleY(${heights[i].toFixed(3)})`;
      }
    }
  }, 60);

  return {
    onState,
    setLevel: (rms) => {
      level = rms;
    },
    setThreshold: (rms) => {
      threshold = rms;
    },
    setEnabled: (on) => {
      enabled = on;
      if (on) settle();
      else disappear();
    },
    setRecording,
    get state() {
      return pill.dataset.state ?? "IDLE";
    },
  };
}
