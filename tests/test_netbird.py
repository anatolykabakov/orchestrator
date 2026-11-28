"""NetBird: вход по SSO-ссылке из чата (26.11) — хост сам, контейнер — заявкой хосту."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from orchestrator.services.integrations import netbird as N


class NetbirdTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        for k, v in {"CACHE": self.d, "NB_LOG": f"{self.d}/up.log", "REQUEST": f"{self.d}/req",
                     "STATUS": f"{self.d}/status.json"}.items():
            p = mock.patch.object(N, k, v)
            p.start()
            self.addCleanup(p.stop)

    def test_connected_no_login(self):
        with mock.patch.object(N, "_status_text", return_value="Management: Connected\nSignal: Connected"), \
                mock.patch.object(N.subprocess, "Popen") as popen:
            d = N.login()
        self.assertTrue(d["connected"])
        popen.assert_not_called()
        self.assertIn("подключён", N.render(d))

    def test_needs_login_starts_detached_and_returns_link(self):
        def fake_popen(cmd, stdout, stderr, start_new_session):
            self.assertEqual(cmd, ["netbird", "up", "--no-browser"])
            self.assertTrue(start_new_session)  # живёт после выхода вызывающего — до Connected
            stdout.write("Please do the SSO login in your browser.\nhttps://sso.e-kama.com/realms/e-kama/device?user_code=AB-CD\n")
            stdout.flush()

        with mock.patch.object(N, "_status_text", return_value="Management: Disconnected\nNeedsLogin"), \
                mock.patch.object(N, "_waiting", return_value=False), \
                mock.patch.object(N.subprocess, "Popen", side_effect=fake_popen):
            d = N.login(wait_link_s=1)
        self.assertFalse(d["connected"])
        self.assertTrue(d["started"])
        self.assertIn("user_code=AB-CD", d["link"])
        self.assertIn("user_code=AB-CD", N.render(d))

    def test_already_waiting_not_started_twice(self):
        open(N.NB_LOG, "w").write("https://sso.e-kama.com/x\n")
        with mock.patch.object(N, "_status_text", return_value="NeedsLogin"), \
                mock.patch.object(N, "_waiting", return_value=True), \
                mock.patch.object(N.subprocess, "Popen") as popen:
            d = N.login(wait_link_s=0)
        popen.assert_not_called()
        self.assertEqual(d["link"], "https://sso.e-kama.com/x")

    def test_container_request_reads_fresh_host_status(self):
        def host_answers():
            with open(N.STATUS, "w") as f:
                json.dump({"connected": False, "link": "https://sso/x", "state": "NeedsLogin", "at": time.time() + 1}, f)

        with mock.patch.object(N.time, "sleep", side_effect=lambda s: host_answers()):
            d = N.request(timeout_s=5)
        self.assertTrue(os.path.exists(N.REQUEST))
        self.assertEqual(d["link"], "https://sso/x")

    def test_container_request_stale_status_times_out(self):
        json.dump({"connected": True, "at": 1}, open(N.STATUS, "w"))
        with mock.patch.object(N.time, "sleep"):
            d = N.request(timeout_s=0.01)
        self.assertIsNone(d["connected"])
        self.assertIn("orc-netbird.path", N.render(d))

    def test_finish_passes_browser_callback_to_waiting_netbird(self):
        """28.11: SSO вернул браузер человека на localhost:53000 его машины — адрес той страницы доводит вход на gmktec."""
        cb = "http://localhost:53000/?state=d819f28895ee1c29b89a2a78744419062d8c75dc44130277&code=ab.CD-12_x"
        for bad in ("http://evil.example/?code=1&state=2", "http://localhost:53000/?code=1", "file:///etc/passwd"):
            self.assertIsNone(N.finish(bad)["connected"])
        with mock.patch("urllib.request.urlopen") as op, \
                mock.patch.object(N, "check", return_value={"connected": True}) as chk:
            d = N.finish(f"<{cb}>", wait_s=5)
        self.assertEqual(op.call_args[0][0], "http://127.0.0.1:53000/?" + cb.split("?", 1)[1])
        chk.assert_called_once_with(5)
        self.assertTrue(d["connected"])
        with mock.patch("urllib.request.urlopen", side_effect=ConnectionRefusedError()):
            self.assertIn("устарела", N.render(N.finish(cb)))


if __name__ == "__main__":
    unittest.main()
