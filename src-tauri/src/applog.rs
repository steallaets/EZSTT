//! Shell-side logging to %APPDATA%\EZSTT\logs\app.log.
//!
//! The release exe has no console (`windows_subsystem = "windows"`), so
//! every `eprintln!` on the Rust side is lost — which made the "overlay
//! never appears after elevated logon start" report undiagnosable. This is
//! the engine.log counterpart for the shell: overlay lifecycle, engine
//! supervision, watchdog decisions. Low-frequency by design; each line
//! opens/appends/closes so there is no handle to coordinate across threads.

use std::fs;
use std::io::Write;
use std::path::PathBuf;

// GetLocalTime avoids a date/time crate for one timestamp format.
#[repr(C)]
struct SystemTime {
    year: u16,
    month: u16,
    day_of_week: u16,
    day: u16,
    hour: u16,
    minute: u16,
    second: u16,
    milliseconds: u16,
}
#[link(name = "kernel32")]
extern "system" {
    fn GetLocalTime(t: *mut SystemTime);
}

/// The log directory shared with the engine (RECHNIK_DIR overrides for tests).
pub fn logs_dir() -> Option<PathBuf> {
    let dir = match std::env::var_os("RECHNIK_DIR") {
        Some(d) => PathBuf::from(d).join("logs"),
        None => PathBuf::from(std::env::var_os("APPDATA")?).join("Rechnik/logs"),
    };
    fs::create_dir_all(&dir).ok()?;
    Some(dir)
}

pub fn log(msg: &str) {
    #[cfg(debug_assertions)]
    eprintln!("app| {msg}");
    let Some(path) = logs_dir().map(|d| d.join("app.log")) else {
        return;
    };
    let Ok(mut f) = fs::OpenOptions::new().create(true).append(true).open(path) else {
        return;
    };
    let mut t = SystemTime {
        year: 0,
        month: 0,
        day_of_week: 0,
        day: 0,
        hour: 0,
        minute: 0,
        second: 0,
        milliseconds: 0,
    };
    unsafe { GetLocalTime(&mut t) };
    // one write per line: writeln! into the File issues several syscalls and
    // concurrent threads (watchdog, supervisor) interleaved their timestamps
    let line = format!(
        "[{:02}-{:02} {:02}:{:02}:{:02}] {msg}\n",
        t.month, t.day, t.hour, t.minute, t.second
    );
    let _ = f.write_all(line.as_bytes());
}
