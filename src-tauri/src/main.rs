//! EZSTT shell: transparent status overlay + settings window + tray.
//! All dictation work (hotkey, audio, Whisper-on-NPU, injection) happens in
//! the Python engine sidecar; this process is pure UI and supervision.

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod applog;
mod autostart;
mod engine;
mod job;
mod overlay;
mod tray;

use engine::Engine;
use serde_json::Value;
use std::sync::Arc;
use tauri::{AppHandle, Emitter, Manager, WebviewUrl, WebviewWindowBuilder};

/// Single generic bridge: the webviews speak the engine protocol directly.
#[tauri::command]
async fn engine_request(
    engine: tauri::State<'_, Arc<Engine>>,
    window: tauri::WebviewWindow,
    cmd: String,
    params: Option<Value>,
) -> Result<Value, Value> {
    if window.label() != "settings" && !matches!(cmd.as_str(), "get_config" | "stream_status") {
        return Err(serde_json::json!({"code":"denied","message":"Settings only"}));
    }
    if cmd == "shutdown" {
        return Err(serde_json::json!({"code":"denied","message":"Use Quit"}));
    }
    let engine = engine.inner().clone();
    tauri::async_runtime::spawn_blocking(move || engine.request(&cmd, params))
        .await
        .map_err(|e| serde_json::json!({"code": "internal", "message": e.to_string()}))?
}

#[tauri::command]
fn quit_app(app: AppHandle) {
    quit(&app);
}

/// Open a fixed, trusted URL in the default browser. Every caller passes a
/// string literal from this crate — never webview input — so there is nothing
/// to sanitize before it reaches cmd's re-lexing.
fn open_url(url: &str) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    if engine::OFFLINE.load(std::sync::atomic::Ordering::SeqCst) {
        return Err(tray::tr("Offline Only"));
    }
    std::process::Command::new("cmd")
        .args(["/C", "start", "", url])
        .creation_flags(engine::CREATE_NO_WINDOW)
        .spawn()
        .map_err(|e| e.to_string())?;
    Ok(())
}

/// About-panel links, opened in the default browser. Zero-argument on purpose
/// (see `open_url`): the webview passes no URL, so there is no untrusted input.
#[tauri::command]
fn open_credits_url() -> Result<(), String> {
    open_url("https://www.freepixel.com")
}

#[tauri::command]
fn open_author_url() -> Result<(), String> {
    open_url("https://github.com/aurickk")
}

/// Settings → Overlay placement → Top island: the yasb setup guide.
#[tauri::command]
fn open_yasb_guide_url() -> Result<(), String> {
    open_url("https://github.com/aurickk/EZSTT/blob/main/docs/yasb/README.md")
}

/// Settings → Streaming → "Open transcripts folder". Zero-argument: the folder
/// comes from the engine's config event (engine::transcripts_dir), never
/// from the webview, and explorer gets it as a single argv entry (no cmd).
#[tauri::command]
fn open_transcripts_dir() -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    let dir = engine::transcripts_dir().ok_or("the engine has not reported its data dir yet")?;
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    std::process::Command::new("explorer")
        .arg(&dir)
        .creation_flags(engine::CREATE_NO_WINDOW)
        .spawn()
        .map_err(|e| e.to_string())?;
    Ok(())
}

/// Tray → "Start/Stop streaming": one engine request off the main
/// thread (request() blocks). The engine's `stream` event flips the item.
pub fn stream_toggle(app: &AppHandle) {
    let app = app.clone();
    std::thread::spawn(move || {
        let Some(engine) = app.try_state::<Arc<Engine>>() else {
            return;
        };
        let cmd = if tray::is_recording() {
            "stream_stop"
        } else {
            "stream_start"
        };
        if let Err(e) = engine.request(cmd, None) {
            applog::log(&format!("tray {cmd} failed: {e}"));
            // surface the reason (no model, mic missing, ...) where it can be read
            open_settings(&app);
        }
    });
}

/// Graceful exit from anywhere: stop the engine off-thread, then exit.
pub fn quit(app: &AppHandle) {
    let app = app.clone();
    std::thread::spawn(move || {
        if let Some(engine) = app.try_state::<Arc<Engine>>() {
            engine.shutdown();
        }
        app.exit(0);
    });
}

/// Show the settings window, creating it on first use. It hides on close
/// (keeps model downloads alive) and is only destroyed at quit.
pub fn open_settings(app: &AppHandle) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let Some(win) = handle.get_webview_window("settings") {
            let _ = win.show();
            let _ = win.unminimize();
            let _ = win.set_focus();
            return;
        }
        let built =
            WebviewWindowBuilder::new(&handle, "settings", WebviewUrl::App("settings.html".into()))
                .title("Rechnik")
                .inner_size(860.0, 640.0)
                .min_inner_size(720.0, 560.0)
                .build();
        match built {
            Ok(win) => {
                let hide = win.clone();
                win.on_window_event(move |event| {
                    if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                        api.prevent_close();
                        let _ = hide.hide();
                        let engine = hide.state::<Arc<Engine>>().inner().clone();
                        std::thread::spawn(move || {
                            let _ = engine
                                .request("mic_preview", Some(serde_json::json!({"on":false})));
                        });
                    }
                });
            }
            Err(e) => eprintln!("could not create settings window: {e}"),
        }
    });
}

static TAB: std::sync::Mutex<Option<String>> = std::sync::Mutex::new(None);
pub fn open_tab(app: &AppHandle, name: &str) {
    *TAB.lock().unwrap() = Some(name.into());
    open_settings(app);
    let _ = app.emit_to("settings", "settings-tab", name.to_owned());
}

#[tauri::command]
fn take_tab() -> Option<String> {
    TAB.lock().unwrap().take()
}

#[tauri::command]
async fn restart_engine(engine: tauri::State<'_, Arc<Engine>>) -> Result<(), String> {
    let engine = engine.inner().clone();
    tauri::async_runtime::spawn_blocking(move || engine.restart())
        .await
        .map_err(|e| e.to_string())
}

#[tauri::command]
fn open_folder(kind: String) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    let root = engine::transcripts_dir()
        .and_then(|dir| dir.parent().map(|p| p.to_owned()))
        .ok_or("Engine unavailable")?;
    let dir = match kind.as_str() {
        "logs" => applog::logs_dir().ok_or("Logs unavailable")?,
        "config" => root,
        "models" => root.join("models"),
        _ => return Err("Unknown folder".into()),
    };
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    std::process::Command::new("explorer")
        .arg(dir)
        .creation_flags(engine::CREATE_NO_WINDOW)
        .spawn()
        .map_err(|e| e.to_string())?;
    Ok(())
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _argv, _cwd| {
            open_settings(app); // relaunching the exe surfaces the running app
        }))
        .plugin(tauri_plugin_autostart::init(
            tauri_plugin_autostart::MacosLauncher::LaunchAgent,
            None,
        ))
        .plugin(tauri_plugin_dialog::init())
        .invoke_handler(tauri::generate_handler![
            engine_request,
            restart_engine,
            open_folder,
            take_tab,
            autostart::autostart_get,
            autostart::autostart_set,
            quit_app,
            open_credits_url,
            open_author_url,
            open_yasb_guide_url,
            open_transcripts_dir,
            overlay::overlay_pong
        ])
        .setup(|app| {
            applog::log(&format!("Rechnik {} starting", app.package_info().version));
            let engine = Arc::new(Engine::new());
            app.manage(engine.clone());
            tray::create_tray(app.handle())?;
            overlay::create_overlay(app.handle())?;
            overlay::spawn_watchdog(app.handle().clone());
            engine::spawn_supervisor(app.handle().clone(), engine);
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building EZSTT")
        .run(|app, event| match event {
            tauri::RunEvent::ExitRequested {
                code: None, api, ..
            } => {
                // tauri asks to exit when its last window is destroyed; this
                // is a tray app whose overlay watchdog destroys and rebuilds
                // windows. Only quit() (app.exit -> code Some) may end it.
                api.prevent_exit();
            }
            tauri::RunEvent::Exit => {
                // backstop: never leave an orphaned engine process behind
                if let Some(engine) = app.try_state::<Arc<Engine>>() {
                    engine.shutdown();
                }
            }
            _ => {}
        });
}
