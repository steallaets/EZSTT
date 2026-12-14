import { message, selectLanguage, t, translatePage } from "./shared/i18n";
import { listen } from "@tauri-apps/api/event";
translatePage();
// Settings window: every control applies instantly (debounced 300 ms) via
// set_config; the engine hot-applies and broadcasts a `config` event that
// keeps all windows in sync. Hotkey applies on Enter/blur (typing a partial
// hotkey must not half-apply).

import {
  DEFAULT_SILENCE_THRESHOLD,
  engineRequest,
  formatClock,
  LEVEL_DISPLAY_GAIN,
  levelToTrack,
  onEngineEvent,
  quitApp,
  sessionStartedAt,
  type ConfigPayload,
  type EngineError,
  type ForwardStatus,
  type StreamEvent,
  type StreamSession,
  type StreamStatus,
} from "./shared/protocol";
import { invoke } from "@tauri-apps/api/core";
import { Dropdown } from "./shared/dropdown";
import { mountPill, type Pill } from "./shared/pill";

type Cfg = Record<string, unknown>;

const $ = <T extends HTMLElement = HTMLElement>(id: string) =>
  document.getElementById(id) as T;

const stateChip = $("engine-state");
const savedTick = $("saved-tick");
const errorBanner = $("error-banner");

const LANGUAGES = [
  ["auto", "Auto-detect"], ["en", "English"], ["de", "German"], ["fr", "French"],
  ["es", "Spanish"], ["it", "Italian"], ["pt", "Portuguese"], ["nl", "Dutch"],
  ["pl", "Polish"], ["ru", "Russian"], ["uk", "Ukrainian"], ["zh", "Chinese"],
  ["ja", "Japanese"], ["ko", "Korean"], ["ar", "Arabic"], ["hi", "Hindi"],
  ["tr", "Turkish"], ["sv", "Swedish"], ["cs", "Czech"],
] as const;

let cfg: Cfg = {};
let meterDragging = false;

/* ---- apply pipeline ------------------------------------------------------ */

let pendingPatch: Cfg = {};
let patchTimer: number | undefined;

function showSaved() {
  savedTick.classList.add("show");
  window.setTimeout(() => savedTick.classList.remove("show"), 1200);
}

let errorTimer: number | undefined;

function showError(err: EngineError | string) {
  errorBanner.textContent = message(typeof err === "string" ? err : err.message ?? String(err));
  errorBanner.classList.add("show");
  if (errorTimer !== undefined) clearTimeout(errorTimer);
  errorTimer = window.setTimeout(() => errorBanner.classList.remove("show"), 6000);
}

function save(key: string, value: unknown) {
  pendingPatch[key] = value;
  if (patchTimer !== undefined) clearTimeout(patchTimer);
  patchTimer = window.setTimeout(flushPatch, 300);
}

async function flushPatch() {
  patchTimer = undefined;
  const patch = pendingPatch;
  pendingPatch = {};
  if (Object.keys(patch).length === 0) return;
  try {
    const payload = await engineRequest<ConfigPayload>("set_config", patch);
    cfg = payload.config;
    showSaved();
  } catch (e) {
    showError(e as EngineError);
    syncControls(); // revert the UI to the engine's actual state
  }
}

/* ---- sidebar tabs ---------------------------------------------------------- */

const TAB_KEY = "ezstt.activeTab";

function activateTab(name: string) {
  if (name !== "audio" && document.querySelector("#panel-audio.active")) void stopTest();
  for (const t of document.querySelectorAll<HTMLElement>(".sidebar .tab")) {
    t.classList.toggle("active", t.dataset.tab === name);
  }
  for (const p of document.querySelectorAll<HTMLElement>(".panel")) {
    p.classList.toggle("active", p.id === `panel-${name}`);
  }
  localStorage.setItem(TAB_KEY, name);
}

for (const t of document.querySelectorAll<HTMLElement>(".sidebar .tab")) {
  t.addEventListener("click", () => activateTab(t.dataset.tab!));
}
{
  const stored = localStorage.getItem(TAB_KEY);
  activateTab(stored && document.getElementById(`panel-${stored}`) ? stored : "general");
}

/* ---- generic control builders -------------------------------------------- */

function seg(id: string, options: [string, string][], onPick: (v: string) => void) {
  const el = $(id);
  el.innerHTML = "";
  for (const [value, label] of options) {
    const b = document.createElement("button");
    b.type = "button";
    b.dataset.value = value;
    b.textContent = label;
    b.addEventListener("click", () => {
      setSeg(id, value);
      onPick(value);
    });
    el.appendChild(b);
  }
}

function setSeg(id: string, value: string) {
  for (const b of $(id).querySelectorAll("button")) {
    b.classList.toggle("active", b.dataset.value === value);
  }
}

function bindToggle(key: string) {
  const el = $<HTMLInputElement>(key);
  el.addEventListener("change", () => save(key, el.checked));
}

const sliderSetters: Record<string, (v: number) => void> = {};

function bindSlider(
  key: string,
  format: (v: number) => string,
  toConfig: (pos: number) => number = (p) => p,
  toSlider: (v: number) => number = (v) => v,
) {
  const el = $<HTMLInputElement>(key);
  const label = document.querySelector<HTMLElement>(`[data-for="${key}"]`)!;
  el.addEventListener("input", () => {
    const value = toConfig(Number(el.value));
    label.textContent = format(value);
    save(key, value);
  });
  sliderSetters[key] = (v: number) => {
    el.value = String(toSlider(v));
    label.textContent = format(v);
  };
}

/* ---- meter + speech gate -------------------------------------------------- */

const meter = $("meter");
const meterFill = $("meter-fill");
const meterMarker = $("meter-marker");
const thresholdValue = $("threshold-value");

// levels and silence_threshold are both raw RMS; levelToTrack (shared with
// the overlay's scaling) maps them onto the meter so fill and gate marker
// can never disagree with the engine's actual gating
let lastLevel = 0;

function renderThreshold() {
  const thr = Number(cfg.silence_threshold ?? DEFAULT_SILENCE_THRESHOLD);
  meterMarker.style.left = `${levelToTrack(thr) * 100}%`;
  thresholdValue.textContent = `RMS ${thr.toFixed(5)}`;
  $<HTMLInputElement>("sensitivity").value = String(-Math.log10(Math.max(0.00001, thr)));
  if (document.activeElement?.id !== "rms") $<HTMLInputElement>("rms").value = String(thr);
}

function renderLevel() {
  const thr = Number(cfg.silence_threshold ?? DEFAULT_SILENCE_THRESHOLD);
  meterFill.style.width = `${levelToTrack(lastLevel) * 100}%`;
  meterFill.classList.toggle("voiced", lastLevel > thr);
}

function meterPick(ev: PointerEvent) {
  const rect = meter.getBoundingClientRect();
  const frac = Math.max(0.02, Math.min(1, (ev.clientX - rect.left) / rect.width));
  // inverse of levelToTrack
  const thr = Math.max(0.0005, Math.min(0.125, (frac * frac) / LEVEL_DISPLAY_GAIN));
  cfg.silence_threshold = thr;
  renderThreshold();
  save("silence_threshold", thr);
}

meter.addEventListener("pointerdown", (ev) => {
  meterDragging = true;
  meter.setPointerCapture(ev.pointerId);
  meterPick(ev);
});
meter.addEventListener("pointermove", (ev) => {
  if (meterDragging) meterPick(ev);
});
meter.addEventListener("pointerup", () => (meterDragging = false));

/* ---- hotkey (apply on Enter/blur, engine validates) ----------------------- */

const hotkeyInput = $<HTMLInputElement>("hotkey");
const hotkeyError = $("hotkey-error");

// A text field that applies one config key on Enter/blur (never per
// keystroke: a half-typed value must not half-apply). `parse` turns the
// field into the value to send, or null to leave things as they are; on an
// engine error the field reverts and `onError` shows the message.
function bindCommitInput(
  input: HTMLInputElement,
  key: string,
  parse: (raw: string) => unknown | null,
  onError: (message: string) => void,
) {
  const apply = async () => {
    const value = parse(input.value.trim());
    if (value === null || value === cfg[key]) {
      input.value = String(cfg[key] ?? "");
      return;
    }
    try {
      const payload = await engineRequest<ConfigPayload>("set_config", { [key]: value });
      cfg = payload.config;
      showSaved();
    } catch (e) {
      input.value = String(cfg[key] ?? "");
      onError((e as EngineError).message);
    }
  };
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") input.blur();
  });
  input.addEventListener("blur", () => void apply());
  return apply;
}

const applyHotkey = bindCommitInput(hotkeyInput, "hotkey",
  (raw) => (raw ? raw.toLowerCase() : null),
  (message) => {
    hotkeyError.textContent = t("Hotkey") + " · " + translateError(message);
    hotkeyError.hidden = false;
  });
hotkeyInput.addEventListener("input", () => {
  hotkeyError.hidden = true;
});

// preset picker: same custom menu the dropdowns use (datalist popups can't be styled)
const hotkeyCombo = $("hotkey-combo");
const hotkeyMenu = $("hotkey-menu");
const hotkeyMenuBtn = $("hotkey-menu-btn");

function toggleHotkeyMenu(open: boolean) {
  hotkeyMenu.hidden = !open;
  hotkeyCombo.classList.toggle("open", open);
  hotkeyMenuBtn.setAttribute("aria-expanded", String(open));
}

// don't steal focus from the input: a blur here would apply half-typed text
hotkeyMenuBtn.addEventListener("pointerdown", (ev) => ev.preventDefault());
hotkeyMenu.addEventListener("pointerdown", (ev) => ev.preventDefault());

hotkeyMenuBtn.addEventListener("click", () => toggleHotkeyMenu(hotkeyMenu.hidden));
for (const opt of hotkeyMenu.querySelectorAll<HTMLElement>(".dd-option")) {
  opt.addEventListener("click", () => {
    hotkeyInput.value = opt.textContent ?? "";
    toggleHotkeyMenu(false);
    void applyHotkey();
  });
}
document.addEventListener("pointerdown", (ev) => {
  if (!hotkeyCombo.contains(ev.target as Node)) toggleHotkeyMenu(false);
});
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") toggleHotkeyMenu(false);
});

/* ---- model list ------------------------------------------------------------ */

interface ModelEntry {
  id: string;
  label: string;
  description: string;
  size_bytes: number | null;
  recommended: boolean;
  type?: string; // "whisper" | "parakeet-unified"
  status: "not_installed" | "downloading" | "installed" | "broken";
  path: string | null;
  active: boolean;
}

const fmtSize = (bytes: number | null) =>
  bytes == null ? "" :
  bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.round(bytes / 1e6)} MB`;

// per-model live download zone, updated in place by download events
const modelZones = new Map<string, HTMLElement>();

function actionButton(label: string, run: () => Promise<unknown>) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.textContent = t(label);
  btn.addEventListener("click", async (ev) => {
    ev.stopPropagation(); // buttons live inside clickable model rows
    btn.disabled = true;
    try {
      await run();
    } catch (e) {
      showError(e as EngineError);
      btn.disabled = false;
    }
    void refreshModels();
  });
  return btn;
}

const TRASH_SVG =
  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
     <path d="M3 6h18"/>
     <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/>
     <path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>
     <line x1="10" x2="10" y1="11" y2="17"/>
     <line x1="14" x2="14" y1="11" y2="17"/>
   </svg>`;

const DOWNLOAD_SVG =
  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
     <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>
     <polyline points="7 10 12 15 17 10"/>
     <line x1="12" x2="12" y1="15" y2="3"/>
   </svg>`;

const CLOSE_SVG =
  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
     <line x1="18" y1="6" x2="6" y2="18"/>
     <line x1="6" y1="6" x2="18" y2="18"/>
   </svg>`;

function iconButton(cls: string, label: string, svg: string, run: () => Promise<unknown>) {
  const btn = actionButton("", run);
  btn.className = cls;
  btn.title = t(label);
  btn.setAttribute("aria-label", t(label));
  btn.innerHTML = svg;
  return btn;
}

function askUser(question: string): Promise<boolean> {
  const dialog = $<HTMLDialogElement>("decision");
  if (dialog.open || document.hidden) return Promise.resolve(false);
  $("question").textContent = question;
  dialog.returnValue = "cancel";
  return new Promise(resolve => {
    dialog.addEventListener("close", () => {
      resolve(!document.hidden && dialog.returnValue === "accept");
    }, { once: true });
    dialog.showModal();
  });
}

const deleteButton = (id: string) =>
  iconButton("icon-danger", "Delete model", TRASH_SVG,
    async () => {
      if (await askUser(t("Delete this model from disk?") + " " + id)) {
        await engineRequest("delete_model", { id });
      }
    });

const downloadButton = (id: string) =>
  iconButton("icon-accent", "Download model", DOWNLOAD_SVG,
    async () => {
      if (await askUser(t("Internet required. Download this model from Hugging Face now?") + " " + id)) {
        await engineRequest("download_model", { id, confirmed: true });
      }
    });

async function refreshModels() {
  let models: ModelEntry[];
  try {
    models = (await engineRequest<{ models: ModelEntry[] }>("list_models")).models;
  } catch {
    return; // engine still starting
  }
  const list = $("model-list");
  list.innerHTML = "";
  modelZones.clear();
  for (const m of models) {
    const item = document.createElement("div");
    item.className = "model-item";

    // header row: name on the left, size chip / buttons / badges on the right
    const main = document.createElement("div");
    main.className = "model-main";
    item.appendChild(main);

    const name = document.createElement("div");
    name.innerHTML = `<div class="name"></div><div class="meta"></div>`;
    name.querySelector(".name")!.textContent =
      m.recommended ? `${m.label} ★` : m.label;
    name.querySelector(".meta")!.textContent =
      m.status === "installed" || m.status === "broken"
        ? (m.path ?? "") : t(m.description);
    main.appendChild(name);

    const zone = document.createElement("div");
    zone.className = "model-zone";
    main.appendChild(zone);

    // download/optimize progress gets its own full-width line under the header
    // row (hidden while empty), so it never pushes the description around
    const progress = document.createElement("div");
    progress.className = "model-progress";
    modelZones.set(m.id, progress);
    item.appendChild(progress);

    // the size chip only belongs on the settled rows; downloading rows show the
    // total inside their progress line instead
    if (m.size_bytes != null && m.status !== "downloading") {
      const size = document.createElement("span");
      size.className = "model-size";
      size.textContent = fmtSize(m.size_bytes);
      zone.appendChild(size);
    }

    if (m.status === "downloading") {
      renderProgressZone(progress, m.id); // events fill in the numbers
    } else if (m.status === "installed") {
      // the whole row is the switch control; the active row toggles off
      item.classList.add("selectable");
      if (m.active) item.classList.add("active");
      item.title = t(m.active ? "Click to unload this model" : "Use this model");
      item.addEventListener("click", async () => {
        item.classList.add("busy");
        try {
          if (m.active) await engineRequest("unload_model", {});
          else await engineRequest("select_model", { id: m.id });
          showSaved(); // the config broadcast rebuilds the list
        } catch (e) {
          showError(e as EngineError);
          item.classList.remove("busy");
        }
      });
      if (m.size_bytes != null) { // managed install → deletable, even if active
        zone.appendChild(deleteButton(m.id));
      }
    } else if (m.status === "broken") {
      const warn = document.createElement("span");
      warn.className = "badge broken";
      warn.textContent = t("⚠ failed verification");
      zone.appendChild(warn);
      zone.appendChild(actionButton("Retry", () =>
        engineRequest("verify_model", { id: m.id })));
      zone.appendChild(deleteButton(m.id));
    } else {
      item.classList.add("not-installed"); // greyed out, not selectable
      zone.appendChild(downloadButton(m.id));
    }
    list.appendChild(item);
  }
}

function renderProgressZone(zone: HTMLElement, id: string) {
  zone.innerHTML = "";
  const status = document.createElement("span");
  status.className = "muted dl-status";
  status.textContent = t("starting…");
  const bar = document.createElement("div");
  bar.className = "progress";
  bar.appendChild(document.createElement("i"));
  const cancel = iconButton("icon-muted", "Cancel download", CLOSE_SVG,
    () => engineRequest("cancel_download", { id }));
  zone.append(status, bar, cancel);
}

function onDownloadEvent(e: Record<string, unknown>) {
  const id = e.id as string;
  const phase = e.phase as string;
  const zone = modelZones.get(id);
  if (phase === "downloading") {
    if (zone && !zone.querySelector(".progress")) renderProgressZone(zone, id);
    const fill = zone?.querySelector<HTMLElement>(".progress i");
    const status = zone?.querySelector<HTMLElement>(".dl-status");
    const pct = Math.round(((e.progress as number) ?? 0) * 100);
    if (fill) fill.style.width = `${pct}%`;
    if (status) status.textContent =
      `${pct}% · ${fmtSize((e.total as number) ?? null)}`;
  } else if (phase === "verifying") {
    if (zone) {
      const secs = Math.round((e.elapsed_s as number) ?? 0);
      zone.innerHTML = "";
      const status = document.createElement("span");
      status.className = "muted dl-status";
      status.textContent = `${t("Optimizing")} ${e.device ?? "NPU"}… ${secs}s`;
      zone.appendChild(status);
    }
  } else if (phase === "done" || phase === "cancelled") {
    void refreshModels();
  } else if (phase === "error") {
    const err = e.error as EngineError | undefined;
    if (err) showError(err);
    void refreshModels();
  }
}

/* ---- populate + sync -------------------------------------------------------- */

function updateInjectionRows(isPaste: boolean) {
  $("row-restore").classList.toggle("disabled", !isPaste);
  $("row-paste-delay").classList.toggle("disabled", !isPaste);
}

function syncControls() {
  if (document.activeElement !== hotkeyInput) {
    hotkeyInput.value = String(cfg.hotkey ?? "");
  }
  setSeg("mode", String(cfg.mode ?? "hold"));
  setSeg("injection_method", String(cfg.injection_method ?? "paste"));
  setSeg("device", String(cfg.device ?? "NPU"));
  $<HTMLInputElement>("overlay").checked = cfg.overlay !== false;
  setPlacement(String(cfg.overlay_placement ?? "bottom"));
  const disabled = cfg.mic_enabled === false;
  $<HTMLInputElement>("mic_enabled").checked = !disabled;
  for (const id of ["keep_mic_open", "mic-test", "status-test", "calibrate", "stream-toggle"]) {
    $<HTMLButtonElement>(id).disabled = disabled;
  }
  $<HTMLInputElement>("keep_mic_open").checked = cfg.keep_mic_open === true;
  $<HTMLInputElement>("restore_clipboard").checked = cfg.restore_clipboard !== false;
  for (const [key, set] of Object.entries(sliderSetters)) {
    if (document.activeElement?.id !== key) {
      set(Number(cfg[key] ?? 0));
    }
  }
  micDd.value = typeof cfg.input_device === "string" ? cfg.input_device : "";
  langDd.value = String(cfg.language ?? "en");
  updateInjectionRows(cfg.injection_method !== "type");
  if (!meterDragging) renderThreshold();
  $<HTMLInputElement>("stream_save_audio").checked = cfg.stream_save_audio === true;
  $<HTMLSelectElement>("ui_language").value = String(cfg.ui_language ?? "auto");
  const offline = cfg.offline_only !== false;
  $<HTMLInputElement>("offline_only").checked = offline;
  $("privacy").textContent = t(offline ? "Offline Only" : "Network allowed");
  $<HTMLInputElement>("forward_enabled").disabled = offline;
  $<HTMLInputElement>("forward_enabled").checked = !offline && cfg.forward_enabled === true;
  $<HTMLInputElement>("forward_token").placeholder = t(cfg.token_saved ? "Token saved" : "Forward token");
  for (const key of ["forward_url", "forward_token", "forward_device"] as const) {
    const input = $<HTMLInputElement>(key);
    if (document.activeElement !== input) input.value = String(cfg[key] ?? "");
  }
  for (const row of document.querySelectorAll<HTMLElement>(".forward-row")) {
    row.classList.toggle("disabled", offline);
  }
}

let lastModelDir: string | undefined;

function applyPayload(payload: ConfigPayload) {
  if (selectLanguage(payload.locale ?? payload.config.ui_language)) {
    location.reload();
    return;
  }
  cfg = payload.config;
  $("version").textContent = `v${payload.version}`;
  $("about-version").textContent = `${t("Version")} ${payload.version}`;
  if (payload.state) setState(payload.state, "");
  syncControls();
  // the model list only changes when the active model does (installs and
  // deletions arrive as download events / explicit actions)
  if (payload.resolved?.model_dir !== lastModelDir) {
    lastModelDir = payload.resolved?.model_dir;
    void refreshModels();
  }
}

let prevState = "";

function setState(state: string, detail: string) {
  stateChip.dataset.state = state;
  stateChip.textContent = state === "ERROR" && detail ? t(state) + " · " + message(detail) : t(state);
  prevState = state;
}

/* ---- static control wiring --------------------------------------------------- */

seg("mode", [["hold", t("Hold")], ["toggle", t("Toggle")]], (v) => save("mode", v));
seg("injection_method", [["paste", t("Paste")], ["type", t("Type")]], (v) => {
  save("injection_method", v);
  updateInjectionRows(v !== "type");
});

bindToggle("overlay");
bindToggle("keep_mic_open");
bindToggle("restore_clipboard");

/* ---- overlay placement: live previews as the picker ------------------------ */

// The island is solid black to pass for part of the bar, so opacity is moot
// there.
function setPlacement(value: string) {
  for (const card of document.querySelectorAll<HTMLElement>(".placement-card")) {
    card.setAttribute("aria-checked", String(card.dataset.value === value));
  }
  $("row-overlay-opacity").classList.toggle("disabled", value === "island");
}
for (const card of document.querySelectorAll<HTMLElement>(".placement-card")) {
  const pick = () => {
    setPlacement(card.dataset.value!);
    save("overlay_placement", card.dataset.value);
  };
  card.addEventListener("click", pick);
  card.addEventListener("keydown", (ev) => {
    if (ev.key === " " || ev.key === "Enter") {
      ev.preventDefault();
      pick();
    }
  });
}

// each preview runs the real pill through a scripted dictation on loop, with
// a synthetic voice on the meter
{
  const demos: Pill[] = Array.from(
    document.querySelectorAll<HTMLElement>(".pill-stage[data-demo]"),
    (stage) => mountPill(stage),
  );
  let phase = 0;
  setInterval(() => {
    phase += 0.12;
    const talking = Math.sin(phase * 0.55) > -0.35;
    // a conversational level: a stretch above the gate, never pinned at full flare
    const level = talking ? 0.004 + Math.abs(Math.sin(phase * 3.1)) * 0.012 + Math.random() * 0.003 : 0.0015;
    for (const d of demos) d.setLevel(level);
  }, 120);
  const play = () => {
    if (document.hidden) return;
    for (const d of demos) {
      d.onState("LISTENING");
      setTimeout(() => d.onState("TRANSCRIBING"), 1700);
      setTimeout(() => {
        d.onState("INJECTED");
        d.onState("READY");
      }, 2500);
    }
  };
  setTimeout(play, 400);
  setInterval(play, 5200);
  // the mock visualizer idles like the real one (tiny dots) and stirs a little
  const viz = Array.from(document.querySelectorAll<HTMLElement>(".scene-island .viz i"));
  setInterval(() => {
    if (document.hidden) return;
    for (const b of viz) b.style.transform = `scaleY(${(0.12 + Math.random() * 0.25).toFixed(2)})`;
  }, 180);
  // camera: follow the wing's width (minus the 14px it tucks under the island)
  // so the joined hull stays centered; CSS eases the pan
  const cam = document.querySelector<HTMLElement>(".scene-island .cam");
  const wing = cam?.querySelector<HTMLElement>(".pill");
  if (cam && wing) {
    let last = "";
    setInterval(() => {
      const out = wing.classList.contains("visible") ? Math.max(0, wing.offsetWidth - 14) : 0;
      const next = `${out}px`;
      if (next !== last) {
        last = next;
        cam.style.setProperty("--wing", next);
      }
    }, 60);
  }
}

bindSlider("overlay_opacity", (v) => `${Math.round(v * 100)}%`);
bindSlider("min_speech_s", (v) => `${v.toFixed(2)} s`);
bindSlider("min_duration_s", (v) => `${v.toFixed(1)} s`);
// slider parked at the right end = no length limit (stored as 0)
{
  const maxPos = Number($<HTMLInputElement>("max_duration_s").max);
  bindSlider("max_duration_s",
    (v) => (v > 0 ? `${v.toFixed(0)} s` : "∞"),
    (pos) => (pos >= maxPos ? 0 : pos),
    (v) => (v > 0 ? v : maxPos));
}
bindSlider("paste_delay_ms", (v) => `${v.toFixed(0)} ms`);

const langDd = new Dropdown($("language"), (v) => save("language", v));
langDd.setOptions(LANGUAGES.map(([value, label]) => ({ value, label: value === "auto" ? t(label) : new Intl.DisplayNames([document.documentElement.lang], {type:"language"}).of(value) ?? label })));

const micDd = new Dropdown($("mic"), (v) =>
  save("input_device", v === "" ? null : v));

const autostart = $<HTMLInputElement>("autostart");
const autostartAdmin = $<HTMLInputElement>("autostart_admin");
// last state the shell confirmed; the checkboxes snap back to it when a
// change fails (e.g. the UAC prompt for the admin task was declined)
let autostartState = { enabled: false, admin: false };

function renderAutostart() {
  autostart.checked = autostartState.enabled;
  autostartAdmin.checked = autostartState.admin;
  $("row-autostart-admin").classList.toggle("disabled", !autostartState.enabled);
}

async function applyAutostart(enabled: boolean, admin: boolean) {
  try {
    await invoke("autostart_set", { enabled, admin });
    autostartState = { enabled, admin };
    showSaved();
  } catch (e) {
    showError(String(e));
  }
  renderAutostart();
}

autostart.addEventListener("change", () =>
  void applyAutostart(autostart.checked, autostart.checked && autostartAdmin.checked));
autostartAdmin.addEventListener("change", () =>
  void applyAutostart(autostart.checked, autostartAdmin.checked));
renderAutostart(); // grey out the admin row until autostart_get answers

$("quit").addEventListener("click", () => void quitApp());

// external links: open in the default browser, never navigate the webview
$("freepixel-link").addEventListener("click", (ev) => {
  ev.preventDefault();
  invoke("open_credits_url").catch(showError);
});
$("author-link").addEventListener("click", (ev) => {
  ev.preventDefault();
  invoke("open_author_url").catch(showError);
});
$("yasb-guide-link").addEventListener("click", (ev) => {
  ev.preventDefault();
  ev.stopPropagation(); // reading the guide must not pick the placement
  invoke("open_yasb_guide_url").catch(showError);
});

// dictation test box: the engine injects at the focused control, so the box
// needs no wiring beyond a Clear button
$("clear-test").addEventListener("click", () => {
  const box = $<HTMLTextAreaElement>("dictation-test");
  box.value = "";
  box.focus();
});

/* ---- streaming session ------------------------------------------------------ */

const streamGroup = document.querySelector<HTMLElement>(".stream-group")!;
const streamState = $("stream-state");
const streamTimer = $("stream-timer");
const streamTitle = $<HTMLInputElement>("stream-title");
const streamToggle = $<HTMLButtonElement>("stream-toggle");
const streamLive = $("stream-live");
const streamCommitted = $("stream-committed");
const streamTentative = $("stream-tentative");
const streamLast = $("stream-last");

let streamLiveNow = false;
let streamStartedAt = 0; // ms epoch, derived from stream_status.elapsed_s

function renderStream(session: StreamSession | null) {
  streamGroup.classList.toggle("live", streamLiveNow);
  streamToggle.textContent = t(streamLiveNow ? "Stop" : "Start");
  streamToggle.disabled = cfg.mic_enabled === false;
  if (streamLiveNow) {
    streamState.textContent = t("Recording") + (session?.title ? " · " + session.title : "");
    streamTimer.textContent = formatClock((Date.now() - streamStartedAt) / 1000);
  } else {
    streamState.textContent = t("Not recording");
    streamTimer.textContent = "";
  }
}

setInterval(() => {
  if (streamLiveNow) streamTimer.textContent = formatClock((Date.now() - streamStartedAt) / 1000);
}, 1000);

// The live pane shows the newest text only: the box is six lines tall and
// Blink relayouts the whole block on every change, which grows with the
// session (measured ~4 ms per update at 90 min of text, 24x less capped)
const LIVE_PANE_CHARS = 4000;
let liveText = "";       // committed text shown, capped to the tail
let liveTentative = "";

function renderLive() {
  const atBottom =
    streamLive.scrollHeight - streamLive.scrollTop - streamLive.clientHeight < 24;
  streamCommitted.textContent = liveText;
  streamTentative.textContent = liveText ? liveTentative : liveTentative.trimStart();
  streamGroup.classList.toggle("has-text", liveText.length + liveTentative.length > 0);
  if (atBottom) streamLive.scrollTop = streamLive.scrollHeight;
}

function appendLive(committed: string | null, tentative: string | null) {
  if (committed !== null) {
    // the very first piece starts with its word-boundary space; drop it
    liveText += liveText ? committed : committed.trimStart();
    if (liveText.length > LIVE_PANE_CHARS * 1.5) liveText = "…" + liveText.slice(-LIVE_PANE_CHARS);
  }
  if (tentative !== null) {
    if (tentative === liveTentative && committed === null) return; // silence: unchanged
    liveTentative = tentative;
  }
  renderLive();
}

function resetLive(text = "", tentative = "") {
  liveText = liveTentative = "";
  appendLive(text, tentative);
}

function summarize(session: StreamSession | undefined) {
  if (!session) return;
  const bits = [`${t("Saved")} · ${session.title || session.id}`];
  if (session.duration_s != null) bits.push(formatClock(session.duration_s));
  if (session.words != null) bits.push(`${session.words.toLocaleString()} ${t("words")}`);
  streamLast.textContent = bits.join(" · ") + (session.error ? ` · ${session.error}` : "");
}

function onStreamEvent(e: StreamEvent) {
  if (e.kind === "started") {
    streamLiveNow = true;
    streamStartedAt = Date.now();
    streamLast.textContent = "";
    resetLive();
    renderStream(e.session ?? null);
  } else if (e.kind === "committed") {
    appendLive(e.text ?? "", null);
  } else if (e.kind === "tentative") {
    appendLive(null, e.text ?? "");
  } else if (e.kind === "stopped" || e.kind === "error") {
    streamLiveNow = false;
    appendLive(null, "");
    renderStream(null);
    summarize(e.session);
    if (e.kind === "error" && e.message) showError(e.message);
  }
}

function applyStreamStatus(s: StreamStatus) {
  streamLiveNow = s.live;
  streamStartedAt = sessionStartedAt(s);
  resetLive(s.live ? s.text : "", s.live ? s.tentative : "");
  renderStream(s.session);
  if (!s.live) summarize(s.session ?? undefined);
  renderForward(s.forward);
}

streamToggle.addEventListener("click", async () => {
  streamToggle.disabled = true; // the stream event re-enables it
  try {
    if (streamLiveNow) {
      await engineRequest("stream_stop");
    } else {
      await engineRequest("stream_start", { title: streamTitle.value.trim() });
      streamTitle.value = "";
    }
  } catch (e) {
    showError(e as EngineError);
    streamToggle.disabled = cfg.mic_enabled === false;
  }
});
streamTitle.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && !streamLiveNow) streamToggle.click();
});

$("open-transcripts").addEventListener("click", () => {
  invoke("open_transcripts_dir").catch((e) => showError(String(e)));
});

bindToggle("stream_save_audio");

/* ---- forward to a server ---------------------------------------------------- */


bindCommitInput($<HTMLInputElement>("forward_url"), "forward_url",
  (raw) => raw.replace(/\/+$/, ""), showError);
bindCommitInput($<HTMLInputElement>("forward_token"), "forward_token", (raw) => raw || null, showError);
bindCommitInput($<HTMLInputElement>("forward_device"), "forward_device", (raw) => raw, showError);

function renderForward(f: ForwardStatus | undefined) {
  const el = $("forward-status");
  if (!f || !f.enabled || f.state === "disabled") {
    el.textContent = t("Off.");
    el.className = "";
    return;
  }
  el.textContent = t(f.state === "connected" ? "Connected" : f.state === "error" ?
    "Synchronization failed" : "Ready for next session") + " · " + f.url;
  el.className = f.state;
}

/* ---- boot -------------------------------------------------------------------- */

async function loadLists() {
  // fire both list requests up front: list_ov_devices does OpenVINO plugin
  // discovery (100-500 ms) on a cold engine and must not hold up the mic list
  const devicesDone = engineRequest<{ devices: string[] }>("list_ov_devices").then(
    (devs) => seg("device", devs.devices.map((d) => [d, d] as [string, string]),
                  (v) => save("device", v)),
    () => seg("device", [["NPU", "NPU"], ["CPU", "CPU"]], (v) => save("device", v)),
  );
  try {
    const { mics } = await engineRequest<{ mics: { name: string; default: boolean }[] }>(
      "list_mics");
    // display-only shortening: drop the trailing "(driver/host API)" blurb, but
    // fall back to the full name when two mics would collapse to the same label
    // (option values must stay raw; the engine matches config by substring)
    const stripParen = (n: string) => {
      const s = n.replace(/\s*\([^()]*\)\s*$/, "").trim();
      return s.length >= 3 ? s : n;
    };
    const shorts = mics.map((m) => stripParen(m.name));
    const label = (i: number) =>
      shorts.some((s, j) => j !== i && s.toLowerCase() === shorts[i].toLowerCase())
        ? mics[i].name : shorts[i];
    const missing = typeof cfg.input_device === "string" && !mics.some(m => m.name === cfg.input_device);
    micDd.setOptions([
      ...(missing ? [{ value: String(cfg.input_device), label: t("Unavailable") + " · " + cfg.input_device }] : []),
      { value: "", label: t("(system default)") },
      ...mics.map((m, i) => ({
        value: m.name,
        label: m.default ? `${label(i)} · ${t("(default)")}` : label(i),
      })),
    ]);
  } catch { /* retried implicitly on next config event */ }
  await devicesDone; // syncControls after us re-applies the seg selection
}

function setPreview(on: boolean) {
  if (!on) void stopTest();
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    const dialog = $<HTMLDialogElement>("decision");
    if (dialog.open) dialog.close("cancel");
    setPreview(false);
  }
});

onEngineEvent((e) => {
  if (e.event === "capture") {
    $("capture").textContent = t(e.active ? "Mic active" : "Mic closed");
  } else if (e.event === "state") {
    const wasLoading = prevState === "LOADING";
    setState(e.state as string, (e.detail as string) ?? "");
    if (e.state === "ERROR" && e.detail) showError(String(e.detail));
    if (e.state === "READY" && wasLoading) {
      void refreshModels(); // a model swap actually finished
    }
  } else if (e.event === "level") {
    if (!document.hidden) {
      if (collect && typeof e.rms === "number") collect.push(e.rms);
      lastLevel = (e.value as number) ?? 0;
      renderLevel();
    }
  } else if (e.event === "config") {
    applyPayload(e as unknown as ConfigPayload);
  } else if (e.event === "download") {
    onDownloadEvent(e);
  } else if (e.event === "stream") {
    onStreamEvent(e as StreamEvent);
  } else if (e.event === "forward") {
    renderForward(e as unknown as ForwardStatus);
  }
});

void (async () => {
  // engine-independent bits first: level preview + the autostart toggles (a
  // registry read + a task query) must not wait behind the slower device
  // probes below
  invoke<{ enabled: boolean; admin: boolean }>("autostart_get").then(
    (s) => { autostartState = s; renderAutostart(); },
    () => { /* leave both off */ });
  try {
    // config first: it populates every control except the mic/device lists
    applyPayload(await engineRequest<ConfigPayload>("get_config"));
  } catch { /* config event will arrive when the engine is up */ }
  // a recording may already be running (window reopened mid-session)
  engineRequest<StreamStatus>("stream_status").then(applyStreamStatus, () => {});
  await loadLists();
  syncControls(); // mic/device options exist now; re-apply the selection
})();

const translateError = message;
for (const key of ["mic_enabled", "offline_only", "forward_enabled"]) {
  $<HTMLInputElement>(key).onchange = async () => {
    const checked = $<HTMLInputElement>(key).checked;
    if (key === "mic_enabled" && !checked) await stopTest();
    if (patchTimer !== undefined) clearTimeout(patchTimer);
    pendingPatch[key] = checked;
    await flushPatch();
  };
}
$("ui_language").onchange = () => save("ui_language", $<HTMLSelectElement>("ui_language").value);
$("clear-token").onclick = () => save("forward_token", "");
$("refresh-mics").onclick = async () => { await loadLists(); syncControls(); };
$("reset-mic").onclick = async () => {
  await stopTest();
  for (const [key, value] of Object.entries({input_device:null, silence_threshold:0.0045,
    min_speech_s:0.2, min_duration_s:0.3, max_duration_s:0, keep_mic_open:false})) save(key, value);
};
function threshold(value: number) {
  if (Number.isFinite(value) && value >= 0 && value <= 1) {
    cfg.silence_threshold = value;
    renderThreshold();
    save("silence_threshold", value);
  }
}
$("sensitivity").oninput = () => threshold(Number((10 ** -$<HTMLInputElement>("sensitivity").valueAsNumber).toFixed(5)));
$("rms").onchange = () => threshold($<HTMLInputElement>("rms").valueAsNumber);

let testing = false;
let generation = 0;
let collect: number[] | undefined;
async function stopTest() {
  generation++;
  collect = undefined;
  $("calibration").textContent = "";
  if (testing) {
    testing = false;
    await engineRequest("mic_preview", {on:false}).catch(showError);
  }
  $("mic-test").textContent = t("Test microphone");
  lastLevel = 0;
  renderLevel();
}
async function testMic(calibrate: boolean) {
  if (testing) return stopTest();
  testing = true;
  const run = ++generation;
  $("mic-test").textContent = t("Stop test");
  try {
    await engineRequest("mic_preview", {on:true});
    if (run !== generation) return;
    if (!calibrate) {
      window.setTimeout(() => { if (generation === run) void stopTest(); }, 15000);
      return;
    }
    const measure = async (prompt: string, ms: number) => {
      $("calibration").textContent = t(prompt);
      const samples: number[] = [];
      collect = samples;
      await new Promise(resolve => window.setTimeout(resolve, ms));
      return samples;
    };
    const noise = await measure("Stay quiet for 3 seconds…", 3000);
    if (generation !== run) return;
    const speech = await measure("Speak a phrase for 5 seconds…", 5000);
    if (generation !== run) return;
    await stopTest();
    const result = await engineRequest<{threshold:number}>("calibrate", {noise, speech});
    if (!document.hidden && generation === run + 1 &&
        await askUser(t("Apply RMS threshold") + " " + result.threshold + "?")) threshold(result.threshold);
  } catch (e) {
    if (generation === run) await stopTest();
    showError(e as EngineError);
  }
}
$("mic-test").onclick = () => void testMic(false);
$("calibrate").onclick = () => void testMic(true);
$("status-test").onclick = () => { activateTab("audio"); void testMic(false); };
$("restart").onclick = () => invoke("restart_engine").catch(showError);
document.querySelectorAll<HTMLElement>("[data-folder]").forEach(btn => {
  btn.onclick = () => invoke("open_folder", {kind:btn.dataset.folder}).catch(showError);
});
async function takeTab() { const tab = await invoke<string | null>("take_tab"); if (tab) activateTab(tab); }
void listen("settings-tab", takeTab).then(takeTab);
const fields: Record<string,string> = {
  version:"Version", model:"Model", device:"Processor", state:"Engine", mic:"Microphone",
  active:"Capture", duration:"Duration (s)", inference:"Inference (s)", latency:"Latency (s)",
  loading:"Loading", offline:"Offline Only", error:"Last error"
};
async function diagnostics() {
  if (document.hidden) return;
  try {
    const data = await engineRequest<Record<string,unknown>>("diagnostics");
    $("capture").textContent = t(data.active ? "Mic active" : "Mic closed");
    $("mic-info").textContent = String(data.mic ?? t("Unavailable"));
    const rows = Object.entries(fields).map(([key, label]) => {
      const row = document.createElement("div");
      row.className = "row";
      const keyEl = document.createElement("label");
      keyEl.textContent = t(label);
      const value = document.createElement("span");
      const v = data[key];
      value.textContent = typeof v === "boolean" ? t(v ? "Yes" : "No") :
        key === "error" ? message(String(v ?? "—")) : t(String(v ?? "—"));
      row.append(keyEl, value);
      return row;
    });
    $("diagnostics").replaceChildren(...rows);
  } catch { $("capture").textContent = "—"; }
}
setInterval(diagnostics, 1000);
void diagnostics();
