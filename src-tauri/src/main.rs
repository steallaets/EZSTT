//! EZSTT shell: transparent status overlay + settings window + tray.
//! All dictation work (hotkey, audio, Whisper-on-NPU, injection) happens in
//! the Python engine sidecar; this process is pure UI and supervision.

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod autostart;
mod engine;
mod overlay;
mod tray;

use engine::Engine;
use serde_json::Value;
use std::sync::Arc;
use tauri::{AppHandle, Manager, WebviewUrl, WebviewWindowBuilder};

/// Single generic bridge: the webviews speak the engine protocol directly.
#[tauri::command]
async fn engine_request(
    engine: tauri::State<'_, Arc<Engine>>,
    cmd: String,
    params: Option<Value>,
) -> Result<Value, Value> {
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
        let built = WebviewWindowBuilder::new(
            &handle,
            "settings",
            WebviewUrl::App("settings.html".into()),
        )
        .title("EZ Speech-to-Text")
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
                    }
                });
            }
            Err(e) => eprintln!("could not create settings window: {e}"),
        }
    });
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
            autostart::autostart_get,
            autostart::autostart_set,
            quit_app,
            open_credits_url,
            open_author_url
        ])
        .setup(|app| {
            let engine = Arc::new(Engine::new());
            app.manage(engine.clone());
            tray::create_tray(app.handle())?;
            overlay::create_overlay(app.handle())?;
            engine::spawn_supervisor(app.handle().clone(), engine);
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building EZSTT")
        .run(|app, event| {
            if let tauri::RunEvent::Exit = event {
                // backstop: never leave an orphaned engine process behind
                if let Some(engine) = app.try_state::<Arc<Engine>>() {
                    engine.shutdown();
                }
            }
        });
}
