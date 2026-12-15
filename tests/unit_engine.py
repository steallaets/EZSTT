"""Device-free tests. No Windows keyboard hooks, model downloads or user profiles."""
import base64
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
with patch.dict(sys.modules, {"sounddevice": Mock(), "ezstt.hotkeys": Mock(),
                              "ezstt.inject": Mock()}):
    from ezstt import audio, config, models, network, stream, vault
    from ezstt.app import App
    from ezstt.forward import Forwarder
    from ezstt.server import ProtocolError, Server, _require_id

MIC = "Набор микрофонов (Realtek(R) Audio)"


class Input:
    def __init__(self, **options):
        self.active = self.closed = False
        self.callback = options["callback"]

    def start(self):
        self.active = True

    def stop(self):
        self.active = False

    def close(self):
        self.closed = True


class EngineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, RECHNIK_DIR=temp.name))
        self.path = self.root / "config.json"
        self.cfg = config.load_config(self.path)
        self.out = io.StringIO()
        self.server = Server(self.cfg, None, self.out)
        self.enterContext(patch.object(audio, "list_input_devices", return_value=[(7, MIC)]))
        self.enterContext(patch.object(audio, "default_input_index", return_value=7))
        audio.sd.query_devices.return_value = {"name": MIC}
        self.factory = self.enterContext(patch.object(audio.sd, "InputStream", side_effect=Input))

    def source(self, **args):
        mic = audio.MicSource(**args)
        self.addCleanup(mic.close)
        return mic

    def fake_vault(self):
        self.enterContext(patch.object(vault, "seal", lambda x: base64.b64encode(x.encode()).decode()))
        self.enterContext(patch.object(vault, "unseal", lambda x: base64.b64decode(x).decode()))

    def test_unicode_ipc_restart(self):
        data = json.dumps(dict(id=1, cmd="set_config", params={"input_device": MIC}),
                          ensure_ascii=False).encode()
        damaged = json.loads(data.decode("cp1251"))["params"]["input_device"]
        self.assertTrue(damaged.startswith("\u0420\u045c\u0420\u00b0\u0420\u00b1"))
        main_path = Path(__file__).resolve().parents[1] / "engine" / "main.py"
        with patch.dict(sys.modules):
            # Only load the entry point's definitions, never invoke main().
            spec = importlib.util.spec_from_file_location("engine_entry", main_path)
            entry = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(entry)
        stdin = io.TextIOWrapper(io.BytesIO(data), encoding="cp1251")
        stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1251")
        stderr = io.TextIOWrapper(io.BytesIO(), encoding="cp1251")
        with stdin, stdout, stderr, patch.multiple(sys, stdin=stdin, stdout=stdout, stderr=stderr):
            entry._setup_stdio()
            self.assertEqual(sys.stdout.encoding, "utf-8")
            self.server._stdin_loop()
        self.assertEqual(config.load_config(self.path).input_device, MIC)
        response = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual(response["result"]["config"]["input_device"], MIC)

    def test_capture_error(self):
        mic = self.source()
        app = App(self.cfg, mic, Mock())
        self.server.app = app
        app.subscribe(self.server._on_state)
        self.factory.side_effect = OSError("unavailable")
        app._on_activate()
        self.assertFalse(app.is_capturing)
        self.assertFalse(mic.active)
        self.assertEqual(self.server._state, "ERROR")

    def test_stream_open_error(self):
        mic = self.source()
        self.server.app = App(self.cfg, mic, Mock(spec=["device", "transcribe"], device="CPU"))
        self.factory.side_effect = OSError("unavailable")
        with self.assertRaises(ProtocolError):
            self.server._cmd_stream_start({})
        self.assertFalse(self.server.stream.live)
        self.assertFalse(mic._wanted())
        self.assertEqual(self.server._state, "ERROR")

    def test_device_repair(self):
        self.assertEqual(audio.resolve_input_device(MIC.encode().decode("cp1251")), 7)
        self.assertEqual(audio.resolve_input_device(MIC), 7)

    def test_system_default(self):
        self.assertEqual(audio.resolve_input_device(None), 7)

    def test_missing_mic(self):
        mic = self.source(device="Unknown")
        with self.assertRaises(ValueError):
            mic.start()
        self.factory.assert_not_called()
        self.server.app = SimpleNamespace(source=mic)
        self.server._on_state("READY", "")
        self.assertEqual(self.server._state, "ERROR")

    def test_threshold(self):
        self.assertEqual(config.validate_value("silence_threshold", .0005), .0005)
        with self.assertRaises(ValueError):
            config.validate_value("silence_threshold", -1)
        self.assertEqual(audio.voiced_seconds(np.tile([.001, -.001], 8000), 16000, .0045), 0)
        self.assertAlmostEqual(audio.voiced_seconds(np.tile([.001, -.001], 8000), 16000, .0005), .992)

    def test_calibration(self):
        result = audio.recommend_threshold([.0001]*30, [.003]*50)
        self.assertTrue(.0001 < result < .003)
        with self.assertRaises(ValueError):
            audio.recommend_threshold([.002]*30, [.002]*50)

    def test_idle_and_preview(self):
        mic = self.source()
        mic._ensure_alive()
        self.factory.assert_not_called()
        mic.set_monitor(True)
        handle = mic._stream
        self.assertTrue(handle.active)
        mic.set_monitor(False)
        self.assertTrue(handle.closed)

    def test_preview_then_hotkey_host_failure(self):
        import threading
        mic = self.source(device=MIC)
        owners = []
        streams = []

        def create(**options):
            owners.append(threading.current_thread())
            handle = Input(**options)
            streams.append(handle)
            if len(streams) == 2:
                handle.start = Mock(side_effect=OSError("Error starting stream", -9999))
            return handle

        self.factory.side_effect = create
        mic.set_monitor(True)
        mic.set_monitor(False)
        app = App(self.cfg, mic, Mock())
        hook = threading.Thread(target=app._on_activate)
        hook.start()
        hook.join(3)
        self.assertTrue(mic.active)
        app.cancel()
        mic.close()
        self.assertEqual(owners, [mic._owner] * 3)
        self.assertFalse(mic._owner.is_alive())
        self.assertTrue(all(s.closed for s in streams))
        self.assertEqual([c.kwargs["device"] for c in self.factory.call_args_list], [7]*3)

    def test_persistent_host_failure(self):
        mic = self.source()
        self.factory.side_effect = OSError("Error starting stream", -9999)
        with self.assertRaises(OSError):
            mic.start()
        self.assertEqual(self.factory.call_count, 2)
        self.assertFalse(mic.active)
        self.assertFalse(mic._wanted())

    def test_capture(self):
        mic = self.source()
        mic.start()
        handle = mic._stream
        handle.callback(np.ones((160, 1)), 160, None, None)
        self.assertEqual(len(mic.stop()), 160)
        self.assertTrue(handle.closed)
        self.assertFalse(mic._wanted())

    def test_cancel_and_shutdown(self):
        mic = self.source()
        app = App(self.cfg, mic, Mock())
        app._on_activate()
        app.cancel()
        self.assertFalse(mic.active)
        self.assertTrue(app._queue.empty())
        app._on_activate()
        app.shutdown()
        mic._ensure_alive()
        self.assertFalse(mic.active)
        self.assertTrue(mic._closed.is_set())

    def test_failure_closes_stream(self):
        mic = self.source()
        handle = Mock()
        handle.start.side_effect = OSError("synthetic")
        self.factory.side_effect = None
        self.factory.return_value = handle
        with self.assertRaises(OSError):
            mic.add_tap(Mock())
        handle.close.assert_called_once()
        self.assertFalse(mic._wanted())

    def test_keep_open(self):
        mic = self.source(keep_open=True)
        mic.start()
        mic.stop()
        self.assertTrue(mic.active)
        mic.close()
        self.assertFalse(mic.active)

    def test_stream_cycles(self):
        mic = self.source()
        tr = Mock(spec=["device", "transcribe"], device="CPU")
        tr.transcribe.return_value = ("synthetic", .01)
        self.server.app = App(self.cfg, mic, tr)
        controller = self.server.stream
        for _ in range(3):
            controller.start()
            self.assertEqual(len(mic._taps), 1)
            mic._stream.callback(np.tile([.01, -.01], 8000).reshape(-1, 1), 16000, None, None)
            controller.stop()
            self.assertEqual(mic._taps, ())
            self.assertFalse(mic.active)
            self.assertFalse(controller.live)
            self.assertIsNone(controller.stop())
        self.assertEqual(tr.transcribe.call_count, 3)
        self.assertFalse(list(self.root.rglob("*.wav")))

    def test_quit_stream(self):
        mic = self.source()
        self.server.app = App(self.cfg, mic, Mock(spec=["device", "transcribe"], device="CPU"))
        self.server.stream.start()
        with patch.object(sys, "stdin", io.StringIO('{"cmd":"shutdown","id":1}\n')):
            self.server._stdin_loop()
        self.assertFalse(self.server.stream.live)
        self.assertTrue(mic._closed.is_set())
        self.assertFalse(mic.active)

    def test_global_disable(self):
        mic = self.source()
        self.server.app = App(self.cfg, mic, Mock())
        self.server.app._on_activate()
        self.server._cmd_set_config({"mic_enabled": False})
        self.assertTrue(mic._closed.is_set())
        self.assertFalse(self.server.app.is_capturing)
        with self.assertRaises(ProtocolError):
            self.server._cmd_mic_preview({"on": True})
        with self.assertRaises(ProtocolError):
            self.server._cmd_stream_start({})

    def test_offline(self):
        self.assertTrue(self.cfg.offline_only)
        self.assertFalse(self.cfg.forward_enabled)
        with self.assertRaises(ProtocolError):
            self.server._cmd_set_config({"forward_enabled": True})
        with self.assertRaises(PermissionError):
            network.guard("socket.connect", ())
        with network.outbound():
            network.guard("socket.connect", ())
        with self.assertRaises(PermissionError):
            network.guard("socket.getaddrinfo", ())

    def test_download_requires_confirmation(self):
        with self.assertRaises(ProtocolError):
            self.server._cmd_download_model({"id": self.cfg.model})

    def test_migration(self):
        self.fake_vault()
        self.path.write_text('{"forward_token":"synthetic","unknown":5}')
        cfg = config.load_config(self.path)
        self.assertEqual(cfg.forward_token, "synthetic")
        config.save_config(cfg)
        self.assertEqual(json.loads(self.path.read_text())["unknown"], 5)
        self.assertTrue(self.path.with_suffix(".migration.bak").exists())
        for f in self.root.iterdir():
            self.assertNotIn("synthetic", f.read_text())
        self.assertNotIn("forward_token", Server(cfg, None, self.out)._config_payload()["config"])

    def test_migration_failure_preserves_original(self):
        data = b'{"forward_token":"synthetic"}'
        self.path.write_bytes(data)
        with patch.object(vault, "seal", side_effect=OSError()):
            with self.assertRaises(OSError):
                config.load_config(self.path)
        self.assertEqual(self.path.read_bytes(), data)

    def test_recovery(self):
        self.fake_vault()
        self.cfg.input_device = MIC
        config.save_config(self.cfg)
        self.path.write_bytes(b'{')
        self.assertEqual(config.load_config(self.path).input_device, MIC)

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI")
    def test_native_dpapi(self):
        self.assertEqual(vault.unseal(vault.seal("синтетика")), "синтетика")

    def test_manifest(self):
        files = [f for m in models.load_manifest()["models"] for f in m["files"]]
        self.assertEqual(len(files), 86)
        for item in files:
            self.assertRegex(item["sha256"], r"^[a-f0-9]{64}$")

    def test_integrity(self):
        entry = {"files": [dict(name="fixture", size=3,
            sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")]}
        file = self.root / "fixture"
        file.write_bytes(b"abc")
        models.verify_files(self.root, entry)
        file.write_bytes(b"abd")
        with self.assertRaises(ValueError):
            models.verify_files(self.root, entry)
        self.assertTrue(file.exists())

    def test_model_boundary(self):
        with self.assertRaises(ProtocolError):
            _require_id({"id":".."}, "delete")

    def test_https_only(self):
        with self.assertRaises(ValueError):
            config.validate_value("forward_url", "http://example.invalid")

    def test_no_replay(self):
        hub = stream.Hub()
        self.cfg.offline_only, self.cfg.forward_enabled = False, True
        def begin():
            hub.start({"id": str(hub.gen)})
            hub.commit({"seq":1, "audio_s":1, "text":"synthetic"})
        begin()
        sender = Forwarder(hub, self.cfg, Mock())
        self.assertIsNone(sender.pending())
        hub.stop({})
        begin()
        self.assertEqual(sender.pending()["seq"], 1)
        sender.acked_seq = 1
        self.assertIsNone(sender.pending())
        hub.stop({})
        self.assertIsNone(sender.pending())
        begin()
        self.cfg.offline_only = True
        self.assertIsNone(sender.pending())
        self.assertFalse(hasattr(sender, "_run_commands"))


if __name__ == "__main__":
    unittest.main()
