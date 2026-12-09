"""Время бэга по имени сегмента — одно место (core/services/bags.seg_utc): окно сегментов, _utc, старт плеера replay."""

import datetime as dt
import unittest

from orchestrator.core.services import bags as B


class SegUtc(unittest.TestCase):
    def test_local_name_to_utc(self):
        want = dt.datetime(2026, 9, 6, 21, 20, 13, tzinfo=dt.timezone.utc).timestamp()
        self.assertEqual(B.seg_utc("2026_09_07_00_20_13", 3), want)  # 00:20 местного (+3) — 21:20 UTC накануне
        self.assertEqual(B.seg_utc("cam_2026_09_07_00_20_13.bin", 3), want)  # префикс и расширение
        self.assertIsNone(B.seg_utc("idx", 3))
        self.assertEqual(B._utc("2026_09_07_00_20_13", 3).timestamp(), want)
        self.assertEqual(B._utc("2026-09-07T00:20:13", 3).timestamp(), want)
        self.assertEqual(B.zone_h({"zone_delta_hours": "3"}), 3.0)


if __name__ == "__main__":
    unittest.main()
