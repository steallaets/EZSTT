//! The status overlay window.
//!
//! Behavioral contract inherited from the tkinter overlay (hard-won):
//! the OS window is shown exactly once, positioned bottom-center (or docked
//! to the top edge in "island" placement), made click-through and
//! non-activating, and NEVER hidden, focused, or navigated afterwards; it
//! only moves through reassert() (same non-activating SetWindowPos). All
//! visible show/hide is CSS opacity inside the webview. Anything else lets
//! the window steal focus from the app being dictated into, which eats the
//! injected text.
//!
//! The one exception is the liveness watchdog at the bottom: when the
//! WebView2 *content* is dead (its browser process died, or never navigated
//! during an elevated logon start - app.log then shows "window shown" and
//! never "page load started"), the window is a permanently invisible shell
//! that reassert() cannot heal: dictation works, the pill never shows, only
//! an app restart fixed it. Destroying and rebuilding the window is
//! equivalent to that restart, so the contract applies per window
//! *instance*; rebuilds are gated to non-capturing states so focus can never
//! be disturbed mid-dictation.
//!
//! Every instance gets a FRESH label ("overlay", "overlay-2", ...). Reusing
//! "overlay" failed on all 20 rebuild attempts across four 1.1.2 logon
//! incidents: tauri 2.11 kept the dead webview registered under its label
//! after destroy() had removed the HWND, so each rebuild died with "a
//! webview with label `overlay` already exists". Nothing outside this module
//! may name the label - go through [`window`].

use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU8, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};
use tauri::webview::PageLoadEvent;
use tauri::{
    AppHandle, LogicalPosition, Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder,
    WindowEvent,
};
use webview2_com::Microsoft::Web::WebView2::Win32::{
    ICoreWebView2ProcessFailedEventArgs2, COREWEBVIEW2_PROCESS_FAILED_KIND,
    COREWEBVIEW2_PROCESS_FAILED_KIND_BROWSER_PROCESS_EXITED,
    COREWEBVIEW2_PROCESS_FAILED_KIND_GPU_PROCESS_EXITED,
    COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED,
    COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_UNRESPONSIVE,
    COREWEBVIEW2_PROCESS_FAILED_KIND_UTILITY_PROCESS_EXITED, COREWEBVIEW2_PROCESS_FAILED_REASON,
    COREWEBVIEW2_PROCESS_FAILED_REASON_CRASHED, COREWEBVIEW2_PROCESS_FAILED_REASON_LAUNCH_FAILED,
    COREWEBVIEW2_PROCESS_FAILED_REASON_OUT_OF_MEMORY,
    COREWEBVIEW2_PROCESS_FAILED_REASON_PROFILE_DELETED,
    COREWEBVIEW2_PROCESS_FAILED_REASON_TERMINATED, COREWEBVIEW2_PROCESS_FAILED_REASON_UNEXPECTED,
    COREWEBVIEW2_PROCESS_FAILED_REASON_UNRESPONSIVE,
};
use webview2_com::ProcessFailedEventHandler;
use windows_core::Interface;

use crate::applog;

pub const WIDTH: f64 = 360.0;
pub const HEIGHT: f64 = 72.0;
const BOTTOM_MARGIN: f64 = 64.0;

/// Where the window docks, from config.overlay_placement: the bottom-center
/// pill, or "island" - a wing of a YASB adaptive bar's center island, drawn
/// by the page (shared/pill.css) and docked flush with the top edge so its
/// right end sits ISLAND_INNER_EDGE px from screen center: 14 px under the
/// left corner of the 125 px-wide visualizer island the README's yasb config
/// produces (62.5 half-width - 14 overlap, rounded). The page keeps
/// ISLAND_FILLET px of window free on the left for the rail curve.
const PLACEMENT_BOTTOM: u8 = 0;
const PLACEMENT_ISLAND: u8 = 1;
const ISLAND_INNER_EDGE: f64 = -48.0;
const ISLAND_FILLET: f64 = 16.0;
static PLACEMENT: AtomicU8 = AtomicU8::new(PLACEMENT_BOTTOM);

/// Fed from engine.rs on every config event. Returns true when the
/// placement changed, so the caller reasserts the position (main thread).
pub fn set_placement(placement: &str) -> bool {
    let code = if placement == "island" { PLACEMENT_ISLAND } else { PLACEMENT_BOTTOM };
    let changed = PLACEMENT.swap(code, Ordering::SeqCst) != code;
    if changed {
        applog::log(&format!("overlay placement: {placement}"));
    }
    changed
}

// raw user32 bindings: avoids pulling the whole `windows` crate for two calls
#[link(name = "user32")]
extern "system" {
    fn GetWindowLongPtrW(hwnd: isize, index: i32) -> isize;
    fn SetWindowLongPtrW(hwnd: isize, index: i32, value: isize) -> isize;
}
const GWL_EXSTYLE: i32 = -20;
const WS_EX_NOACTIVATE: isize = 0x0800_0000;
const WS_EX_TOOLWINDOW: isize = 0x0000_0080;
const WS_EX_APPWINDOW: isize = 0x0004_0000;

/// Instance counter behind the labels; the live label is the one the
/// watchdog pings and reassert() heals.
static GENERATION: AtomicU32 = AtomicU32::new(0);
static LIVE_LABEL: Mutex<String> = Mutex::new(String::new());

fn live_label() -> String {
    LIVE_LABEL.lock().unwrap().clone()
}

/// The current overlay window, if one exists.
pub fn window(app: &AppHandle) -> Option<WebviewWindow> {
    app.get_webview_window(&live_label())
}

pub fn create_overlay(app: &AppHandle) -> tauri::Result<()> {
    let generation = GENERATION.fetch_add(1, Ordering::SeqCst) + 1;
    let label = if generation == 1 {
        "overlay".to_string()
    } else {
        format!("overlay-{generation}")
    };

    let page_label = label.clone();
    let win = WebviewWindowBuilder::new(app, &label, WebviewUrl::App("overlay.html".into()))
        .title("EZSTT overlay")
        .inner_size(WIDTH, HEIGHT)
        .transparent(true)
        .decorations(false)
        .shadow(false)
        .always_on_top(true)
        .skip_taskbar(true)
        .resizable(false)
        .maximizable(false)
        .minimizable(false)
        .closable(false)
        .focused(false)
        .focusable(false)
        .visible(false)
        .on_page_load(move |_, payload| {
            // page-load telemetry: "started but never finished" (or neither)
            // in app.log pins a failure on WebView2 init, not our state flow
            let stage = match payload.event() {
                PageLoadEvent::Started => "started",
                PageLoadEvent::Finished => "finished",
            };
            applog::log(&format!("{page_label} page load {stage}"));
        })
        .build()?;

    // From here on this instance is the one that counts; pongs from a
    // superseded instance are ignored (see overlay_pong).
    *LIVE_LABEL.lock().unwrap() = label.clone();
    ALIVE.store(false, Ordering::SeqCst);
    PROCESS_DEAD.store(false, Ordering::SeqCst);
    MISSED_PONGS.store(0, Ordering::SeqCst);

    let destroyed_label = label.clone();
    win.on_window_event(move |event| {
        if let WindowEvent::Destroyed = event {
            applog::log(&format!("{destroyed_label} window destroyed"));
        }
    });
    watch_process_failures(&win, &label);

    if !position(app, &win) {
        // seen at early-logon starts; reassert() repositions on the first
        // state event once the desktop is up
        applog::log("overlay: no primary monitor yet, position deferred");
    }

    win.set_ignore_cursor_events(true)?; // WS_EX_TRANSPARENT|LAYERED: click-through

    win.show()?; // shown exactly once; the webview starts fully transparent

    // No activation, no Alt-Tab/taskbar presence. Applied AFTER the single
    // show(): Tao rewrites GWL_EXSTYLE during show(), which silently clobbers
    // any bits set before it (verified: NOACTIVATE was lost when set
    // pre-show). The window is never re-shown, so this now sticks.
    if let Ok(hwnd) = win.hwnd() {
        apply_exstyle(hwnd.0 as isize);
    }
    applog::log(&format!("{label} window shown"));
    Ok(())
}

/// Bottom-center of the primary monitor just above the taskbar, or flush
/// with its top edge for the island placement. Returns false when no
/// primary monitor is known (early logon).
fn position(app: &AppHandle, win: &WebviewWindow) -> bool {
    if let Ok(Some(monitor)) = app.primary_monitor() {
        let scale = monitor.scale_factor();
        let size = monitor.size().to_logical::<f64>(scale);
        let pos = monitor.position().to_logical::<f64>(scale);
        let island = PLACEMENT.load(Ordering::SeqCst) == PLACEMENT_ISLAND;
        let center = pos.x + size.width / 2.0;
        let (x, y) = if island {
            // the wing's right end at the inner edge, fillet margin on the right
            (center + ISLAND_INNER_EDGE + ISLAND_FILLET - WIDTH, pos.y)
        } else {
            (center - WIDTH / 2.0, pos.y + size.height - HEIGHT - BOTTOM_MARGIN)
        };
        let _ = win.set_position(LogicalPosition::new(x, y));
        true
    } else {
        false
    }
}

fn apply_exstyle(hwnd: isize) {
    unsafe {
        let style = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        SetWindowLongPtrW(
            hwnd,
            GWL_EXSTYLE,
            (style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW) & !WS_EX_APPWINDOW,
        );
    }
}

/// Re-assert geometry, z-order, and window styles. Display-mode changes
/// (fullscreen games switching resolution, sleep/resume, monitor hotplug)
/// can strand the window off-screen or drop its topmost bit, leaving the
/// pill "enabled but never visible" until an app restart. Called on every
/// engine state transition (from the main thread - the getters below
/// rendezvous with the event loop); each call is a no-op-shaped
/// SetWindowPos when healthy. Deliberately never shows/hides/focuses the
/// window (see contract above); all calls are non-activating
/// (WS_EX_NOACTIVATE is re-applied last, after any Tao call that might
/// rewrite GWL_EXSTYLE).
pub fn reassert(app: &AppHandle) {
    let Some(win) = window(app) else {
        return;
    };
    position(app, &win);
    let _ = win.set_always_on_top(true);
    let _ = win.set_ignore_cursor_events(true);
    if let Ok(hwnd) = win.hwnd() {
        apply_exstyle(hwnd.0 as isize);
    }
}

// ---------------------------------------------------------------------------
// Liveness watchdog (see module doc). The overlay page installs
// `window.__ezstt_ping` which answers over the invoke bridge; a pong proves
// JS is actually executing inside the webview. Consecutive silent pings - or
// WebView2 reporting its browser/renderer process gone - mean the content is
// dead and the window gets rebuilt: the in-process equivalent of the app
// restart that used to be the only cure.

static MISSED_PONGS: AtomicU32 = AtomicU32::new(0);
static CAPTURING: AtomicBool = AtomicBool::new(false);
/// WebView2 reported the browser or renderer process gone (fatal kinds only).
static PROCESS_DEAD: AtomicBool = AtomicBool::new(false);
/// The live instance has answered at least one ping.
static ALIVE: AtomicBool = AtomicBool::new(false);
/// Rebuilds since the last instance that answered; a pong resets it.
static FAILED_REBUILDS: AtomicU32 = AtomicU32::new(0);

const PING_INTERVAL: Duration = Duration::from_secs(5);
const STARTUP_GRACE: Duration = Duration::from_secs(10); // logon CPU storm
const DEAD_AFTER_MISSES: u32 = 4; // 20 s of silence
const MAX_REBUILDS: u32 = 8; // consecutive dead rebuilds; a machine with
                             // WebView2 truly broken must not rebuild forever
const REBUILD_BACKOFF: Duration = Duration::from_secs(20); // doubles per failure
const REBUILD_BACKOFF_MAX: Duration = Duration::from_secs(300);

#[tauri::command]
pub fn overlay_pong(webview: tauri::Webview) {
    if webview.label() != live_label() {
        return; // a superseded instance still answering is not evidence of life
    }
    MISSED_PONGS.store(0, Ordering::SeqCst);
    if !ALIVE.swap(true, Ordering::SeqCst) {
        applog::log(&format!("{} answering pings", webview.label()));
        FAILED_REBUILDS.store(0, Ordering::SeqCst);
    }
}

/// Fed from engine.rs on every state transition (the stream that drives
/// reassert) so a rebuild can never happen while the mic is hot: creating a
/// WebView2 window is the one operation we can't prove non-activating.
pub fn note_state(state: &str) {
    CAPTURING.store(
        matches!(state, "LISTENING" | "TRANSCRIBING"),
        Ordering::SeqCst,
    );
}

pub fn spawn_watchdog(app: AppHandle) {
    std::thread::spawn(move || {
        std::thread::sleep(STARTUP_GRACE);
        let mut retry_after = Instant::now();
        loop {
            std::thread::sleep(PING_INTERVAL);
            let missed = MISSED_PONGS.fetch_add(1, Ordering::SeqCst) + 1;
            if let Some(win) = window(&app) {
                // eval is fire-and-forget and thread-safe; a dead webview
                // just swallows it
                let _ = win.eval("window.__ezstt_ping && window.__ezstt_ping()");
            }
            let process_dead = PROCESS_DEAD.load(Ordering::SeqCst);
            let silent = missed >= DEAD_AFTER_MISSES
                && MISSED_PONGS.load(Ordering::SeqCst) != 0; // else a late pong just landed
            if !(process_dead || silent)
                || CAPTURING.load(Ordering::SeqCst)
                || Instant::now() < retry_after
            {
                continue;
            }
            let n = FAILED_REBUILDS.fetch_add(1, Ordering::SeqCst) + 1;
            if n > MAX_REBUILDS {
                applog::log(&format!(
                    "overlay webview still dead after {MAX_REBUILDS} rebuilds; giving up (restart EZSTT)"
                ));
                return;
            }
            let backoff = (REBUILD_BACKOFF * (1 << (n - 1))).min(REBUILD_BACKOFF_MAX);
            retry_after = Instant::now() + backoff;
            applog::log(&format!(
                "{} {} - rebuilding ({n}/{MAX_REBUILDS}, next retry after {}s)",
                live_label(),
                if process_dead {
                    "webview process gone".to_string()
                } else {
                    format!(
                        "webview unresponsive for {}s",
                        PING_INTERVAL.as_secs() * DEAD_AFTER_MISSES as u64
                    )
                },
                backoff.as_secs()
            ));
            let h = app.clone();
            let _ = app.run_on_main_thread(move || rebuild(&h));
            // fresh grace for the new instance (create_overlay resets these
            // too; both writers store the same values)
            MISSED_PONGS.store(0, Ordering::SeqCst);
            PROCESS_DEAD.store(false, Ordering::SeqCst);
        }
    });
}

/// Main thread only. The replacement is created BEFORE the dead instance is
/// destroyed: creation is the step that can fail, and a window count of zero
/// makes tauri request app exit (main.rs vetoes that, belt and braces).
fn rebuild(app: &AppHandle) {
    let stale = window(app);
    match create_overlay(app) {
        Ok(()) => {
            if let Some(stale) = stale {
                let label = stale.label().to_string();
                match stale.destroy() {
                    Ok(()) => applog::log(&format!("{label} destroy requested")),
                    Err(e) => applog::log(&format!("{label} destroy failed: {e}")),
                }
            }
        }
        Err(e) => applog::log(&format!("overlay rebuild failed: {e}")),
    }
}

/// WebView2's own verdict on its process tree, with kind/exit code/reason
/// (1.1.2 logs could only say "no page load ever started"). A dead browser
/// or renderer process also marks the content dead so the watchdog rebuilds
/// on its next tick instead of waiting out four silent pings; GPU/utility
/// process exits recover on their own and are only logged.
fn watch_process_failures(win: &WebviewWindow, label: &str) {
    let label = label.to_string();
    let _ = win.with_webview(move |webview| {
        let core = match unsafe { webview.controller().CoreWebView2() } {
            Ok(core) => core,
            Err(e) => {
                applog::log(&format!("{label}: no CoreWebView2 to watch: {e}"));
                return;
            }
        };
        let event_label = label.clone();
        let handler = ProcessFailedEventHandler::create(Box::new(move |_, args| {
            let Some(args) = args else {
                return Ok(());
            };
            let mut kind = COREWEBVIEW2_PROCESS_FAILED_KIND(-1);
            unsafe { args.ProcessFailedKind(&mut kind)? };
            let mut detail = String::new();
            if let Ok(args2) = args.cast::<ICoreWebView2ProcessFailedEventArgs2>() {
                let mut exit_code = 0i32;
                let mut reason = COREWEBVIEW2_PROCESS_FAILED_REASON(-1);
                unsafe {
                    let _ = args2.ExitCode(&mut exit_code);
                    let _ = args2.Reason(&mut reason);
                }
                detail = format!(", exit code {exit_code}, {}", reason_name(reason));
            }
            let fatal = matches!(
                kind,
                COREWEBVIEW2_PROCESS_FAILED_KIND_BROWSER_PROCESS_EXITED
                    | COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED
            );
            applog::log(&format!(
                "{event_label} webview process failed: {}{detail}{}",
                kind_name(kind),
                if fatal { " - content dead" } else { "" }
            ));
            if fatal {
                PROCESS_DEAD.store(true, Ordering::SeqCst);
            }
            Ok(())
        }));
        let mut token = 0i64;
        if let Err(e) = unsafe { core.add_ProcessFailed(&handler, &mut token) } {
            applog::log(&format!("{label}: could not watch webview process failures: {e}"));
        }
    });
}

fn kind_name(kind: COREWEBVIEW2_PROCESS_FAILED_KIND) -> String {
    match kind {
        COREWEBVIEW2_PROCESS_FAILED_KIND_BROWSER_PROCESS_EXITED => "browser process exited".into(),
        COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED => "renderer exited".into(),
        COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_UNRESPONSIVE => "renderer unresponsive".into(),
        COREWEBVIEW2_PROCESS_FAILED_KIND_GPU_PROCESS_EXITED => "GPU process exited".into(),
        COREWEBVIEW2_PROCESS_FAILED_KIND_UTILITY_PROCESS_EXITED => "utility process exited".into(),
        other => format!("kind {}", other.0),
    }
}

fn reason_name(reason: COREWEBVIEW2_PROCESS_FAILED_REASON) -> String {
    match reason {
        COREWEBVIEW2_PROCESS_FAILED_REASON_UNEXPECTED => "reason unexpected".into(),
        COREWEBVIEW2_PROCESS_FAILED_REASON_UNRESPONSIVE => "unresponsive".into(),
        COREWEBVIEW2_PROCESS_FAILED_REASON_TERMINATED => "terminated".into(),
        COREWEBVIEW2_PROCESS_FAILED_REASON_CRASHED => "crashed".into(),
        COREWEBVIEW2_PROCESS_FAILED_REASON_LAUNCH_FAILED => "launch failed".into(),
        COREWEBVIEW2_PROCESS_FAILED_REASON_OUT_OF_MEMORY => "out of memory".into(),
        COREWEBVIEW2_PROCESS_FAILED_REASON_PROFILE_DELETED => "profile deleted".into(),
        other => format!("reason {}", other.0),
    }
}
