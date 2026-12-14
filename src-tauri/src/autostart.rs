//! "Start with Windows" in two flavours. The plain toggle uses the autostart
//! plugin (an HKCU Run key), which Windows always launches unelevated. The
//! "as administrator" variant instead registers a Task Scheduler logon task
//! with RunLevel=Highest — the only way to start elevated at logon without a
//! UAC prompt every time; the one-time prompt happens here, when toggling.

use std::os::windows::process::CommandExt;
use std::process::Command;
use tauri::AppHandle;
use tauri_plugin_autostart::ManagerExt;

use crate::engine::CREATE_NO_WINDOW;

const TASK_NAME: &str = "Rechnik";

#[derive(serde::Serialize)]
pub struct AutostartState {
    pub enabled: bool,
    pub admin: bool,
}

#[tauri::command]
pub async fn autostart_get(app: AppHandle) -> Result<AutostartState, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let admin = task_exists();
        let run_key = app.autolaunch().is_enabled().unwrap_or(false);
        Ok(AutostartState { enabled: admin || run_key, admin })
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
pub async fn autostart_set(app: AppHandle, enabled: bool, admin: bool) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        // Exactly one mechanism may be active or two instances would race at
        // logon. The elevated (declinable) step goes first: if the user
        // dismisses the UAC prompt nothing has changed yet and the UI reverts.
        let want_task = enabled && admin;
        if want_task != task_exists() {
            if want_task { create_task()? } else { delete_task()? }
        }
        let autolaunch = app.autolaunch();
        let want_run_key = enabled && !admin;
        if want_run_key != autolaunch.is_enabled().map_err(|e| e.to_string())? {
            if want_run_key { autolaunch.enable() } else { autolaunch.disable() }
                .map_err(|e| e.to_string())?;
        }
        Ok(())
    })
    .await
    .map_err(|e| e.to_string())?
}

fn task_exists() -> bool {
    Command::new("schtasks")
        .args(["/Query", "/TN", TASK_NAME])
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .map(|o| o.status.success())
        .unwrap_or(false)
}

fn create_task() -> Result<(), String> {
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let exe = exe.to_str().ok_or("non-unicode exe path")?.to_owned();
    // Bake the *current* user in from here: on a standard-user machine the
    // elevated helper runs as the separate admin account, so its own
    // $env:USERNAME would register the task for the wrong user.
    let name = std::env::var("USERNAME").map_err(|e| e.to_string())?;
    let user = match std::env::var("USERDOMAIN") {
        Ok(d) if !d.is_empty() => format!("{d}\\{name}"),
        _ => name,
    };
    // Default task settings would refuse to start on battery and kill the app
    // after 72 hours; both must be explicitly disarmed (zero = no time limit).
    // The 10 s trigger delay keeps the app out of the logon storm: launching
    // at second zero raced WebView2 initialization and produced an overlay
    // window whose content never came up (invisible pill until restart).
    let script = format!(
        "$ErrorActionPreference = 'Stop'\n\
         $user = {user}\n\
         $action = New-ScheduledTaskAction -Execute {exe}\n\
         $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user\n\
         $trigger.Delay = 'PT10S'\n\
         $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest\n\
         $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)\n\
         Register-ScheduledTask -TaskName {task} -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null\n",
        user = ps_quote(&user),
        exe = ps_quote(&exe),
        task = ps_quote(TASK_NAME),
    );
    run_elevated(&script)
}

fn delete_task() -> Result<(), String> {
    run_elevated(&format!(
        "$ErrorActionPreference = 'Stop'\n\
         Unregister-ScheduledTask -TaskName {} -Confirm:$false\n",
        ps_quote(TASK_NAME)
    ))
}

/// Run a PowerShell script elevated (one UAC prompt) and wait for it. The
/// script travels as -EncodedCommand so nothing needs re-quoting across the
/// two shell layers and no user-writable script file is ever executed
/// elevated. Start-Process is the only stdlib-reachable way to use the runas
/// verb; exit 223 tags a declined UAC prompt (locale-independent, unlike the
/// exception message).
fn run_elevated(script: &str) -> Result<(), String> {
    let bytes: Vec<u8> = script.encode_utf16().flat_map(u16::to_le_bytes).collect();
    let encoded = base64(&bytes);
    let outer = format!(
        "try {{ $p = Start-Process -FilePath 'powershell.exe' \
         -ArgumentList '-NoProfile','-NonInteractive','-EncodedCommand','{encoded}' \
         -Verb RunAs -WindowStyle Hidden -Wait -PassThru }} catch {{ exit 223 }}; \
         exit $p.ExitCode"
    );
    let status = Command::new("powershell.exe")
        .args(["-NoProfile", "-NonInteractive", "-Command", &outer])
        .creation_flags(CREATE_NO_WINDOW)
        .status()
        .map_err(|e| e.to_string())?;
    match status.code() {
        Some(0) => Ok(()),
        Some(223) => Err("administrator approval is required to change this".into()),
        code => Err(format!("scheduled-task update failed (exit {})", code.unwrap_or(-1))),
    }
}

/// Single-quoted PowerShell string literal: only `'` needs doubling.
fn ps_quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "''"))
}

#[cfg(test)]
mod tests {
    use super::base64;

    #[test]
    fn base64_rfc4648_vectors() {
        assert_eq!(base64(b""), "");
        assert_eq!(base64(b"M"), "TQ==");
        assert_eq!(base64(b"Ma"), "TWE=");
        assert_eq!(base64(b"Man"), "TWFu");
        assert_eq!(base64(b"foobar"), "Zm9vYmFy");
    }

    #[test]
    fn encoded_command_matches_powershell() {
        // reference produced by Windows PowerShell:
        // [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($s))
        let script = "Register-ScheduledTask -TaskName 'EZSTT'\n";
        let bytes: Vec<u8> = script.encode_utf16().flat_map(u16::to_le_bytes).collect();
        assert_eq!(
            base64(&bytes),
            "UgBlAGcAaQBzAHQAZQByAC0AUwBjAGgAZQBkAHUAbABlAGQAVABhAHMAawAgAC0AVABhAHMAawBOAGEAbQBlACAAJwBFAFoAUwBUAFQAJwAKAA=="
        );
    }
}

fn base64(data: &[u8]) -> String {
    const TABLE: &[u8; 64] =
        b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for chunk in data.chunks(3) {
        let n = (chunk[0] as u32) << 16
            | (*chunk.get(1).unwrap_or(&0) as u32) << 8
            | *chunk.get(2).unwrap_or(&0) as u32;
        out.push(TABLE[(n >> 18) as usize & 63] as char);
        out.push(TABLE[(n >> 12) as usize & 63] as char);
        out.push(if chunk.len() > 1 { TABLE[(n >> 6) as usize & 63] as char } else { '=' });
        out.push(if chunk.len() > 2 { TABLE[n as usize & 63] as char } else { '=' });
    }
    out
}
