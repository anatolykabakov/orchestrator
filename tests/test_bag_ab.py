"""bag_ab: разбор строки метрики и предупреждение «сборки отличаются не только целевым пакетом»."""

import unittest
from unittest import mock

from orchestrator.core.services.bags import ab as AB

METRIC = """X 10:00:00–10:00:16: 52.9 км/ч
  команда, °: rms в полосе 0.122, частота 0.53 Гц (в полосе 0.53)
  факт. руль, °: rms в полосе 0.166, частота 0.54 Гц (в полосе 0.54)
  рыскание, °/с: rms в полосе 0.146, частота 0.54 Гц (в полосе 0.54)
  a0 (центр полосы, + влево), мм: rms в полосе 7.368, частота 0.50 Гц (в полосе 0.50)
  a0→cmd: |H| 14.617 °/м, фаза +108° (+591 мс, + = опережает) на 0.51 Гц, когерентность 0.71
  cmd→yaw: |H| 0.930 °/с на °, фаза -53° (-263 мс, + = опережает) на 0.56 Гц, когерентность 0.92"""

DIFF = """A: x
B: y
пакеты (A → B):
  appware: 2.6.5 → 2.7.0
  navigation: a → b
ноды (A → B):
  одинаковые"""


class TestAB(unittest.TestCase):
    def test_metric_row(self):
        r = AB._metric_row(METRIC)
        self.assertEqual(r["cmd"], ("0.122", "0.53"))
        self.assertEqual(r["h"], ("14.617", "+108"))
        self.assertEqual(r["cy"], ("-53", "-263"))

    def test_warns_when_more_than_target_differs(self):
        with (
            mock.patch("orchestrator.core.services.facts.config_diff", return_value=DIFF),
            mock.patch.object(AB, "_windows", return_value=[("10:00:00.0", "10:00:16.0", 52)]),
            mock.patch("orchestrator.core.services.bags.steer.window_metrics", return_value=METRIC),
        ):
            out = AB.ab(None, "/r", "A", "B", target="appware")
        self.assertIn("отличаются не только appware: ещё navigation", out)
        self.assertIn("| A | 10:00:00.0–10:00:16.0 | 52 | 0.122 (0.53)", out)
