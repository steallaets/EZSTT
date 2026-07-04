// Settings window: every control applies instantly (debounced 300 ms) via
// set_config; the engine hot-applies and broadcasts a `config` event that
// keeps all windows in sync. Hotkey applies on Enter/blur (typing a partial
// hotkey must not half-apply).

import {
  engineRequest,
  LEVEL_DISPLAY_GAIN,
  levelToTrack,
  onEngineEvent,
  quitApp,
  type ConfigPayload,
  type EngineError,
} from "./shared/protocol";
import { invoke } from "@tauri-apps/api/core";
import { Dropdown } from "./shared/dropdown";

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
  errorBanner.textContent = typeof err === "string" ? err : err.message;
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
  const thr = Number(cfg.silence_threshold ?? 0.0045);
  meterMarker.style.left = `${levelToTrack(thr) * 100}%`;
  thresholdValue.textContent = `gate: ${thr.toFixed(4)} rms`;
}

function renderLevel() {
  const thr = Number(cfg.silence_threshold ?? 0.0045);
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

async function applyHotkey() {
  const spec = hotkeyInput.value.trim().toLowerCase();
  if (!spec || spec === cfg.hotkey) return;
  try {
    const payload = await engineRequest<ConfigPayload>("set_config", { hotkey: spec });
    cfg = payload.config;
    hotkeyError.hidden = true;
    showSaved();
  } catch (e) {
    hotkeyError.textContent = (e as EngineError).message;
    hotkeyError.hidden = false;
  }
}

hotkeyInput.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") hotkeyInput.blur();
});
hotkeyInput.addEventListener("blur", () => void applyHotkey());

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
  type?: string; // "whisper" | "parakeet-tdt"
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
  btn.textContent = label;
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
  btn.title = label;
  btn.setAttribute("aria-label", label);
  btn.innerHTML = svg;
  return btn;
}

const deleteButton = (id: string) =>
  iconButton("icon-danger", "Delete model", TRASH_SVG,
    () => engineRequest("delete_model", { id }));

const downloadButton = (id: string) =>
  iconButton("icon-accent", "Download model", DOWNLOAD_SVG,
    () => engineRequest("download_model", { id }));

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
        ? (m.path ?? "") : m.description;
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
      item.title = m.active ? "Click to unload this model" : "Use this model";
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
      warn.textContent = "⚠ failed verification";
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
  status.textContent = "starting…";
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
      `${pct}% of ${fmtSize((e.total as number) ?? null)}`;
  } else if (phase === "verifying") {
    if (zone) {
      const secs = Math.round((e.elapsed_s as number) ?? 0);
      zone.innerHTML = "";
      const status = document.createElement("span");
      status.className = "muted dl-status";
      status.textContent = `optimizing for ${e.device ?? "NPU"} (one time)… ${secs}s`;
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
  $<HTMLInputElement>("keep_mic_open").checked = cfg.keep_mic_open !== false;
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
}

let lastModelDir: string | undefined;

function applyPayload(payload: ConfigPayload) {
  cfg = payload.config;
  $("version").textContent = `v${payload.version}`;
  $("about-version").textContent = `Version ${payload.version}`;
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
  stateChip.textContent = detail ? `${state} — ${detail}` : state;
  prevState = state;
}

/* ---- static control wiring --------------------------------------------------- */

seg("mode", [["hold", "Hold"], ["toggle", "Toggle"]], (v) => save("mode", v));
seg("injection_method", [["paste", "Paste"], ["type", "Type"]], (v) => {
  save("injection_method", v);
  updateInjectionRows(v !== "type");
});

bindToggle("overlay");
bindToggle("keep_mic_open");
bindToggle("restore_clipboard");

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
langDd.setOptions(LANGUAGES.map(([value, label]) => ({ value, label })));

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
  invoke("open_credits_url").catch(() => {});
});
$("author-link").addEventListener("click", (ev) => {
  ev.preventDefault();
  invoke("open_author_url").catch(() => {});
});

// dictation test box: the engine injects at the focused control, so the box
// needs no wiring beyond a Clear button
$("clear-test").addEventListener("click", () => {
  const box = $<HTMLTextAreaElement>("dictation-test");
  box.value = "";
  box.focus();
});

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
    // (option values must stay raw — the engine matches config by substring)
    const stripParen = (n: string) => {
      const s = n.replace(/\s*\([^()]*\)\s*$/, "").trim();
      return s.length >= 3 ? s : n;
    };
    const shorts = mics.map((m) => stripParen(m.name));
    const label = (i: number) =>
      shorts.some((s, j) => j !== i && s.toLowerCase() === shorts[i].toLowerCase())
        ? mics[i].name : shorts[i];
    micDd.setOptions([
      { value: "", label: "(system default)" },
      ...mics.map((m, i) => ({
        value: m.name,
        label: m.default ? `${label(i)} (default)` : label(i),
      })),
    ]);
  } catch { /* retried implicitly on next config event */ }
  await devicesDone; // syncControls after us re-applies the seg selection
}

function setPreview(on: boolean) {
  engineRequest("mic_preview", { on }).catch(() => {});
}

document.addEventListener("visibilitychange", () => {
  setPreview(!document.hidden);
});

onEngineEvent((e) => {
  if (e.event === "state") {
    const wasLoading = prevState === "LOADING";
    setState(e.state as string, (e.detail as string) ?? "");
    if (e.state === "READY" && wasLoading) {
      void refreshModels(); // a model swap actually finished
    }
  } else if (e.event === "level") {
    if (!document.hidden) {
      lastLevel = (e.value as number) ?? 0;
      renderLevel();
    }
  } else if (e.event === "config") {
    applyPayload(e as unknown as ConfigPayload);
  } else if (e.event === "download") {
    onDownloadEvent(e);
  }
});

void (async () => {
  // engine-independent bits first: level preview + the autostart toggles (a
  // registry read + a task query) must not wait behind the slower device
  // probes below
  setPreview(!document.hidden);
  invoke<{ enabled: boolean; admin: boolean }>("autostart_get").then(
    (s) => { autostartState = s; renderAutostart(); },
    () => { /* leave both off */ });
  try {
    // config first: it populates every control except the mic/device lists
    applyPayload(await engineRequest<ConfigPayload>("get_config"));
  } catch { /* config event will arrive when the engine is up */ }
  await loadLists();
  syncControls(); // mic/device options exist now; re-apply the selection
})();
