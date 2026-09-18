//! System tray: state-colored dot icon + Settings / streaming session / Quit
//! menu. Port of the ctypes tray in the old ezstt/tray.py.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use tauri::image::Image;
use tauri::menu::{MenuBuilder, MenuItem, MenuItemBuilder};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Wry};

const TRAY_ID: &str = "main";
const STREAM_START: &str = "Start streaming";
const STREAM_STOP: &str = "Stop streaming";
const TOOLTIP_RECORDING: &str = "EZSTT: streaming";

/// Whether the engine reports a streaming session in progress (driven by its
/// `stream` events, see engine.rs); the menu item toggles on it.
static RECORDING: AtomicBool = AtomicBool::new(false);
static STREAM_ITEM: Mutex<Option<MenuItem<Wry>>> = Mutex::new(None);

pub fn is_recording() -> bool {
    RECORDING.load(Ordering::SeqCst)
}

const ICONS: [&[u8]; 5] = [
    include_bytes!("../icons/tray/ready.png"),
    include_bytes!("../icons/tray/listening.png"),
    include_bytes!("../icons/tray/transcribing.png"),
    include_bytes!("../icons/tray/loading.png"),
    include_bytes!("../icons/tray/error.png"),
];

fn icon_index(state: &str) -> usize {
    match state {
        "LISTENING" => 1,
        "TRANSCRIBING" => 2,
        "LOADING" | "NO_MODEL" => 3,
        "ERROR" => 4,
        _ => 0, // READY / IDLE / INJECTED / NOSPEECH all present as ready
    }
}

/// The tray tooltip is the app name, except while streaming
/// (no per-dictation-state text).
const APP_NAME: &str = "EZSTT";

/// Last icon index actually applied: consecutive states often map to the same
/// icon (INJECTED and IDLE both show "ready"), and each apply costs a PNG
/// decode + a shell call on the main thread.
static LAST_ICON: Mutex<usize> = Mutex::new(usize::MAX);

pub fn create_tray(app: &AppHandle) -> tauri::Result<()> {
    let settings = MenuItemBuilder::with_id("settings", "Settings…").build(app)?;
    let stream_item = MenuItemBuilder::with_id("stream", STREAM_START).build(app)?;
    let quit = MenuItemBuilder::with_id("quit", "Quit EZSTT").build(app)?;
    let menu = MenuBuilder::new(app)
        .item(&settings)
        .item(&stream_item)
        .separator()
        .item(&quit)
        .build()?;
    *STREAM_ITEM.lock().unwrap() = Some(stream_item);

    TrayIconBuilder::with_id(TRAY_ID)
        .icon(Image::from_bytes(ICONS[icon_index("LOADING")])?)
        .tooltip(APP_NAME)
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id().as_ref() {
            "settings" => crate::open_settings(app),
            "stream" => crate::stream_toggle(app),
            "quit" => crate::quit(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                crate::open_settings(tray.app_handle());
            }
        })
        .build(app)?;
    Ok(())
}

/// Reflect an engine state in the tray icon. Callable from any thread; no-op
/// when the icon wouldn't change. The tooltip is a constant (the app name),
/// so it's set once at creation and never touched here.
pub fn update(app: &AppHandle, state: &str) {
    let idx = icon_index(state);
    {
        let mut last = LAST_ICON.lock().unwrap();
        if *last == idx {
            return;
        }
        *last = idx;
    }
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let Some(tray) = handle.tray_by_id(TRAY_ID) {
            if let Ok(img) = Image::from_bytes(ICONS[idx]) {
                let _ = tray.set_icon(Some(img));
            }
        }
    });
}

/// Reflect a streaming session starting/stopping: menu item text + tooltip.
/// Callable from any thread; no-op when nothing changes.
pub fn set_recording(app: &AppHandle, on: bool) {
    if RECORDING.swap(on, Ordering::SeqCst) == on {
        return;
    }
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let Some(item) = STREAM_ITEM.lock().unwrap().as_ref() {
            let _ = item.set_text(if on { STREAM_STOP } else { STREAM_START });
        }
        if let Some(tray) = handle.tray_by_id(TRAY_ID) {
            let _ = tray.set_tooltip(Some(if on { TOOLTIP_RECORDING } else { APP_NAME }));
        }
    });
}
