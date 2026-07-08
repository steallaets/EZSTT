//! The status overlay window.
//!
//! Behavioral contract inherited from the tkinter overlay (hard-won):
//! the OS window is shown exactly once, positioned bottom-center, made
//! click-through and non-activating, and NEVER hidden, moved, focused, or
//! navigated afterwards. All visible show/hide is CSS opacity inside the
//! webview. Anything else lets the window steal focus from the app being
//! dictated into, which eats the injected text.

use tauri::{AppHandle, LogicalPosition, Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

pub const WIDTH: f64 = 360.0;
pub const HEIGHT: f64 = 72.0;
const BOTTOM_MARGIN: f64 = 64.0;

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

pub fn create_overlay(app: &AppHandle) -> tauri::Result<()> {
    let win = WebviewWindowBuilder::new(app, "overlay", WebviewUrl::App("overlay.html".into()))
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
        .build()?;

    position_bottom_center(app, &win);

    win.set_ignore_cursor_events(true)?; // WS_EX_TRANSPARENT|LAYERED: click-through

    win.show()?; // shown exactly once; the webview starts fully transparent

    // No activation, no Alt-Tab/taskbar presence. Applied AFTER the single
    // show(): Tao rewrites GWL_EXSTYLE during show(), which silently clobbers
    // any bits set before it (verified: NOACTIVATE was lost when set
    // pre-show). The window is never re-shown, so this now sticks.
    if let Ok(hwnd) = win.hwnd() {
        apply_exstyle(hwnd.0 as isize);
    }
    Ok(())
}

/// Bottom-center of the primary monitor, just above the taskbar.
fn position_bottom_center(app: &AppHandle, win: &WebviewWindow) {
    if let Ok(Some(monitor)) = app.primary_monitor() {
        let scale = monitor.scale_factor();
        let size = monitor.size().to_logical::<f64>(scale);
        let pos = monitor.position().to_logical::<f64>(scale);
        let _ = win.set_position(LogicalPosition::new(
            pos.x + (size.width - WIDTH) / 2.0,
            pos.y + size.height - HEIGHT - BOTTOM_MARGIN,
        ));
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
    let Some(win) = app.get_webview_window("overlay") else {
        return;
    };
    position_bottom_center(app, &win);
    let _ = win.set_always_on_top(true);
    let _ = win.set_ignore_cursor_events(true);
    if let Ok(hwnd) = win.hwnd() {
        apply_exstyle(hwnd.0 as isize);
    }
}
