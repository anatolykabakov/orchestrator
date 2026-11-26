"""replay_tool: выбор колонок, сводка, гейт A/B, время старта по логу и пины из паспорта бэга."""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.services import replay_tool as R


class TestPure(unittest.TestCase):
    def test_pick_masks(self):
        h = [
            "timestamp",
            "sim/lmb/probe/host_left_range_m/value",
            "sim/lmb/probe/j3_left_range_m/value",
            "sim/navigation/ACCPlannerState/cipv_id",
        ]
        self.assertEqual(R._pick(h, "host_*_range_m"), [1])
        self.assertEqual(R._pick(h, "range_m"), [1, 2])
        self.assertEqual(R._pick(h, "cipv_id,host_left_range_m"), [3, 1])
        self.assertEqual(R._pick(h, "timestamp"), [])  # время — не колонка данных

    def test_stats_categorical_and_numeric(self):
        ids = R._col_stats([(1.0, "5"), (2.0, "5"), (3.0, "7")])
        self.assertTrue(ids["cat"])
        self.assertEqual(ids["mode"], 5)
        self.assertEqual(len(ids["changes"]), 2)
        num = R._col_stats([(i, str(30 + i / 10)) for i in range(20)])
        self.assertNotIn("cat", num)
        self.assertAlmostEqual(num["med"], 30.95, places=2)

    def test_gate_same(self):
        rec = {"n": 10, "med": 31.5}
        self.assertTrue(R._same({"n": 10, "med": 31.6}, rec))
        self.assertFalse(R._same({"n": 10, "med": 70.0}, rec))
        self.assertFalse(R._same({"n": 0}, rec))  # нет данных в A при данных в записи — не повторяет
        self.assertTrue(R._same({"n": 3, "cat": True, "mode": 39568}, {"n": 5, "cat": True, "mode": 39568}))

    def test_abs0_from_log_local_time(self):
        log = (
            "[2026-11-15 19:24:32.505] [bag_common_cpp] [info] init\n"
            "[P:1] [#76] [2026-09-29 12:20:55.410] [replay] [debug] x\n"
        )
        t = R._abs0(log, "2026-09-29", 3 * 3600)
        self.assertEqual(R.fmt_ms(int(t * 1000)), "09:20:55.410")

    def test_abs0_bag_near_midnight_utc(self):
        """26.11 ADAS-51624: бэг 06.09 21:20 UTC — в логе метки 07.09 (местное UTC+3); день по UTC их не находил."""
        import datetime as dt

        log = (
            "[2026-11-26 12:30:00.000] [bag_common_cpp] [info] init\n"
            "[P:1] [#76] [2026-09-07 00:20:04.100] [replay] [debug] x\n"
        )
        zone = 3 * 3600
        t0 = dt.datetime(2026, 9, 6, 21, 20, 19, tzinfo=dt.timezone.utc).timestamp()
        self.assertIsNone(R._abs0(log, "2026-09-06", zone))  # как было — не находил
        days = R._bag_days(t0 - 15 - 120, t0 + 24 + 120, zone)
        self.assertIn("2026-09-07", days)
        self.assertNotIn("2026-11-26", days)  # настенное время прогона — мимо
        self.assertEqual(R.fmt_ms(int(R._abs0(log, days, zone) * 1000)), "21:20:04.100")

    def test_bag_pins_from_passport(self):
        text = (
            "пакеты (conan.lock коммита): navigation 0.11.5-30-g42561c1@atom/temp, appware 2.6.3@atom/stable, "
            "local_map_builder 0.4.9@atom/stable\n"
        )
        with mock.patch("orchestrator.services.bags.passport", return_value=text):
            pins = R._bag_pins(None, "BAG_X")
        self.assertEqual(pins["local_map_builder"], "local_map_builder/0.4.9@atom/stable")
        self.assertEqual(pins["navigation"], "navigation/0.11.5-30-g42561c1@atom/temp")

    def test_player_start_only_played_topics(self):
        with tempfile.TemporaryDirectory() as d:
            for name, seg in (
                ("__a__played", "2026_09_29_12_20_55.bin"),
                ("__b__not_played", "2026_09_29_12_20_42.bin"),
            ):
                (Path(d) / name).mkdir()
                (Path(d) / name / seg).write_bytes(b"")
            with mock.patch("orchestrator.services.bags.topic_dir", side_effect=lambda t: "__a__played"):
                t = R._player_start(Path(d), 3 * 3600, ["/a/played"])
        self.assertEqual(R.fmt_ms(int(t * 1000)), "09:20:55.000")


class TestRead(unittest.TestCase):
    def test_read_and_stats_window(self):
        with tempfile.TemporaryDirectory() as d:
            runs = Path(d)
            out = runs / "r1"
            out.mkdir()
            abs0 = 1790673667.0
            (out / "run.json").write_text(
                json.dumps({"bag": "BAG_2026_09_29_09_10_34", "abs0": abs0, "t0": abs0 + 1, "t1": abs0 + 3})
            )
            with open(out / "out.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["timestamp", "sim/lmb/probe/host_left_range_m/value", "sim/x/cipv_id"])
                for i in range(6):
                    w.writerow([i * 0.5, 31.5 + i * 0.01, "" if i % 2 else 39568])
            with mock.patch.object(R, "RUNS", runs):
                st = R.column_stats("r1", "host_left_range_m,cipv_id")
                text = R.read("r1", "cipv_id")
        self.assertEqual(st["lmb/probe/host_left_range_m"]["n"], 4)  # 1.0, 1.5, 2.0, 2.5 — внутри t0..t1
        self.assertEqual(st["x/cipv_id"]["mode"], 39568)
        self.assertIn("x/cipv_id=39568", text)


class TestDiff(unittest.TestCase):
    def _run(self, runs, name, rows):
        out = runs / name
        out.mkdir()
        abs0 = 1790673667.0
        (out / "run.json").write_text(
            json.dumps({"bag": "BAG_2026_09_29_09_10_34", "abs0": abs0, "t0": abs0, "t1": abs0 + 10})
        )
        with open(out / "out.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["timestamp", "sim/n/ChassisCommand/acceleration", "sim/n/DaDebug/da_status/value"])
            for r in rows:
                w.writerow(r)

    def test_identical_and_diverging(self):
        with tempfile.TemporaryDirectory() as d:
            runs = Path(d)
            base = [[i * 0.1, 0.1 * (i % 7), 12] for i in range(50)]
            self._run(runs, "a", base)
            self._run(runs, "b", [[t, v + (0.5 if t >= 3.0 else 0.0), 12 if t < 4.0 else 6] for t, v, _ in base])
            with mock.patch.object(R, "RUNS", runs):
                same = R.diff("a", "a", "acceleration,da_status")
                d2 = R.diff("a", "b", "acceleration,da_status")
        self.assertAlmostEqual(same["n/ChassisCommand/acceleration"]["max"], 0.0)
        self.assertEqual(same["n/DaDebug/da_status"]["same"], 1.0)
        self.assertAlmostEqual(d2["n/ChassisCommand/acceleration"]["max"], 0.5, places=6)
        self.assertLess(d2["n/DaDebug/da_status"]["same"], 1.0)
        self.assertAlmostEqual(d2["n/DaDebug/da_status"]["first"] - 1790673667.0, 4.0, delta=0.11)


class TestAbTriggers(unittest.TestCase):
    """A/B, где условие сравнения не случилось (DA не рулил, вход не терялся), — не «B не отличается»."""

    def _ab(self, lat_max):
        def run(root, sid, bag, t0, t1, live, **kw):
            return f"прогон {sid}-{live or 'rec'}: ок"

        def stats(rid, columns, t0, t1):
            return {
                "navigation/DaDebug/lat_active": {"n": 10, "min": 0, "max": lat_max, "med": 0},
                "lmb/LocalMap/input_status": {"n": 10, "min": 1, "max": 1, "med": 1},
            }

        with (
            mock.patch.object(R, "run", side_effect=run),
            mock.patch.object(R, "column_stats", side_effect=stats),
            mock.patch.object(R, "diff", return_value={}),
        ):
            return R.ab("/r", "BAG_X", "10:00:00", "10:00:10", "sa", "sb", "lmb", columns="x")

    def test_dormant_conditions_flagged(self):
        out = self._ab(0)
        self.assertIn("❗ условие не воспроизвелось", out)
        self.assertIn("DA в окне ни разу не рулил", out)
        self.assertIn("input_status в окне не менялся", out)
        self.assertNotIn("ни разу не рулил", self._ab(1))


if __name__ == "__main__":
    unittest.main()
