"""steer_metrics: фаза по взаимному спектру в правильных знаках — то, на чём ошиблась корреляция в ADAS-54813."""

import unittest

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None


@unittest.skipIf(np is None, "нет numpy")
class TestTransfer(unittest.TestCase):
    def test_lead_and_gain(self):
        from orchestrator.core.services.bags import steer as SM

        t = np.arange(0, 16, 0.01)
        x = np.sin(2 * np.pi * 0.5 * t)
        y = 2.0 * np.sin(2 * np.pi * 0.5 * t + np.radians(100))  # y опережает на 100°
        h, ph, ms, fc, coh = SM.transfer(x, y)
        self.assertAlmostEqual(h, 2.0, delta=0.1)
        self.assertAlmostEqual(ph, 100, delta=5)
        self.assertGreater(ms, 0)
        self.assertAlmostEqual(fc, 0.5, delta=0.05)
        self.assertGreater(coh, 0.95)

    def test_inverted_is_not_confused_with_shift(self):
        from orchestrator.core.services.bags import steer as SM

        t = np.arange(0, 16, 0.01)
        x = np.sin(2 * np.pi * 0.5 * t)
        _, ph, _, _, _ = SM.transfer(x, -x)
        self.assertAlmostEqual(abs(ph), 180, delta=5)

    def test_band_rms_ignores_out_of_band(self):
        from orchestrator.core.services.bags import steer as SM

        t = np.arange(0, 20, 0.01)
        x = np.sin(2 * np.pi * 0.5 * t) + 5 * np.sin(2 * np.pi * 3 * t)
        self.assertAlmostEqual(SM._rms(SM._bp(x)), np.sqrt(0.5), delta=0.05)


class TestTools(unittest.TestCase):
    def test_registered(self):
        import importlib.util
        import os

        spec = importlib.util.spec_from_file_location(
            "mcp_bags_t", os.path.join(os.path.dirname(__file__), "..", "core", "mcp", "bags.py")
        )
        m = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(m)
        except ImportError as e:  # зависимости бэгов (proto) — только в контейнере
            self.skipTest(str(e))
        for k in ("bag_da_windows", "bag_steer_metrics", "bag_replay"):
            self.assertIn(k, m.TOOLS)
