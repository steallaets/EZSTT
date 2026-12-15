# Rechnik

[Русская инструкция](README.ru.md) · [Build](docs/BUILD.md) · [Tests](docs/TESTING.md)

Rechnik (Речник) is an independent Windows x64 dictation app based on
[Aurick's EZSTT](https://github.com/aurickk/EZSTT). This fork has its own
identity and artwork and is unaffiliated with the original developer.

## Start here

1. Use Windows 11 x64 with WebView2 and a working input. For NPU inference
   install the appropriate Intel NPU driver. CPU inference is also available.
2. Exit the original application from the tray to avoid competing hotkeys.
   Build locally or download the **Rechnik-Windows-x64** artifact from a
   successful [Windows build](docs/BUILD.md). Check the SHA-256 before running setup.
3. Choose a processor in **Models**. Select a download and confirm internet
   use for that model. You can also copy an existing compatible model folder to
   `%APPDATA%\Rechnik\models\<manifest-id>` while the app is closed.
   Files must match the embedded SHA-256 list before loading. Unlisted exports
   cannot run through the desktop loader. First compilation can take minutes.
4. For Russian use Whisper Base or Whisper Large V3 Turbo and set **Output →
   Language** independently of **General → Interface language**. Parakeet
   Unified, Distil Whisper and Small English are for English speech.
5. Focus a scratch editor, hold Right Ctrl, speak and release. Toggle mode
   starts and stops on successive presses. Escape cancels a live dictation.
   Mouse4/Mouse5 use the side buttons and may also trigger application shortcuts.

## Security and privacy checks

[Synthetic engine tests](tests/unit_engine.py) cover microphone release after preview and cancellation with keep-open disabled, a single retry on the same input for host error -9999, and persistent start failure. They check Offline Only restrictions on forwarding and Python network calls, rejection of HTTP forwarding URLs, prevention of transcript replay, rejection of modified model files and preservation of settings on failed secret migration. Windows CI also exercises DPAPI with a synthetic string.

[Reproduce the checks](docs/TESTING.md) or see [Windows CI results](https://github.com/steallaets/EZSTT/actions/workflows/windows.yml). Physical devices, NPU inference and traffic from the installed application require separate testing. Compare the installer SHA-256 with the release checksum to detect corruption. This does not authenticate the publisher.

## Controls

**Audio** lets you select an exact input or the system default. If an input
is missing, explicitly choose another or reconnect and refresh. Restart the
engine if the driver still lists stale devices. Test for 15 seconds or
calibrate with three seconds of quiet and five seconds of speech. A smaller
RMS threshold admits quieter speech. Apply the recommendation or cancel.
Keep mic open is optional and keeps the input active between recordings.
Disabling microphone access stops dictation, preview and streaming.

**Status** reports engine state, selected processor of the loaded pipeline,
actual input stream state, last dictation times in seconds and the last error.
Latency runs from the end of capture through insertion. Parakeet can use
CPU stages with an NPU encoder. Closing Settings leaves the tray active.
Pause affects dictation shortcuts. Stop streaming separately. Quit exits the app.

## Data and connectivity

- Offline Only starts enabled. Recognition uses local OpenVINO. The app does
  not check for updates. Explicit model downloads contact Hugging Face and
  its delivery network without changing this preference. Windows, WebView2,
  the installer and other applications have their own network policies.
- With Offline Only off, set an HTTPS URL and optional token, then enable
  [Forward](docs/forwarding.md) to send new live text and session metadata.
  The recipient can retain them. There are no remote recording controls.
- Normal dictation inserts text at the current focus. Paste mode temporarily
  uses the system clipboard and restores previous Unicode text when available.
  Windows history and sync can retain it. Choose Type to avoid the clipboard.
- Streaming writes UTF-8 JSONL and Markdown under `transcripts`. Optional WAV
  is off by default. Manually delete unwanted sessions after stopping.
- Settings, backups, models, compiled cache, transcripts and logs are under
  `%APPDATA%\Rechnik`. They may survive uninstall. DPAPI protects Forward
  tokens for the Windows user. Text files and WAV are not encrypted.
  Logs include device names, errors and timing. The UI remembers its last tab
  and locale in WebView storage. Review files before sharing.
- Standard startup uses a per-user Run entry. Optional elevated startup creates
  a scheduled task after a UAC prompt. Disable it before uninstalling.

## Acknowledgements

- **[Handy](https://github.com/cjpais/Handy)** ([handy.computer](https://handy.computer))
  — a free, open-source, offline dictation app. EZSTT's settings UI and usage is inspired
  by Handy's.
- Built on [Tauri](https://tauri.app), with on-device inference by
  [OpenVINO GenAI](https://github.com/openvinotoolkit/openvino.genai) on the
  Intel NPU.
- Speech models: [Whisper](https://github.com/openai/whisper) (OpenAI) and
  [Parakeet](https://github.com/NVIDIA/NeMo) (NVIDIA).

## License

MIT License - see [LICENSE](LICENSE) file for details.

EZSTT (EZ Speech-to-text) is open-source software, but the name, logo, icon, and brand assets are not open-source. Unofficial forks, rewrites, and redistributions must use their own branding and must not imply endorsement or affiliation.

The remixed app icon ("Microphone with Sparkle") is from [MingCute Icons](https://github.com/Richard9394/MingCute) (Apache-2.0) via [Freepixel](https://www.freepixel.com), and is licensed separately.
