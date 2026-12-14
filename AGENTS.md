# Rechnik

- Keep the Tauri shell, JSON Lines protocol and Python OpenVINO engine compatible. Use UTF-8 in both directions.
- Keep settings, overlay and tray translations in sync with `ui/src/shared/ru.json`. English strings are the fallback.
- Use only synthetic inputs and isolated `RECHNIK_DIR` profiles for automated tests. Hardware checks are separate.
- Keep model revisions and digests pinned. Never package models, user settings, logs or credentials.
- Preserve the MIT notice and independent fork artwork. Keep CPU and Intel NPU support.
- Follow [build instructions](docs/BUILD.md) and [test instructions](docs/TESTING.md). Distinguish compile checks from hardware results.
