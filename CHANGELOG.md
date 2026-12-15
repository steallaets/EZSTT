# Rechnik

## 1.2.1

- Use one COM-initialized thread for microphone preview, recording and recovery.
- Retry host error -9999 once on the same input and show a localized recovery hint.
- Add synthetic tests for transient and persistent start failures and document security checks.

## 1.2.0 · based on EZSTT 1.2.0

- Separate Windows identity, installer, artwork and data directory.
- Explicit microphone preview, sensitivity, calibration and access controls.
- UTF-8 device selection and session-specific streaming callbacks.
- Offline Only by default, outbound-only live text and Windows DPAPI credentials.
- Pinned model digests, verified before OpenVINO loads a model.
- Russian and English UI, tray shortcuts, diagnostics, Mouse4/5 and Escape cancellation.
- Windows x64 build workflow, synthetic tests and installer checksums.
