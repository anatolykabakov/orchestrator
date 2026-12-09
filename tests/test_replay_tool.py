"""replay_tool: выбор колонок, сводка, гейт A/B, время старта по логу и пины из паспорта бэга."""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.core.services.replay import tool as R
from orchestrator.tests._replay_patch import patch_replay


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

    def test_window_after_utc_midnight_as_epoch(self):
        """27.11 (ревью): окна replay — epoch-мс строкой: «HH:MM:SS» относился ко дню бэга (после полуночи UTC −24 ч)."""
        from orchestrator.core.services.bags import parse_time

        t = 1788739800000 + 20 * 60 * 1000  # 07.09 00:10 UTC, бэг начат 06.09 23:50
        self.assertEqual(parse_time(str(t), "BAG_2026_09_06_23_50_00", None), t)

    def test_summary_crashed_run_is_flagged(self):
        """27.11 (ревью): segfault посреди окна (rc≠0) при найденном abs0 — ❗ в шапке, A/B останавливается."""
        meta = {"rc": -11, "stand": "s-1", "pins": [], "live": ["lmb"], "abs0": 100.0, "t0": 100.0, "t1": 116.0}
        with tempfile.TemporaryDirectory() as runs, patch_replay("RUNS", Path(runs)):
            (Path(runs) / "r1").mkdir()
            self.assertTrue(R._summary("r1", meta, "", 3.0).startswith("❗ "))
            self.assertNotIn("❗", R._summary("r1", {**meta, "rc": 0}, "", 3.0).splitlines()[0])

    def test_bag_pins_from_passport(self):
        text = (
            "пакеты (conan.lock коммита): navigation 0.11.5-30-g42561c1@atom/temp, appware 2.6.3@atom/stable, "
            "local_map_builder 0.4.9@atom/stable\n"
        )
        with mock.patch("orchestrator.core.services.bags.passport", return_value=text):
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
            with mock.patch("orchestrator.core.services.bags.topic_dir", side_effect=lambda t: "__a__played"):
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
            with patch_replay("RUNS", runs):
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
            with patch_replay("RUNS", runs):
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

        def stats(rid, columns, t0, t1, over=None):
            return {
                "navigation/DaDebug/lat_active": {"n": 10, "min": 0, "max": lat_max, "med": 0},
                "lmb/LocalMap/input_status": {"n": 10, "min": 1, "max": 1, "med": 1},
            }

        with (
            patch_replay("run", side_effect=run),
            patch_replay("column_stats", side_effect=stats),
            patch_replay("diff", return_value={}),
        ):
            return R.ab("/r", "BAG_X", "10:00:00", "10:00:10", "sa", "sb", "lmb", columns="x")

    def test_dormant_conditions_flagged(self):
        out = self._ab(0)
        self.assertIn("❗ условие не воспроизвелось", out)
        self.assertIn("DA в окне ни разу не рулил", out)
        self.assertIn("input_status в окне не менялся", out)
        self.assertNotIn("ни разу не рулил", self._ab(1))


class TestFormulas(unittest.TestCase):
    """Формулы над колонками: значения из одного кадра (короткая полоса — пусто, а не протянутое y@20),
    допуск для разных топиков, разбор и запреты."""

    P = "sim/lmb/probe/"
    BEND = "bend=(host_left_y_at_20-host_left_y_at_10+host_right_y_at_20-host_right_y_at_10)/2"

    def _run(self, runs, rows, extra=()):
        out = runs / "r"
        out.mkdir()
        abs0 = 1790673667.0
        (out / "run.json").write_text(
            json.dumps({"bag": "BAG_2026_09_29_09_10_34", "abs0": abs0, "t0": abs0, "t1": abs0 + 10})
        )
        cols = [f"{self.P}host_{s}_y_at_{x}/value" for s in ("left", "right") for x in (10, 20)] + list(extra)
        with open(out / "out.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["timestamp", *cols])
            for t, vals in rows:  # как пишет нода: каждая проба — своя строка с временем кадра
                for c, v in vals.items():
                    w.writerow([t, *[v if cc == c else "" for cc in cols]])

    def _frame(self, l10, l20, r10, r20):
        c = lambda s, x: f"{self.P}host_{s}_y_at_{x}/value"  # noqa: E731
        vals = {c("left", 10): l10, c("right", 10): r10}
        if l20 is not None:
            vals[c("left", 20)] = l20
        if r20 is not None:
            vals[c("right", 20)] = r20
        return vals

    def _rows(self):
        return [
            (1.0, self._frame(1.75, 1.75, -1.75, -1.75)),  # ровная длинная
            (1.1, self._frame(1.75, 1.0, -1.75, -2.5)),  # увод вправо на 0.75 на 10→20
            (1.2, self._frame(1.75, None, -1.75, None)),  # полоса короче 20 м: y@20 нет
            (1.3, self._frame(1.75, 1.5, -1.75, None)),  # дотянулась только левая
        ]

    def test_formula_only_where_all_inputs_in_frame(self):
        with tempfile.TemporaryDirectory() as d:
            runs = Path(d)
            self._run(runs, self._rows())
            with patch_replay("RUNS", runs):
                st = R.column_stats("r", f"{self.BEND},left=host_left_y_at_20-host_left_y_at_10", over=0.3)
                text = R.read("r", self.BEND)
                # маски и формулы вместе; запятая внутри min(...) — не разделитель колонок
                both = R.column_stats("r", "host_left_y_at_10,m=min(host_left_y_at_10,host_right_y_at_10)")
        lane, left = st["bend"], st["left"]
        self.assertEqual(lane["n"], 2)  # кадры 1.0 и 1.1; в 1.2 и 1.3 нет y@20 справа — пусто, не протянуто
        self.assertAlmostEqual(lane["min"], -0.75)
        self.assertEqual(lane["n_over"], 1)
        self.assertAlmostEqual(lane["worst"], -0.75)
        self.assertEqual(left["n"], 3)  # 1.0, 1.1, 1.3
        self.assertEqual(left["n_over"], 1)  # -0.75; -0.25 в 1.3 — под порогом
        self.assertEqual(text.count("bend="), 2)
        self.assertEqual(set(both), {"lmb/probe/host_left_y_at_10", "m"})
        self.assertAlmostEqual(both["m"]["max"], -1.75)

    def test_hold_for_columns_of_different_topics(self):
        speed = "sim/n/Chassis/speed/value"
        rows = [
            (1.0, {f"{self.P}host_left_y_at_10/value": 2.0}),
            (1.05, {speed: 10.0}),
            (1.5, {f"{self.P}host_left_y_at_10/value": 3.0}),
        ]
        with tempfile.TemporaryDirectory() as d:
            runs = Path(d)
            self._run(runs, rows, extra=[speed])
            with patch_replay("RUNS", runs):
                strict = R.column_stats("r", "x=host_left_y_at_10*speed")
                held = R.column_stats("r", "x~0.1=host_left_y_at_10*speed")
        self.assertEqual(strict["x"]["n"], 0)  # разные топики в один кадр не попадают
        self.assertEqual(held["x"]["n"], 1)  # 1.05: y@10 0.05 с назад; 1.5: скорость 0.45 с назад — старше допуска
        self.assertAlmostEqual(held["x"]["max"], 20.0)

    def test_hold_rejects_values_from_future(self):
        """Ревью 26.11 п.33: строки CSV не упорядочены — значение «из будущего» тоже чужой кадр."""
        h = ["timestamp", "x", "y"]
        rows = [["10.0", "100", ""], ["9.0", "", "1"]]
        R._formulas(h, rows, [("s", 0.0, "x+y")])
        self.assertEqual(rows[1][-1] if len(rows[1]) > 3 else "", "")

    def test_review_fixes_pure(self):
        """Ревью 26.11: маски с [i] (п.34), 9**9**9 не вешает (п.36), abs0 вне окна бэга (п.32), id прогона (п.30)."""
        h = ["timestamp", "tap/FusedObjectList/acc/objects[0].distance", "tap/x/objects[1].distance"]
        self.assertEqual(R._pick(h, "objects[0].distance"), [1])
        code, _ = R._compile("9**9**9", ["timestamp"])
        with self.assertRaises(OverflowError):
            eval(code, {"__builtins__": {}})  # noqa: S307 — float: сразу OverflowError, не часы
        log = "[2026-11-26 14:08:36.182] [bag_common_cpp] старт\n[2026-11-26 08:20:13.000] [player] t\n"
        day = "2026-11-26"
        import datetime as dt

        bag_t = dt.datetime(2026, 11, 26, 8, 20, 13, tzinfo=dt.timezone.utc).timestamp()
        self.assertAlmostEqual(R._abs0(log, day, 0.0, (bag_t - 300, bag_t + 300)), bag_t)
        self.assertNotEqual(R._params_tag("t1", 15.0, 2.0), R._params_tag("t2", 15.0, 2.0))

    def test_live_for_package(self):
        """Ревью 26.11 п.9: для ldw не подставлять lmb — live по флагу ноды стенда; не знаю — пусто."""
        with tempfile.TemporaryDirectory() as d:
            st = Path(d) / "s-1" / "config"
            st.mkdir(parents=True)
            (st / "node_run_config.json").write_text(json.dumps({"lmb": True, "ldw": False, "bag_player": True}))
            with patch_replay("STANDS", Path(d)):
                self.assertEqual(R._live_for("ldw", "s-1"), "ldw")
                self.assertEqual(R._live_for("local_map_builder", "s-1"), "lmb")
                self.assertEqual(R._live_for("blis", "s-1"), "")

    def test_bad_formulas_are_explained(self):
        with tempfile.TemporaryDirectory() as d:
            runs = Path(d)
            self._run(runs, self._rows())
            with patch_replay("RUNS", runs):
                for cols, why in (
                    ("x=__import__('os')", "только abs/min/max"),
                    ("x=host_left_y_at_10.real", "Attribute"),
                    ("x=nope_col+1", "колонки «nope_col» нет"),
                    ("x=y_at_10", "неоднозначно (lmb_probe_host_left_y_at_10"),
                    ("x=host_left_y_at_10+", "синтаксис"),
                ):
                    with self.assertRaises(R.BagError) as e:
                        R.column_stats("r", cols)
                    self.assertIn(why, str(e.exception), cols)

    def test_ambiguous_name_asks_for_path_tail(self):
        header = ["timestamp", "sim/a/Foo/speed/value", "sim/b/Bar/speed/value"]
        with self.assertRaises(R.BagError) as e:
            R._resolve_col("speed", header)
        self.assertIn("a_Foo_speed", str(e.exception))
        self.assertEqual(R._resolve_col("Bar__speed", header), 2)
        self.assertEqual(R._resolve_col("Bar_speed", header), 2)  # хвост через «_» — так пишутся и поля tap
        tap = ["timestamp", "tap/LocalMap/host_lane.left.line@20", "tap/LocalMap/host_lane.right.line@20"]
        self.assertEqual(R._resolve_col("left_line_20", tap), 1)

    def test_over_spans_merge_close_frames(self):
        pts = [(0.0, 0.1), (1.0, 0.5), (1.2, -0.6), (1.4, 0.4), (3.0, 0.1), (4.0, 0.35)]
        st = R._over(pts, 0.3)
        self.assertEqual(st["n_over"], 4)
        self.assertAlmostEqual(st["worst"], -0.6)
        self.assertEqual([k for _, _, k in st["spans"]], [3, 1])
        self.assertIn("|x|>0.3: 4 кадров", R._fmt_over(st, spans=5))

    def test_ab_reports_over_counts_per_run(self):
        def run(root, sid, bag, t0, t1, live, **kw):
            return f"прогон {sid}-{live or 'rec'}: ок"

        n = {"sa-rec": 367, "sb-rec": 367, "sa-lmb": 634, "sb-lmb": 157}

        def stats(rid, columns, t0, t1, over=None):
            k = n[rid]
            return {
                "lmb/probe/host_shift_10_20": {
                    "n": 1000,
                    "min": -1,
                    "max": 1,
                    "med": 0,
                    "thr": over,
                    "n_over": k,
                    "share_over": k / 1000,
                    "worst": -0.5,
                    "worst_at": 1790673670.0,
                    "spans": [[1790673670.0, 1790673671.0, k]],
                }
            }

        with (
            patch_replay("run", side_effect=run),
            patch_replay("column_stats", side_effect=stats),
            patch_replay("diff", return_value={}),
        ):
            out = R.ab("/r", "BAG_X", "10:00:00", "10:00:10", "sa", "sb", "lmb", columns="host_shift_10_20", over=0.3)
            worse = R.ab("/r", "BAG_X", "10:00:00", "10:00:10", "sb", "sa", "lmb", columns="host_shift_10_20", over=0.3)
        self.assertIn("Превышения |x|>0.3", out)
        self.assertIn("запись 367", out)
        self.assertIn("в B меньше (634→157)", out)
        self.assertIn("❗ в B больше", worse)

    def test_mcp_over_parsing(self):
        from orchestrator.core.mcp import bags as M

        self.assertEqual(M._over({"over": "0,3"}), 0.3)
        self.assertIsNone(M._over({"over": ""}))
        self.assertEqual(M._over({"over": "0.3 м"}), 0.3)  # единица после числа — ок
        with self.assertRaises(ValueError):  # не число — ошибка, а не молча «без критерия» (ревью 26.11)
            M._over({"over": "порог"})
        self.assertIsNone(M._over({}))


class TestTap(unittest.TestCase):
    """replay_tap: разбор fields, проверки входа; поля сообщения — на настоящем LocalMap (нужны protobuf и adas_spec)."""

    def test_fields_by_topic(self):
        got = R._tap_fields(
            ["LocalMap", "FusedObjectList/acc"], "LocalMap.host_lane.valid, FusedObjectList/acc.objects"
        )
        self.assertEqual(got, {"LocalMap": ["host_lane.valid"], "FusedObjectList/acc": ["objects"]})
        self.assertEqual(R._tap_fields(["LocalMap"], "host_lane.width"), {"LocalMap": ["host_lane.width"]})
        self.assertIn("начни с топика", R._tap_fields(["LocalMap", "odom"], "host_lane.width"))

    def test_rejects_unknown_topic_and_missing_stand(self):
        with tempfile.TemporaryDirectory() as d, patch_replay("STANDS", Path(d)):
            (Path(d) / "s-x" / "build/Release").mkdir(parents=True)
            (Path(d) / "s-x" / "build/Release/replay").write_text("")
            self.assertIn("tap умеет только", R.tap("/r", "s-x", "BAG", "1", "2", "Bogus"))
            with patch_replay("stands", return_value="—"):
                self.assertIn("не собран", R.tap("/r", "s-none", "BAG", "1", "2", "LocalMap"))
            with patch_replay("_python_build", return_value="собираю") as build:
                self.assertEqual(R.tap("/r", "s-x", "BAG", "1", "2", "LocalMap"), "собираю")
                build.assert_called_once_with("s-x")

    def test_topic_to_short_name(self):
        """Реальные ITC-топики tap (стенд s-ce6e5834d4, 26.11): отладка — по имени типа, одометрия — по таблице;
        чужое — None (сводка покажет), а не молча в первый попавшийся."""
        from orchestrator.core.services.replay import tap_run as T

        want = ["LocalMap", "VisionLaneMarkList", "FusedObjectList/acc", "odom", "fused_odom", "localization", "ldw"]
        cases = {
            "/vehicle/atom/adcu/Localization/Odometry": "odom",
            "/vehicle/atom/adcu/Localization/FusedOdometry": "fused_odom",
            "/vehicle/atom/adcu/Localization/Debug": "localization",
            "/adas/assist_debug/LdwDebug": "ldw",
            "/adas/dynamic_object_fusion/FusedObjectList/acc": "FusedObjectList/acc",
            "/adas/dynamic_object_fusion/FusedObjectList": None,  # не ACC-список
            "/x/LocalMap": "LocalMap",
            "/x/TsrDebug": None,  # tsr не запрошен
        }
        for topic, short in cases.items():
            self.assertEqual(T.short_of(topic, want), short, topic)

    def test_runner_values(self):
        try:
            from adas_spec.vehicle.atom.adcu.local_map_pb2 import LocalMap
        except ImportError:
            self.skipTest("нет adas_spec/protobuf (есть в контейнере)")
        from orchestrator.core.services.replay import tap_run as T

        m = LocalMap()
        m.host_lane.valid = True
        m.host_lane.left.valid = True
        m.host_lane.left.line.coefficients.extend([0.01, 0.0, 1.5])  # y = 0.01 x² + 1.5
        m.host_lane.left.line.start_x, m.host_lane.left.line.length = 0.0, 15.0
        self.assertEqual(T.cell(T.value(m, "host_lane.valid")), "1")
        self.assertEqual(T.value(m, "host_lane.left.line.coefficients"), 3)  # повторяемое без [i] — число
        self.assertAlmostEqual(T.value(m, "host_lane.left.line.coefficients[2]"), 1.5)
        self.assertAlmostEqual(T.value(m, "host_lane.left.line@10"), 2.5)
        self.assertIsNone(T.value(m, "host_lane.left.line@20"))  # за концом линии — пусто, не экстраполяция
        self.assertIsNone(T.value(m, "host_lane.right.line@10"))  # правая не заполнена
        self.assertIsNone(T.value(m, "host_lane.nope"))
        self.assertIsNone(T.value(m, "host_lane.left"))  # путь кончился на сообщении
        self.assertAlmostEqual(T.epoch_s(1788729613957), 1788729613.957)  # мс эпохи (LocalMap)
        self.assertAlmostEqual(T.epoch_s(1788729613957000), 1788729613.957)  # мкс
        self.assertIn("host_lane.left.line.length", T.schema(LocalMap))


if __name__ == "__main__":
    unittest.main()


class TestPinnedVersions(unittest.TestCase):
    """27.11 (ревью): A и B — с одних версий replay и adcu; fetch не прошёл — ошибка, не HEAD клона."""

    def test_fix_check_pins_both_stands_and_repeat(self):
        from orchestrator.core.services.replay import ab as AB

        calls = []

        def stand(pins, root=None, bag=""):
            calls.append(list(pins))
            return "стенд s-0123456789 собирается"

        with (
            mock.patch(
                "orchestrator.core.services.facts.packages",
                return_value={"navigation": "adas/software/navigation/navigation"},
            ),
            patch_replay("_replay_ref", return_value=("replay@master@abcdef12", "abcdef1234567890")),
            patch_replay(
                "_lock_of", return_value=("lock", Path("/x/adas__mw__adcu__adcu_soc_sw_master_1234567890.lock"))
            ),
            patch_replay("stand", side_effect=stand),
        ):
            out = AB.fix_check(None, mr="navigation!426", bag="B", t0="1", t1="2")
        self.assertEqual(calls[0], ["lock@adcu@1234567890", "replay@abcdef1234567890"])
        self.assertEqual(calls[1][:2], calls[0])
        self.assertIn("with=replay@abcdef1234567890,lock@adcu@1234567890", out)

    def test_lock_pinned_sha_skips_master_lookup(self):
        from orchestrator.core.services.replay import stand as ST

        gl = mock.Mock()
        gl.raw_file.return_value = "{}"
        with (
            tempfile.TemporaryDirectory() as d,
            patch_replay("LOCKS", Path(d)),
            mock.patch("orchestrator.core.services.gitlab_api.live.GitlabLive", return_value=gl),
        ):
            label, path = ST._lock_of("lock@adcu@1234567890")
        gl.mr_state.assert_not_called()
        gl.cli.json.assert_not_called()
        self.assertEqual(gl.raw_file.call_args[0][2], "1234567890")
        self.assertIn("@12345678", label)

    def test_replay_ref_fetch_failure_is_error(self):
        from orchestrator.core.services.replay import stand as ST

        with mock.patch.object(
            ST.subprocess, "run", return_value=mock.Mock(returncode=128, stderr="network", stdout="")
        ):
            with self.assertRaises(ST.BagError):
                ST._replay_ref("replay@master")


class TestPrune(unittest.TestCase):
    def test_manual_run_keeps_stand(self):
        """27.11 (ревью): ручной прогон «e0-loc-s-<id>» — стенд в работе, prune его не удаляет."""
        import os
        import time

        from orchestrator.core.services.replay import stand as ST

        with tempfile.TemporaryDirectory() as d:
            stands, runs = Path(d) / "stands", Path(d) / "runs"
            stands.mkdir()
            runs.mkdir()
            old = time.time() - 30 * 86400
            for sid in ("s-0123456789", "s-9999999999"):
                (stands / f"{sid}.json").write_text("{}")
                (stands / sid).mkdir()
                os.utime(stands / f"{sid}.json", (old, old))
            (runs / "e0-loc-s-0123456789").mkdir()
            with patch_replay("STANDS", stands), patch_replay("RUNS", runs):
                out = ST.prune(days=7, dry=True)
        self.assertIn("s-9999999999", out)
        self.assertNotIn("s-0123456789", out)
