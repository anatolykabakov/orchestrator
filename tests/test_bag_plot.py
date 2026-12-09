"""Графики по бэгам (core/services/bags/plot, MCP orcbags.bag_plot): PNG и цифры; 04.12 — гладкость mono_ts_us против
timestamp по нескольким бэгам."""

import os
import tempfile
import unittest
from unittest import mock

from orchestrator.core.services.bags import read as R



def _imports(*mods) -> bool:
    """Импортируется ли на самом деле, а не только лежит на диске (find_spec): в общем ~/.local контейнер ставит
    matplotlib/rerun без зависимостей (ensure_deps, --no-deps) — на хосте без apt-пакетов импорт падает (05.12)."""
    try:
        for m in mods:
            __import__(m)
        if "matplotlib" in mods:
            import matplotlib

            matplotlib.use("Agg")
            import matplotlib.pyplot  # noqa: F401
        return True
    except Exception:  # noqa: BLE001 — любой сбой импорта (нет зависимости, не та ABI numpy) = пакета нет
        return False


HAVE = _imports("numpy", "matplotlib")


def _frames(start_ms, n=600, jump_at=300):
    """IMU 100 Гц: timestamp (мс) со скачком часов на 40 мс, mono_ts_us — ровно 10 мс."""

    def gen(root, bag, topic, t0=None, t1=None):
        for i in range(n):
            ts = start_ms + i * 10 + (40 if i >= jump_at else 0)
            yield start_ms + i * 10, {"timestamp_ms": ts, "mono_ts_us": 5_000_000 + i * 10_000, "acc.x": i % 7}

    return gen


@unittest.skipUnless(HAVE, "нет numpy/matplotlib")
class BagPlotTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        os.environ["ORC_PLOTS_DIR"] = self.dir

    def tearDown(self):
        os.environ.pop("ORC_PLOTS_DIR", None)

    def _plot(self, kind, fields, bags=("BAG_A", "BAG_B")):
        from orchestrator.core.services.bags import plot as P

        runs = {"BAG_A": _frames(1_764_750_000_000), "BAG_B": _frames(1_764_751_000_000)}
        with mock.patch.object(R, "frames", side_effect=lambda root, bag, *a: runs[bag](root, bag, *a)):
            return P.plot("/r", list(bags), "/imu/Imu", fields, kind)

    def test_period_two_clocks(self):
        path, text = self._plot("period", ["timestamp_ms", "mono_ts_us"])
        self.assertTrue(os.path.getsize(path) > 1000 and path.startswith(self.dir))
        mono = [ln for ln in text.splitlines() if "mono_ts_us" in ln]
        self.assertEqual(len(mono), 2)  # по строке на бэг
        self.assertIn("max=10.00", mono[0])  # новый источник — ровно 10 мс
        self.assertIn("max=50.00", [ln for ln in text.splitlines() if "BAG_A timestamp_ms" in ln][0])  # скачок

    def test_diff_shows_clock_jump(self):
        path, text = self._plot("diff", ["timestamp_ms", "mono_ts_us"])
        self.assertTrue(os.path.exists(path))
        self.assertIn("наибольший скачок между соседними 40.00 мс", text)

    def test_series_and_bad_input(self):
        path, _ = self._plot("series", ["acc.x"], bags=("BAG_A",))
        self.assertTrue(os.path.exists(path))
        with self.assertRaises(R.BagError):
            self._plot("diff", ["mono_ts_us"])
        with self.assertRaises(R.BagError):
            self._plot("period", ["нет_поля"], bags=("BAG_A",))


class BagExportTest(unittest.TestCase):
    """CSV для PlotJuggler и .rrd для Rerun (core/services/bags/export)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        os.environ["ORC_PLOTS_DIR"] = self.dir

    def tearDown(self):
        os.environ.pop("ORC_PLOTS_DIR", None)

    def _export(self, fmt):
        from orchestrator.core.services.bags import export as E

        runs = {"BAG_A": _frames(1_764_750_000_000, n=50, jump_at=25)}
        with mock.patch.object(R, "frames", side_effect=lambda root, bag, *a: runs[bag](root, bag, *a)):
            return E.export(
                "/r", ["BAG_A"], ["/engineering/adcu/debug/ZMQ/imu/Imu"], ["mono_ts_us", "timestamp_ms"], fmt
            )

    def test_csv_for_plotjuggler(self):
        import csv

        path, text = self._export("csv")
        rows = list(csv.DictReader(open(path, encoding="utf-8")))
        self.assertEqual(len(rows), 50)
        self.assertEqual(rows[0]["time"], "1764750000.000000")
        self.assertEqual(float(rows[1]["Imu/mono_ts_us/interval_ms"]), 10.0)
        self.assertEqual(float(rows[25]["Imu/timestamp_ms/interval_ms"]), 50.0)  # скачок старых часов
        self.assertIn("колонок 4", text)

    @unittest.skipUnless(HAVE and _imports("rerun"), "нет rerun-sdk")
    def test_rrd_for_rerun(self):
        path, _ = self._export("rrd")
        self.assertTrue(path.endswith(".rrd") and os.path.getsize(path) > 500)


if __name__ == "__main__":
    unittest.main()
