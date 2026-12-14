//! Local tray commands. Keep stream, capture and dictation state independent.
use crate::engine::Engine;
use std::sync::Arc;
use std::sync::{
    atomic::{AtomicBool, Ordering::SeqCst},
    LazyLock, Mutex,
};
use tauri::{
    image::Image,
    menu::{MenuBuilder, MenuItem, MenuItemBuilder},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    AppHandle, Manager, Wry,
};

static RU: AtomicBool = AtomicBool::new(false);
static PAUSED: AtomicBool = AtomicBool::new(false);
static RECORDING: AtomicBool = AtomicBool::new(false);
static ACTIVE: AtomicBool = AtomicBool::new(false);
static STATE: Mutex<String> = Mutex::new(String::new());
static LAST: Mutex<usize> = Mutex::new(usize::MAX);
static ITEMS: Mutex<Vec<MenuItem<Wry>>> = Mutex::new(Vec::new());
static DICT: LazyLock<serde_json::Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../ui/src/shared/ru.json")).expect("locale")
});
const LABELS: [&str; 7] = [
    "Settings…",
    "Pause dictation",
    "Microphone",
    "Models",
    "Start streaming",
    "Restart engine",
    "Quit Rechnik",
];
const IDS: [&str; 7] = [
    "settings", "pause", "audio", "models", "stream", "restart", "quit",
];
const ICONS: [&[u8]; 6] = [
    include_bytes!("../icons/tray/ready.png"),
    include_bytes!("../icons/tray/listening.png"),
    include_bytes!("../icons/tray/transcribing.png"),
    include_bytes!("../icons/tray/loading.png"),
    include_bytes!("../icons/tray/error.png"),
    include_bytes!("../icons/tray/paused.png"),
];

pub fn tr(key: &str) -> String {
    if RU.load(SeqCst) {
        DICT[key].as_str().unwrap_or(key).to_owned()
    } else {
        key.to_owned()
    }
}
pub fn is_recording() -> bool {
    RECORDING.load(SeqCst)
}
pub fn create_tray(app: &AppHandle) -> tauri::Result<()> {
    let mut menu = MenuBuilder::new(app);
    let mut items = Vec::new();
    for (i, id) in IDS.iter().enumerate() {
        if i == 6 {
            menu = menu.separator();
        }
        let item = MenuItemBuilder::with_id(*id, LABELS[i]).build(app)?;
        menu = menu.item(&item);
        items.push(item);
    }
    *ITEMS.lock().unwrap() = items;
    TrayIconBuilder::with_id("main")
        .icon(Image::from_bytes(ICONS[3])?)
        .tooltip("Rechnik")
        .menu(&menu.build()?)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id().as_ref() {
            "settings" => crate::open_settings(app),
            "audio" => crate::open_tab(app, "audio"),
            "models" => crate::open_tab(app, "models"),
            "stream" => crate::stream_toggle(app),
            "pause" | "restart" => {
                let engine = app.state::<Arc<Engine>>().inner().clone();
                let restart = event.id().as_ref() == "restart";
                std::thread::spawn(move || {
                    if restart {
                        engine.restart()
                    } else {
                        let _ = engine.request("toggle_pause", None);
                    }
                });
            }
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
pub fn configure(app: &AppHandle, ru: bool) {
    RU.store(ru, SeqCst);
    refresh(app);
}
pub fn set_recording(app: &AppHandle, on: bool) {
    RECORDING.store(on, SeqCst);
    refresh(app);
}
pub fn set_paused(app: &AppHandle, on: bool) {
    PAUSED.store(on, SeqCst);
    refresh(app);
}
pub fn capture(app: &AppHandle, on: bool) {
    ACTIVE.store(on, SeqCst);
    draw(app);
}
pub fn update(app: &AppHandle, state: &str) {
    *STATE.lock().unwrap() = state.into();
    draw(app);
}
fn refresh(app: &AppHandle) {
    let _ = app.run_on_main_thread(|| {
        for (i, item) in ITEMS.lock().unwrap().iter().enumerate() {
            let label = match i {
                1 if PAUSED.load(SeqCst) => "Resume dictation",
                4 if is_recording() => "Stop streaming",
                _ => LABELS[i],
            };
            let _ = item.set_text(tr(label));
        }
    });
    *LAST.lock().unwrap() = usize::MAX;
    draw(app);
}
fn draw(app: &AppHandle) {
    let state = STATE.lock().unwrap().clone();
    let (i, label) = match state.as_str() {
        "ERROR" => (4, "ERROR"),
        "LISTENING" => (1, "LISTENING"),
        _ if is_recording() => (1, "Recording"),
        "TRANSCRIBING" => (2, "TRANSCRIBING"),
        "NO_MODEL" | "LOADING" => (3, state.as_str()),
        _ if PAUSED.load(SeqCst) => (5, "PAUSED"),
        _ if ACTIVE.load(SeqCst) => (1, "Mic active"),
        _ => (0, "READY"),
    };
    let active = ACTIVE.load(SeqCst);
    let key = i + if active { 10 } else { 0 } + if is_recording() { 20 } else { 0 };
    if std::mem::replace(&mut *LAST.lock().unwrap(), key) == key {
        return;
    }
    let mut hint = format!("Rechnik · {}", tr(label));
    if active && label != "Mic active" {
        hint.push_str(&format!(" · {}", tr("Mic active")));
    }
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let Some(tray) = handle.tray_by_id("main") {
            if let Ok(img) = Image::from_bytes(ICONS[i]) {
                let _ = tray.set_icon(Some(img));
            }
            let _ = tray.set_tooltip(Some(hint));
        }
    });
}
