import json
import os
import tempfile
import unittest

from orchestrator.agents.node_health import _span_s
from orchestrator.core.ledger import Ledger
from orchestrator.core.services.bags import fitness as F


class Fitness(unittest.TestCase):
    def test_catalog(self):
        ok = {"to_unpack_status": "Done", "duration": 900, "vehicle": "pt-1045", "adas_root_commit": "ab"}
        self.assertEqual(F.catalog_check(ok), "")
        self.assertIn("короткий", F.catalog_check({**ok, "duration": 120}))
        self.assertIn("реплей", F.catalog_check({**ok, "vehicle": "laptop-4-thinkbook"}))
        self.assertIn("adas_dirty", F.catalog_check({**ok, "adas_dirty": True}))

    def test_motion_parked_and_driving(self):
        parked = [(i * 100, 100.0, 200.0, 300.0) for i in range(600)]
        self.assertEqual(F.motion(parked)["track_m"], 0)
        drive = [(i * 100, 100.0 + i * 1.0, 200.0, 300.0) for i in range(600)]  # 10 м/с
        m = F.motion(drive)
        self.assertGreater(m["track_m"], 500)
        self.assertEqual(m["moving"], 1.0)

    def test_cached_verdict_reused(self):
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        led.set_state("bag_fit.B", json.dumps({"why": "стоял", "m": {"track_m": 0}}))
        self.assertEqual(F.motion_check(led, "/nope", "B")[0], "стоял")

    def test_span_units(self):
        self.assertAlmostEqual(_span_s({0: 1, 600_000_000: 1}, 600), 600.0)  # мкс
        self.assertAlmostEqual(_span_s({0: 1, 600_000: 1}, 600), 600.0)  # мс


if __name__ == "__main__":
    unittest.main()
