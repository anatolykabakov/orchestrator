"""Аудит 28.11 №10/№11: зависший opencode не держит лок задачи; закрытия пунктов из двух потоков не теряются."""

import os
import subprocess
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.care.tickets import open_items as P
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services.engines import opencode as OC


class TestOpenItemsRace(unittest.TestCase):
    def test_parallel_closes_both_kept(self):
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        ctx = Context(Settings({}), SimpleNamespace(), led, Logger(quiet=True), dry_run=False, run_id="r")
        a = P.add(ctx, "ADAS-1", "merge", "g/p!1", "мерж 1", blocks=True)
        b = P.add(ctx, "ADAS-1", "merge", "g/p!2", "мерж 2", blocks=True)
        real = P.items

        def slow(led_, unit):
            rows = real(led_, unit)
            time.sleep(0.05)  # окно между чтением и записью — без лока второй писатель затирал первого
            return rows

        with mock.patch.object(P, "items", side_effect=slow):
            ts = [threading.Thread(target=P.close, args=(ctx, "ADAS-1", x["id"], "влит")) for x in (a, b)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(P.open_list(led, "ADAS-1"), [])


class TestOpencodeExportTimeout(unittest.TestCase):
    def test_hung_export_is_no_data(self):
        eng = OC.OpencodeService.__new__(OC.OpencodeService)
        with (
            mock.patch.object(eng, "_backend", return_value=(None, ["--standalone"], {})),
            mock.patch.object(OC.subprocess, "run", side_effect=subprocess.TimeoutExpired("opencode", 120)) as run,
        ):
            self.assertEqual(eng.export_session("ses_x", "/tmp"), {})
            eng.delete_session("ses_x", "/tmp")  # не бросает
        self.assertTrue(all(c.kwargs.get("timeout") == OC.SESSION_CMD_TIMEOUT_S for c in run.call_args_list))


if __name__ == "__main__":
    unittest.main()
