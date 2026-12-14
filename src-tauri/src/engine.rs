//! Spawns and supervises the Python engine sidecar (`rechnik-engine --serve`).
//!
//! stdout carries the JSON-lines protocol: responses are routed back to the
//! caller that issued the request id, events are forwarded to the webviews
//! as a single "engine-event" Tauri event (and drive the tray). stderr is
//! appended to %APPDATA%\EZSTT\logs\engine.log (the user-data dir shared
//! with the engine; RECHNIK_DIR overrides it for tests).

use serde_json::{json, Value};
use std::collections::HashMap;
use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{sync_channel, SyncSender};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tauri::{AppHandle, Emitter, Manager};

const REQUEST_TIMEOUT: Duration = Duration::from_secs(30);
pub(crate) const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// `resolved.transcripts_dir` from the engine's last config event: the
/// engine owns the data-dir layout (dev vs installed vs RECHNIK_DIR), so the
/// shell learns the folder from it rather than deriving its own.
pub static OFFLINE: AtomicBool = AtomicBool::new(true);
static TRANSCRIPTS_DIR: Mutex<Option<PathBuf>> = Mutex::new(None);

pub fn transcripts_dir() -> Option<PathBuf> {
    TRANSCRIPTS_DIR.lock().unwrap().clone()
}

pub struct Engine {
    stdin: Mutex<Option<ChildStdin>>,
    pending: Mutex<HashMap<u64, SyncSender<Value>>>,
    next_id: AtomicU64,
    quitting: AtomicBool,
    restarting: AtomicBool,
    job: Mutex<Option<std::os::windows::io::OwnedHandle>>,
}

impl Engine {
    pub fn new() -> Self {
        Engine {
            stdin: Mutex::new(None),
            pending: Mutex::new(HashMap::new()),
            next_id: AtomicU64::new(0),
            quitting: AtomicBool::new(false),
            restarting: AtomicBool::new(false),
            job: Mutex::new(None),
        }
    }

    /// Send a request and block until its response envelope (or fail fast on
    /// a dead engine / timeout).
    fn send_and_wait(
        &self,
        cmd: &str,
        params: Option<Value>,
        timeout: Duration,
    ) -> Result<Value, Value> {
        let id = self.next_id.fetch_add(1, Ordering::SeqCst) + 1;
        let (tx, rx) = sync_channel(1);
        self.pending.lock().unwrap().insert(id, tx);

        let mut line = json!({ "id": id, "cmd": cmd });
        if let Some(p) = params {
            line["params"] = p;
        }
        {
            let mut guard = self.stdin.lock().unwrap();
            let ok = match guard.as_mut() {
                Some(stdin) => writeln!(stdin, "{line}").is_ok() && stdin.flush().is_ok(),
                None => false,
            };
            if !ok {
                self.pending.lock().unwrap().remove(&id);
                return Err(json!({"code": "engine_down",
                                  "message": "the dictation engine is not running"}));
            }
        }
        rx.recv_timeout(timeout).map_err(|_| {
            self.pending.lock().unwrap().remove(&id);
            json!({"code": "timeout", "message": format!("{cmd} timed out")})
        })
    }

    /// Send a request and unwrap its ok/error envelope.
    pub fn request(&self, cmd: &str, params: Option<Value>) -> Result<Value, Value> {
        let resp = self.send_and_wait(cmd, params, REQUEST_TIMEOUT)?;
        if resp.get("ok").and_then(Value::as_bool).unwrap_or(false) {
            Ok(resp.get("result").cloned().unwrap_or(Value::Null))
        } else {
            Err(resp
                .get("error")
                .cloned()
                .unwrap_or(json!({"code": "unknown", "message": "unknown error"})))
        }
    }

    fn stop_child(&self) {
        let _ = self.send_and_wait("shutdown", None, Duration::from_secs(38));
        for _ in 0..40 {
            if self.job.lock().unwrap().is_none() {
                return;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        self.job.lock().unwrap().take();
    }

    pub fn shutdown(&self) {
        if !self.quitting.swap(true, Ordering::SeqCst) {
            self.stop_child();
        }
    }

    pub fn restart(&self) {
        if !self.restarting.swap(true, Ordering::SeqCst) {
            self.stop_child();
        }
    }

    fn fail_pending(&self) {
        // dropping the senders makes every waiting request() error out
        self.pending.lock().unwrap().clear();
    }
}

/// What to run. Debug builds use the repo's venv directly (no PyInstaller in
/// the dev loop); release builds run the bundled exe from the resource dir.
/// Debug builds allow a test command via EZSTT_ENGINE_CMD.
fn engine_command(app: &AppHandle) -> Result<Vec<String>, String> {
    #[cfg(debug_assertions)]
    if let Ok(raw) = std::env::var("EZSTT_ENGINE_CMD") {
        let argv: Vec<String> = serde_json::from_str(&raw)
            .map_err(|e| format!("EZSTT_ENGINE_CMD is not a JSON array: {e}"))?;
        if !argv.is_empty() {
            return Ok(argv);
        }
    }
    if cfg!(debug_assertions) {
        let repo = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .expect("src-tauri has a parent")
            .to_path_buf();
        Ok(vec![
            repo.join("engine/.venv/Scripts/python.exe")
                .to_string_lossy()
                .into(),
            repo.join("engine/main.py").to_string_lossy().into(),
            "--serve".into(),
        ])
    } else {
        let exe = app
            .path()
            .resource_dir()
            .map_err(|e| e.to_string())?
            .join("engine/rechnik-engine.exe");
        Ok(vec![exe.to_string_lossy().into(), "--serve".into()])
    }
}

fn log_path() -> Option<PathBuf> {
    Some(crate::applog::logs_dir()?.join("engine.log"))
}

/// Rotate once past this size (kept as engine.log.1). A mic that fails to
/// open retried every 5 s for two months and left an 83 MB engine.log.
const LOG_ROTATE_BYTES: u64 = 8 * 1024 * 1024;

/// engine.log opened for append, rotated first when oversized. Called once
/// per engine spawn, when no stderr pump holds the previous handle.
fn open_engine_log() -> Option<fs::File> {
    let path = log_path()?;
    let oversized = fs::metadata(&path)
        .map(|m| m.len() > LOG_ROTATE_BYTES)
        .unwrap_or(false);
    if oversized {
        let rotated = path.with_extension("log.1");
        let _ = fs::remove_file(&rotated); // rename fails on an existing target
        if let Err(e) = fs::rename(&path, &rotated) {
            crate::applog::log(&format!("engine.log rotation failed: {e}"));
        }
    }
    fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .ok()
}

/// Every state transition, whichever thread noticed it: tray icon + overlay
/// self-heal. reassert's getters rendezvous with the tao event loop, so it
/// must not run on the stdout-pump/supervisor threads (a busy main thread -
/// exactly the display-change case it exists for - would stall them).
fn on_state(app: &AppHandle, state: &str) {
    crate::tray::update(app, state);
    crate::overlay::note_state(state);
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || crate::overlay::reassert(&handle));
}

fn emit_state(app: &AppHandle, state: &str, detail: &str) {
    on_state(app, state);
    let _ = app.emit(
        "engine-event",
        json!({"event": "state", "state": state, "detail": detail}),
    );
}

/// Runs the spawn/read/restart loop on its own thread for the process lifetime.
pub fn spawn_supervisor(app: AppHandle, engine: Arc<Engine>) {
    std::thread::spawn(move || {
        let mut restarts: Vec<Instant> = Vec::new();
        loop {
            if engine.quitting.load(Ordering::SeqCst) {
                return;
            }
            match run_once(&app, &engine) {
                Ok(()) => {}
                Err(e) => {
                    crate::applog::log(&format!("engine spawn failed: {e}"));
                    emit_state(&app, "ERROR", &format!("engine failed to start: {e}"));
                }
            }
            engine.job.lock().unwrap().take();
            engine.fail_pending();
            if engine.quitting.load(Ordering::SeqCst) {
                return;
            }
            if engine.restarting.load(Ordering::SeqCst) {
                std::thread::sleep(Duration::from_millis(150));
                engine.restarting.store(false, Ordering::SeqCst);
                continue;
            }
            let now = Instant::now();
            restarts.retain(|t| now.duration_since(*t) < Duration::from_secs(60));
            restarts.push(now);
            if restarts.len() >= 3 {
                crate::applog::log("engine keeps crashing - not restarting");
                emit_state(&app, "ERROR", "engine keeps crashing, not restarting");
                crash_dialog(&app);
                return;
            }
            crate::applog::log("engine stopped - restarting");
            emit_state(&app, "ERROR", "engine stopped, restarting…");
            std::thread::sleep(Duration::from_millis(500));
        }
    });
}

/// Spawn the engine once and pump its stdout until it exits.
fn run_once(app: &AppHandle, engine: &Arc<Engine>) -> Result<(), String> {
    use std::os::windows::process::CommandExt;

    let argv = engine_command(app)?;
    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .creation_flags(CREATE_NO_WINDOW);
    let mut child: Child = cmd.spawn().map_err(|e| format!("{}: {e}", argv[0]))?;
    let job = crate::job::contain(&child).map_err(|e| {
        let _ = child.kill();
        let _ = child.wait();
        e.to_string()
    })?;
    *engine.job.lock().unwrap() = Some(job);
    crate::applog::log(&format!("engine spawned (pid {})", child.id()));

    let stdout = child.stdout.take().expect("stdout piped");
    let stderr = child.stderr.take().expect("stderr piped");
    *engine.stdin.lock().unwrap() = child.stdin.take();

    // stderr -> log file (the engine's human-readable logs)
    std::thread::spawn(move || {
        let mut log = open_engine_log();
        for line in BufReader::new(stderr).lines().map_while(Result::ok) {
            if let Some(f) = log.as_mut() {
                let _ = writeln!(f, "{line}");
            }
            #[cfg(debug_assertions)]
            eprintln!("engine| {line}");
        }
    });

    for line in BufReader::new(stdout).lines().map_while(Result::ok) {
        let Ok(msg) = serde_json::from_str::<Value>(&line) else {
            eprintln!("invalid engine event");
            continue;
        };
        if let Some(id) = msg.get("id").and_then(Value::as_u64) {
            if let Some(tx) = engine.pending.lock().unwrap().remove(&id) {
                let _ = tx.send(msg);
            }
            continue;
        }
        match msg.get("event").and_then(Value::as_str) {
            Some("capture") => crate::tray::capture(app, msg["active"].as_bool().unwrap_or(false)),
            Some("pause") => crate::tray::set_paused(app, msg["paused"].as_bool().unwrap_or(false)),
            Some("hello") => {
                crate::tray::set_paused(app, false);
                let v = msg.get("version").and_then(Value::as_str).unwrap_or("?");
                if v != app.package_info().version.to_string() {
                    crate::applog::log(&format!(
                        "engine version {v} != app {}",
                        app.package_info().version
                    ));
                }
            }
            Some("config") => {
                let state = msg
                    .get("state")
                    .and_then(Value::as_str)
                    .unwrap_or("LOADING");
                crate::tray::update(app, state);
                let cfg = msg.get("config");
                OFFLINE.store(
                    msg["config"]["offline_only"].as_bool().unwrap_or(true),
                    Ordering::SeqCst,
                );
                crate::tray::configure(app, msg["locale"] == "ru");
                let placement = cfg
                    .and_then(|c| c.get("overlay_placement"))
                    .and_then(Value::as_str)
                    .unwrap_or("bottom");
                if crate::overlay::set_placement(placement) {
                    let handle = app.clone();
                    let _ = app.run_on_main_thread(move || crate::overlay::reassert(&handle));
                }
                if let Some(dir) = msg
                    .get("resolved")
                    .and_then(|r| r.get("transcripts_dir"))
                    .and_then(Value::as_str)
                {
                    *TRANSCRIPTS_DIR.lock().unwrap() = Some(PathBuf::from(dir));
                }
            }
            Some("state") => {
                let state = msg.get("state").and_then(Value::as_str).unwrap_or("");
                on_state(app, state);
                if state == "NO_MODEL" {
                    crate::open_settings(app); // first-run: lead with the model download
                }
            }
            Some("stream") => {
                // streaming lifecycle -> tray menu text/tooltip
                match msg.get("kind").and_then(Value::as_str) {
                    Some("started") => crate::tray::set_recording(app, true),
                    Some("stopped") | Some("error") => crate::tray::set_recording(app, false),
                    _ => {}
                }
            }
            _ => {}
        }
        let _ = app.emit("engine-event", msg);
    }

    // EOF: engine exited (and any recording with it)
    crate::tray::set_recording(app, false);
    crate::tray::capture(app, false);
    *engine.stdin.lock().unwrap() = None;
    let _ = child.wait();
    Ok(())
}

fn crash_dialog(app: &AppHandle) {
    use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
    let log = log_path()
        .map(|p| p.to_string_lossy().into_owned())
        .unwrap_or_else(|| "engine.log".into());
    app.dialog()
        .message(format!(
            "{}\n{log}",
            crate::tray::tr("Engine stopped repeatedly. Check the logs.")
        ))
        .title("Rechnik")
        .kind(MessageDialogKind::Error)
        .buttons(MessageDialogButtons::Ok)
        .show(|_| {});
}
