"""bag_smoke: счёт активности DA, выходов, дыр записи — без реальных бэгов (кадры подменены)."""

import unittest
from unittest import mock

from orchestrator.core.services.bags import smoke as S


class Store:
    def __init__(self, *a):
        pass

    def topics(self, bag):
        return [{"topic": S.P + "navigation/DaDebug"}, {"topic": S.P + "navigation_api/ChassisCommand"}]

    def fetch(self, *a, **k):
        return {}


def frames(root, bag, topic, *a):
    if topic == "navigation/DaDebug":
        sts = [6, 12, 12, 12, 6, 12, 12, 8]
        return [(i * 100, {"da_status": s, "vehicle_speed_kmh": 50}) for i, s in enumerate(sts)]
    return [(t, {}) for t in (0, 10, 20, 120, 130)]


class TestSmoke(unittest.TestCase):
    def test_counts(self):
        with (
            mock.patch("orchestrator.core.services.bags.BagStore", Store),
            mock.patch("orchestrator.core.services.bags.build_info", return_value="СБОРКА: adcu_soc_sw abc"),
            mock.patch("orchestrator.core.services.bags.read.frames", frames),
            mock.patch("orchestrator.core.services.bags.read._bag", return_value=object()),
        ):
            out = S.smoke("/r", "BAG_X")
        self.assertIn("активен (status 12) 62%", out)
        self.assertIn("включений 2, выходов из активного 2", out)
        self.assertIn("дыр >60 мс 1", out)
        self.assertIn("телеметрия: нет", out)

    def test_unreadable_bag(self):
        def bad(*a):
            raise RuntimeError("Type is not convertible to string")

        with (
            mock.patch("orchestrator.core.services.bags.BagStore", Store),
            mock.patch("orchestrator.core.services.bags.build_info", return_value="СБОРКА: adcu_soc_sw abc"),
            mock.patch("orchestrator.core.services.bags.read._bag", bad),
        ):
            out = S.smoke("/r", "BAG_X")
        self.assertIn("СБОРКА", out)
        self.assertIn("кадры не читаются", out)
        self.assertNotIn("DA:", out)
