"""Здоровье LMB по записи: только обработанные кадры, пустой слот — не граница, окна-нарушения, оценка требований."""

import unittest
from types import SimpleNamespace

from orchestrator.agents.care import node_health as N


def line(a0, conf=80, length=30.0):
    return {"confi": conf, "curve": {"a0": a0, "a1": 0.0, "a2": 0.0, "a3": 0.0, "length": length}}


EMPTY = line(0.0, conf=0, length=0.0)


def ev(c, L):
    return c["a0"] + c["a1"] * L + c["a2"] * L * L + c["a3"] * L**3


CRL = SimpleNamespace(
    valid=lambda ln: ln["confi"] > 50 and ln["curve"]["length"] > 1.0,
    kappa_chord=lambda c, L=15.0: 2.0 * (ev(c, L) - c["a0"] - c["a1"] * L) / (L * L),
    center=lambda lines, L: 0.5 * (ev(lines[0]["curve"], L) + ev(lines[1]["curve"], L)),
)


class TestNodeHealth(unittest.TestCase):
    def test_silence_episode_only_on_processed_frames_and_slots(self):
        raw, lmb = {}, {}
        for i in range(100):
            t = 1000 + i * 40
            raw[t] = {"host": [line(1.8), line(-1.8)]}
            if i % 3 == 2:
                continue  # LMB этот кадр не брал — не «молчание»
            if 40 <= i < 80:
                lmb[t] = {"host": [EMPTY, EMPTY]}  # молчит
            elif i >= 80:
                lmb[t] = {"host": [line(1.8), EMPTY]}  # одна граница: пустой слот не сдвигает центр
            else:
                lmb[t] = {"host": [line(1.8), line(-1.8)]}
        r = N.measure(CRL, raw, lmb)
        m = r["metrics"]
        self.assertEqual(m["frames_raw"], 100)
        self.assertLess(m["frames"], 100)
        self.assertEqual(m["shift_gt1_frac"], 0.0)
        self.assertTrue(any(e["kind"] == "молчит при паре на входе" for e in r["episodes"]))

    def test_evaluate_parity_value_and_unmeasurable(self):
        reqs = [
            {"id": "A", "title": "a", "check": "dataset", "criterion": {"checks": [{"metric": "out_frac_any", "op": "parity"}]}},
            {"id": "B", "title": "b", "check": "dataset", "criterion": {"checks": [{"metric": "dead_reckon_frac", "op": "<=", "value": 0.1}]}},
            {"id": "C", "title": "c", "check": "source", "criterion": {"items": []}},
        ]
        out = N.evaluate(reqs, {"out_frac_any": 0.5, "frames": 100}, N.PARITY)
        self.assertEqual([(q["id"], q["verdict"]) for q in out], [("A", "нарушено"), ("B", "нет данных")])
        self.assertEqual(out[1]["checks"][0][1], "по записи не считается")


if __name__ == "__main__":
    unittest.main()


class SelectAllBags(unittest.TestCase):
    def test_non_rollout_build_is_grouped_by_sha_and_laptops_skipped(self):
        import os
        import tempfile
        from types import SimpleNamespace
        from unittest import mock

        from orchestrator.agents.care import node_health as NH
        from orchestrator.core.ledger import Ledger
        from orchestrator.core.settings import Settings

        d = tempfile.mkdtemp(prefix="nh_")
        logs = []
        ctx = SimpleNamespace(
            settings=Settings({}), ledger=Ledger(os.path.join(d, "l.sqlite3")),
            log=SimpleNamespace(info=logs.append),
        )
        rows = [
            {"bag_name": "BAG_A", "duration": 600, "vehicle": "pt-1045", "adas_root_commit": "0aca5c9e01ff"},
            {"bag_name": "BAG_B", "duration": 600, "vehicle": "pt-1045", "adas_root_commit": "1111111111"},
            {"bag_name": "BAG_C", "duration": 900, "vehicle": "laptop-4", "adas_root_commit": "0aca5c9e01ff"},
            {"bag_name": "BAG_D", "duration": 60, "vehicle": "pt-1045", "adas_root_commit": "0aca5c9e01ff"},
        ]
        vers = {"0aca5c9e01ff": [], "1111111111": ["2026.47.3"]}
        with mock.patch("orchestrator.services.bags.catalog", return_value=rows), \
                mock.patch("orchestrator.agents.care.ride_review.ride_versions", lambda c, b, s: vers[s]):
            out = NH.select(ctx, None)
        self.assertEqual([(o["bag"], o["versions"]) for o in out],
                         [("BAG_A", ["сборка 0aca5c9e0"]), ("BAG_B", ["2026.47.3"])])


class EpisodesGap(unittest.TestCase):
    def test_gap_between_bad_frames_splits_episode(self):
        from orchestrator.agents.care import node_health as NH

        ts = [0, 40, 80, 120_000, 120_040]  # два кадра далеко друг от друга — не одно окно на 2 минуты
        self.assertEqual(NH._episodes(ts, [True] * 5, 1000), [])
        run = list(range(0, 1600, 40))
        self.assertEqual(NH._episodes(run, [True] * len(run), 1000), [(0, 1560)])


class MeasureCatchesRealBugs(unittest.TestCase):
    """23.11: после правок (правдоподобная пара, переходы J3, захват) замер не должен терять настоящие дефекты."""

    class Crl:
        @staticmethod
        def valid(line):
            return line["confi"] > 50 and line["curve"]["length"] > 1.0

        @staticmethod
        def center(lines, x):
            return 0.5 * (lines[0]["curve"]["a0"] + lines[1]["curve"]["a0"])

        @staticmethod
        def kappa_chord(curve):
            return 0.0

    @staticmethod
    def lanes(l, r, n=2):
        mk = lambda a0: {"confi": 90, "curve": {"a0": a0, "length": 30.0}}
        return {"host": [mk(l), mk(r)] if n else [{"confi": 0, "curve": {"a0": 0, "length": 0}}] * 2}

    def test_silence_and_stuck_lane_are_still_flagged(self):
        from orchestrator.agents.care import node_health as NH

        raw, lmb = {}, {}
        for i in range(500):  # 20 с по 40 мс, полоса 3,6 м
            t = 1_000_000 + i * 40
            raw[t] = self.lanes(1.8, -1.8)
            if 100 <= i < 150:  # 2 с молчания LMB при нормальной полосе
                lmb[t] = self.lanes(0, 0, n=0)
            elif 300 <= i < 330:  # 1,2 с LMB на соседней полосе (+3,6 м), J3 не прыгал
                lmb[t] = self.lanes(5.4, 1.8)
            else:
                lmb[t] = self.lanes(1.8, -1.8)
        res = NH.measure(self.Crl, raw, lmb)
        kinds = {e["kind"].split(" до")[0] for e in res["episodes"]}
        self.assertIn("молчит при паре на входе", kinds)
        self.assertIn("центр полосы смещён", kinds)
        self.assertGreater(res["metrics"]["shift_gt1_frac"], 0)
