"""Бэги: окно по именам сегментов, время, имена топиков, маски полей, безопасное условие grep."""

import datetime as dt
import os
import tempfile
import unittest

from orchestrator.core.services.bags import read as R
from orchestrator.core.services.bags import BagError, BagStore, parse_time, topic_dir

BAG = "BAG_2026_09_03_10_27_23"


def _ms(hhmmss: str) -> int:
    t = dt.datetime.strptime(f"2026-09-03 {hhmmss}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
    return int(t.timestamp() * 1000)


class TestTime(unittest.TestCase):
    def test_utc_clock_in_bag_day(self):
        self.assertEqual(parse_time("10:30:37.905", BAG, None), _ms("10:30:37") + 905)

    def test_relative_needs_start(self):
        self.assertEqual(parse_time("+195.5", BAG, _ms("10:27:23")), _ms("10:27:23") + 195_500)
        with self.assertRaises(BagError):
            parse_time("+1", BAG, None)

    def test_iso(self):
        self.assertEqual(parse_time("2026-09-03T10:30:28", BAG, None), _ms("10:30:28"))
        self.assertEqual(parse_time("2026-09-03T10:30:28.5Z", BAG, None), _ms("10:30:28") + 500)

    def test_epoch(self):
        self.assertEqual(parse_time("1788431437905", BAG, None), 1788431437905)
        self.assertEqual(parse_time("1788431437.905", BAG, None), 1788431437905)


class TestNames(unittest.TestCase):
    def test_topic_dir(self):
        self.assertEqual(
            topic_dir("objects/VisionLaneMarkList"), "__engineering__adcu__debug__ZMQ__objects__VisionLaneMarkList"
        )
        self.assertEqual(topic_dir("/metrics/features/acc_da"), "__metrics__features__acc_da")
        self.assertEqual(topic_dir("__J3__debug__ZMQ__camera"), "__J3__debug__ZMQ__camera")


class TestWindow(unittest.TestCase):
    """Сегменты — по местному времени начала в имени (пояс +3); конец — начало следующего."""

    def test_picks_overlapping_segments_bin_and_idx(self):
        d = "__engineering__adcu__debug__ZMQ__Sys_time"
        names = ["2026_09_03_13_30_10", "2026_09_03_13_30_20", "2026_09_03_13_30_30", "2026_09_03_13_30_40"]
        seg = [(f"{d}/{n}.{ext}", 0, 1) for n in names for ext in ("bin", "idx")]
        keep = BagStore._window(seg, _ms("10:30:25"), _ms("10:30:33"), zone_h=3)
        got = sorted({m[0].split("/")[1].split(".")[0] for m in keep})
        self.assertEqual(got, ["2026_09_03_13_30_20", "2026_09_03_13_30_30"])
        self.assertEqual(len(keep), 4)  # .bin и .idx каждого


class TestMasksAndWhere(unittest.TestCase):
    def test_mask_brackets_are_literal(self):
        flat = {"host_line[0].confi": 99, "host_line[1].confi": 75, "host_line.len": 2}
        self.assertEqual(R._select(flat, ["host_line[*].confi"]), {"host_line[0].confi": 99, "host_line[1].confi": 75})

    def test_mask_without_index_matches_all_elements(self):
        flat = {"host_line[0].confi": 99, "host_line[1].confi": 75, "host_line.len": 2}
        self.assertEqual(R._select(flat, ["host_line.confi"]), {"host_line[0].confi": 99, "host_line[1].confi": 75})

    def test_where_allows_fields_and_math(self):
        R.compile_where("abs(d('host_line[1].curve_info.poly_coeff.const_coeff')) > 0.3 and f('x') == 'A'")

    def test_where_rejects_code(self):
        for bad in (
            "__import__('os').system('id')",
            "f('a').__class__",
            "open('/etc/passwd')",
            "[x for x in (1,)]",
            "lambda: 1",
        ):
            with self.assertRaises(BagError, msg=bad):
                R.compile_where(bad)


@unittest.skipUnless(__import__("importlib").util.find_spec("google"), "нет protobuf")
class TestFlatten(unittest.TestCase):
    def test_nested_repeated_enum(self):
        from google.protobuf import descriptor_pb2

        fdp = descriptor_pb2.FileDescriptorProto(name="a.proto")
        m = fdp.message_type.add(name="M")
        m.field.add(name="x", number=1, type=1, label=1)
        flat = R.flatten(fdp)
        self.assertEqual(flat["name"], "a.proto")
        self.assertEqual(flat["message_type.len"], 1)
        self.assertEqual(flat["message_type[0].field[0].name"], "x")
        self.assertEqual(flat["message_type[0].field[0].type"], "TYPE_DOUBLE")


@unittest.skipUnless(__import__("importlib").util.find_spec("google"), "нет protobuf")
class TestFlattenMap(unittest.TestCase):
    def test_map_fields(self):
        from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

        fdp = descriptor_pb2.FileDescriptorProto(name="m.proto", package="t", syntax="proto3")
        m = fdp.message_type.add(name="M")
        e = m.nested_type.add(name="StatsEntry")
        e.options.map_entry = True
        e.field.add(name="key", number=1, type=9, label=1)
        e.field.add(name="value", number=2, type=1, label=1)
        m.field.add(name="stats", number=1, type=11, label=3, type_name=".t.M.StatsEntry")
        pool = descriptor_pool.DescriptorPool()
        pool.Add(fdp)
        cls = message_factory.GetMessageClass(pool.FindMessageTypeByName("t.M"))
        msg = cls()
        msg.stats["control"] = 9.5
        msg.stats["planner"] = 20.0
        flat = R.flatten(msg)
        self.assertEqual(flat["stats.len"], 2)
        self.assertEqual(flat["stats[control]"], 9.5)
        self.assertEqual(flat["stats[planner]"], 20.0)


@unittest.skipUnless(__import__("importlib").util.find_spec("google"), "нет protobuf")
class TestFlattenLong(unittest.TestCase):
    def test_more_than_64_elements(self):
        """LinuxStats: у atom_app >64 потоков — потоки за 64-м тоже должны быть видны."""
        from google.protobuf import descriptor_pb2

        fdp = descriptor_pb2.FileDescriptorProto(name="a.proto")
        for i in range(100):
            fdp.message_type.add(name=f"M{i}")
        flat = R.flatten(fdp)
        self.assertEqual(flat["message_type.len"], 100)
        self.assertEqual(flat["message_type[99].name"], "M99")


@unittest.skipUnless(__import__("importlib").util.find_spec("numpy"), "нет numpy")
class TestSpectrum(unittest.TestCase):
    def test_finds_sine_in_band(self):
        import math
        import random

        random.seed(1)
        ts = [i * 10 for i in range(6000)]  # 60 с, 100 Гц, с джиттером меток ниже
        ts = [t + random.choice((0, 0, 0, 3, -2)) for t in ts]
        vals = [1.0 * math.sin(2 * math.pi * 0.45 * t / 1000) + 0.02 * t / 1000 + random.gauss(0, 0.1) for t in ts]
        out = R.spectrum(ts, vals, 0.2, 3)
        self.assertIn("пик 0.45 Гц", out)
        amp = float(out.split("амплитуда ")[1].split(",")[0])
        self.assertAlmostEqual(amp, 1.0, delta=0.15)

    def test_short_window_refused(self):
        self.assertIn("короче двух периодов", R.spectrum(list(range(0, 5000, 10)), [0.0] * 500, 0.2, 3))

    def test_period_distribution(self):
        """10 мс такт в мкс: 2 пропуска по 30 мс и пачка 2 мс → перцентили, гистограмма, счётчики."""
        ts, t = [], 1_793_000_000_000_000
        for i in range(1000):
            t += 30_000 if i in (100, 500) else 2_000 if i == 700 else 10_000
            ts.append(t)
        out = R.period_stats(ts, 10)
        self.assertIn("p50=10.00", out)
        self.assertIn("max=30.00", out)
        self.assertIn(">25 мс 0.2%", out)
        self.assertIn("<5 мс 0.1%", out)

    def test_band_parse(self):
        self.assertEqual(R.parse_band("0.2-3"), (0.2, 3.0))
        with self.assertRaises(BagError):
            R.parse_band("3-0.2")


class TestBuildInfo(unittest.TestCase):
    """bag_build: снимок в params.json в текущем сеансе — сборка; meta от следующей установки — нет."""

    def test_pick_snapshot_in_session(self):
        import json as _j
        from unittest import mock
        from orchestrator.core.services.bags import BagStore, build_info

        root = tempfile.mkdtemp(prefix="bb_")
        b = os.path.join(root, "BAG_2026_11_10_11_04_49")
        os.makedirs(os.path.join(b, "meta", "versions_adas"))
        os.makedirs(os.path.join(b, "meta", "logs", "x", "tmp_logs", "redirected"))
        open(os.path.join(b, "meta", "logs", "x", "tmp_logs", "redirected", "bev_2026-11-10T14:01:10.log"), "w").close()
        _j.dump(
            {"root": {"commit": "614ac398", "date": "d2", "message": "later"}},
            open(os.path.join(b, "meta", "versions_adas", "2026_11_10_11_49_03.json"), "w"),
        )
        _j.dump(
            {
                "zone_delta_hours": 3,
                "start_time": 1794308689576230912,
                "stop_time": 1794309195130931968,
                "adas_version": {
                    "source_fname": "/r/meta/versions_adas/2026_11_10_11_04_16.json",
                    "root": {"commit": "096a31c2", "date": "d1", "message": "rebase"},
                },
            },
            open(os.path.join(b, "params.json"), "w"),
        )
        st = BagStore(root)
        with (
            mock.patch.object(st, "fetch"),
            mock.patch.object(st, "topics", return_value=[{"topic": "/engineering/adcu/debug/ZMQ/LinuxStats"}]),
        ):
            out = build_info(st, "BAG_2026_11_10_11_04_49")
        self.assertIn("bev стартовал 11:01:10 UTC", out)
        self.assertIn("СБОРКА: adcu_soc_sw 096a31c2", out)
        self.assertIn("614ac398", out)
        self.assertIn("после начала бэга (от следующей установки)", out)
        self.assertIn("LinuxStats есть", out)


class TestNodeHealth(unittest.TestCase):
    """bag_nodehealth: приращение счётчиков за окно, максимум gauges, сводка нод не в норме."""

    def _fr(self, fired, missed, p95, status="STATUS_OK"):
        return {
            "nodes[0].name": "Control",
            "nodes[0].status": status,
            "nodes[0].reasons[0]": "timer misses",
            "nodes[0].timers[0].name": "Control/control",
            "nodes[0].timers[0].status": status,
            "nodes[0].timers[0].counters[timer.fired_total]": fired,
            "nodes[0].timers[0].counters[timer.missed_total]": missed,
            "nodes[0].timers[0].gauges[timer.p95_cb_us]": p95,
            "nodes[0].subscriptions[0].name": "Control//vehicle/atom/adcu/ChassisPacket",
            "nodes[0].subscriptions[0].counters[sub.dropped_total]": 0,
            "nodes[1].name": "Assistant",
            "nodes[1].status": "STATUS_OK",
        }

    def test_window_deltas_and_overview(self):
        from unittest import mock

        frames = [(1000, self._fr(100, 5, 900.0)), (2000, self._fr(1100, 7, 1700.0, "STATUS_DEGRADED"))]
        with mock.patch.object(R, "frames", return_value=iter(frames)):
            out = R.nodehealth("/r", "B", "control")
        self.assertIn("тиков 1000, пропущено 2 (0.20%)", out)
        self.assertIn("p95_cb_us max 1700", out)
        with mock.patch.object(R, "frames", return_value=iter(frames)):
            self.assertIn("Control: timer misses", R.nodehealth("/r", "B"))


class TestRawStruct(unittest.TestCase):
    """DaDebug — сырая C++-структура: раскладка aarch64, вариант по длине кадра."""

    def _frame(self, size: int, **vals) -> bytes:
        import struct

        from orchestrator.core.services.bags.raw import _PRIM, RAW

        buf = bytearray(size)
        for path, typ, off in RAW["navigation/DaDebug"][size][1]:
            if path in vals:
                struct.pack_into("<" + _PRIM[typ][0], buf, off, vals[path])
        return bytes(buf)

    def test_sizes_match_navigation_headers(self):
        from orchestrator.core.services.bags.raw import RAW

        self.assertEqual(sorted(RAW["navigation/DaDebug"]), [232, 240])  # eebca02 / rides

    def test_decode_both_versions(self):
        from orchestrator.core.services.bags.raw import decode, layout_for

        v = layout_for("/engineering/adcu/debug/ZMQ/navigation/DaDebug")
        for size in (232, 240):
            f = decode(
                v,
                self._frame(
                    size,
                    timestamp_us=3583286362,
                    da_status=12,
                    **{
                        "gates.body_closed": True,
                        "can.ADCU_DA_Mode": 9,
                        "can.ADCU_ACC_Ax_Req": 0.25,
                        "vehicle_speed_kmh": 56.3,
                        "vehicle_signal_age_ms": 4,
                    },
                ),
            )
            self.assertEqual((f["timestamp_us"], f["da_status"], f["can.ADCU_DA_Mode"]), (3583286362, 12, 9))
            self.assertTrue(f["gates.body_closed"])
            self.assertFalse(f["gates.gear_is_drive"])
            self.assertEqual(
                (f["can.ADCU_ACC_Ax_Req"], f["vehicle_speed_kmh"], f["vehicle_signal_age_ms"]), (0.25, 56.3, 4)
            )
        self.assertIn("centerLineHeading", decode(v, self._frame(240))["_layout"])

    def test_not_a_struct_falls_through(self):
        from orchestrator.core.services.bags.raw import decode, layout_for

        v = layout_for("/x/navigation/DaDebug")
        self.assertIsNone(decode(v, b"\x02" * 240))  # bool не 0/1 — не эта структура
        self.assertIsNone(decode(v, b"\x00" * 100))  # длина не та (protobuf после перевода на POD)


if __name__ == "__main__":
    unittest.main()


class TestPassport(unittest.TestCase):
    def test_lock_pins(self):
        from orchestrator.core.services.bags import lock_pins

        lock = (
            '"navigation/0.14.1-26-gec907d2f@atom/mr-254#ec907d2f%1794517302.5",'
            ' "appware/2.7.0@atom/stable#8e10%1794498688.9", "adas-spec/1.26.3@atom/stable#1f51%1"'
        )
        self.assertEqual(
            lock_pins(lock),
            {
                "navigation": "0.14.1-26-gec907d2f@atom/mr-254",
                "appware": "2.7.0@atom/stable",
                "adas-spec": "1.26.3@atom/stable",
            },
        )

    def test_passport_cached_only_when_pins_known(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from orchestrator.core.services.bags import build as B  # passport зовёт build_info своего модуля

        root = Path(tempfile.mkdtemp())
        (root / "BAG_X").mkdir()
        store = mock.Mock(root=root)
        with mock.patch.object(B, "build_info", return_value="СБОРКА: не определить") as bi:
            B.passport(store, "BAG_X")
            B.passport(store, "BAG_X")
        self.assertEqual(bi.call_count, 2)  # без пинов не кэшируем
        with mock.patch.object(B, "build_info", return_value="пакеты (conan.lock коммита): navigation 1") as bi:
            B.passport(store, "BAG_X")
            self.assertEqual(B.passport(store, "BAG_X"), "пакеты (conan.lock коммита): navigation 1")
        self.assertEqual(bi.call_count, 1)
