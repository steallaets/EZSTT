"""Synthetic transport tests. No sockets, user configuration or recordings."""
import io
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
from ezstt.forward import Forwarder


class ForwardTests(TestCase):
    def test_outbound_only(self):
        sent = []
        ready = threading.Event()
        cfg = SimpleNamespace(offline_only=False, forward_enabled=True, forward_device="test",
                              forward_token="", forward_url="https://example.invalid")
        hub = Mock(gen=0, live=False, cond=threading.Condition())
        hub.wait_for = lambda predicate, timeout: ready.wait(.02)
        hub.snapshot.return_value = dict(session={"id": "test"}, seq=1, audio_s=1,
                                         committed=[dict(seq=1, text="test")])
        ack = threading.Event()

        def post(request, **kwargs):
            sent.append(json.loads(request.data))
            return io.BytesIO(b'{"ack":1,"commands":[{"cmd":"start"}]}')

        def status(event):
            if event["state"] == "connected":
                ack.set()

        with patch("urllib.request.build_opener") as build:
            build.return_value.open.side_effect = post
            forward = Forwarder(hub, cfg, status)
            forward.start()
            try:
                self.assertIsNone(forward.pending())
                hub.gen, hub.live = 1, True
                ready.set()
                self.assertTrue(ack.wait(2))
                hub.gen, hub.live = 2, False
                self.assertIsNone(forward.pending())
            finally:
                forward.stop()
            self.assertEqual(len(sent), 1)
            self.assertNotIn("audio", sent[0])
            self.assertFalse(forward.thread.is_alive())
            self.assertFalse(hub.start.called)


if __name__ == "__main__":
    main()
