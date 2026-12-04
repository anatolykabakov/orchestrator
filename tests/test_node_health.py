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
            {
                "id": "A",
                "title": "a",
                "check": "dataset",
                "criterion": {"checks": [{"metric": "out_frac_any", "op": "parity"}]},
            },
            {
                "id": "B",
                "title": "b",
                "check": "dataset",
                "criterion": {"checks": [{"metric": "dead_reckon_frac", "op": "<=", "value": 0.1}]},
            },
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
            settings=Settings({}),
            ledger=Ledger(os.path.join(d, "l.sqlite3")),
            log=SimpleNamespace(info=logs.append),
        )
        rows = [
            {"bag_name": "BAG_A", "duration": 600, "vehicle": "pt-1045", "adas_root_commit": "0aca5c9e01ff"},
            {"bag_name": "BAG_B", "duration": 600, "vehicle": "pt-1045", "adas_root_commit": "1111111111"},
            {"bag_name": "BAG_C", "duration": 900, "vehicle": "laptop-4", "adas_root_commit": "0aca5c9e01ff"},
            {"bag_name": "BAG_D", "duration": 60, "vehicle": "pt-1045", "adas_root_commit": "0aca5c9e01ff"},
        ]
        vers = {"0aca5c9e01ff": [], "1111111111": ["2026.47.3"]}
        with (
            mock.patch("orchestrator.services.bags.catalog", return_value=rows),
            mock.patch("orchestrator.agents.care.ride.ride_review.ride_versions", lambda c, b, s: vers[s]),
        ):
            out = NH.select(ctx, None)
        out = [o for o in out if o["node"] == "lmb"]  # 24.11: бег выбирается на каждую включённую ноду
        self.assertEqual(
            [(o["bag"], o["versions"]) for o in out], [("BAG_A", ["сборка 0aca5c9e0"]), ("BAG_B", ["2026.47.3"])]
        )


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


class GenericScheme(unittest.TestCase):
    """23.11: общая схема — критерии оркестратора поверх реестра, «не выполнено» в реестре — известно, кадровые метрики."""

    def test_overlay_adds_checks_and_registry_unmet_is_known(self):
        from orchestrator.agents.care.node_health import core

        reqs = [
            {"id": "T3", "title": "темп", "check": "source", "status": "unmet"},
            {"id": "S3", "title": "слоты", "check": "source", "status": "partial"},
            {"id": "X", "title": "без критериев", "check": "source"},
        ]
        overlay = {
            "T3": [{"metric": "processed_frac", "op": ">=", "value": 0.95, "support": ["frames", 1]}],
            "S3": [{"metric": "lcs_on_lane_change", "op": ">=", "value": 0.9, "support": ["lane_change_events", 1]}],
        }
        out = core.evaluate(
            reqs,
            {"frames": 10, "processed_frac": 0.72, "lane_change_events": 3, "lcs_on_lane_change": 0.0},
            {},
            overlay,
        )
        self.assertEqual([(q["id"], q["verdict"]) for q in out], [("T3", "известно"), ("S3", "нарушено")])
        self.assertEqual(out[1]["checks"][0][4], "оркестратор")

    def test_frame_metrics_from_output_fields(self):
        from orchestrator.agents.care.node_health import lmb as L

        def ln(a0, st=2, typ=2, life=0):
            return {"curve": {"a0": a0, "length": 30.0}, "track_status": st, "type": typ, "color": 1, "life_time": life}

        raw, out = {}, {}
        for i in range(60):  # 30 Гц вход, LMB берёт каждый второй кадр, лаг 20 мс
            t = 1_000 + i * 33
            raw[t] = {"host": [ln(1.8), ln(-1.8)], "rec": t + 250.0, "lane_change_status": 1 if 30 <= i < 35 else 0}
            if i % 2 == 0:
                st = 3 if 10 <= i < 30 else 2  # 20 кадров счисления подряд (~660 мс)
                out[t] = {
                    "host": [ln(1.8, st), ln(-1.8, st)],
                    "rec": t + 270.0,
                    "frame_num": 0,
                    "lane_change_status": 0,
                }
        m, w = L.frame_metrics(raw, out, L.CONFIG_DEFAULTS)
        self.assertEqual(m["processed_frac"], 0.5)
        self.assertEqual(m["frame_num_nonzero"], 0.0)
        self.assertEqual(m["lmb_lag_med_ms"], 20.0)
        self.assertEqual((m["lane_change_events"], m["lcs_on_lane_change"]), (1, 0.0))
        self.assertGreater(m["hold_max_ms"], 500)
        self.assertTrue(w["hold_max_ms"])
        self.assertEqual(m["measured_without_obs"], 0.0)


class FunctionChecks(unittest.TestCase):
    """24.11: критерии функций по сигналам — never / implies, scope, неизвестное значение не «нарушено»."""

    def _run(self, c, series):
        from orchestrator.agents.care.node_health import fn
        from orchestrator.services.bags.signals import Series

        ser = {n: Series(r, 2000) for n, r in series.items()}
        ts = sorted({t for s in ser.values() for t in s.t})
        return fn.run_check(c, ts, lambda t: (lambda n: ser[n].at(t) if n in ser else None))

    def test_implies_with_delay_and_scope(self):
        spd = [(t, 150.0 if 2000 <= t < 8000 else 100.0) for t in range(0, 10000, 250)]
        mode = [(t, "OVERRIDE" if 3500 <= t < 8000 else "ACTIVE") for t in range(0, 10000, 250)]
        c = {
            "kind": "implies",
            "if": {"sig": "v", "op": ">", "value": 135},
            "then": {"sig": "m", "op": "==", "value": "OVERRIDE"},
            "after_ms": 1000,
        }
        r = self._run(c, {"v": spd, "m": mode})
        self.assertEqual(r["violations"], 1)  # 3000…3250: держится ≥ 1 с, а режим ещё не сменился
        c["after_ms"] = 2000
        self.assertEqual(self._run(c, {"v": spd, "m": mode})["violations"], 0)

    def test_never_for_ms_and_unknown(self):
        st = [(t, "ACTIVE" if 1000 <= t < 4000 else "STANDBY") for t in range(0, 6000, 250)]
        gear = [(t, "P") for t in range(0, 2500, 250)]  # дальше сигнал пропал (устарел) — неизвестно
        c = {
            "kind": "never",
            "cond": {"all": [{"sig": "s", "op": "==", "value": "ACTIVE"}, {"sig": "g", "op": "==", "value": "P"}]},
            "for_ms": 500,
        }
        r = self._run(c, {"s": st, "g": gear})
        self.assertEqual(r["violations"], 1)
        self.assertLessEqual(r["windows"][0][1], 4000)


class FunctionChecks2(unittest.TestCase):
    """24.11 (сверка агентами): опора — по реально проверенному; запрещённый прямой переход."""

    def _run(self, c, series, stale=2000):
        from orchestrator.agents.care.node_health import fn
        from orchestrator.services.bags.signals import Series

        ser = {n: Series(r, stale) for n, r in series.items()}
        ts = sorted({t for s in ser.values() for t in s.t})
        return fn.run_check(c, ts, lambda t: (lambda n: ser[n].at(t) if n in ser else None))

    def test_implies_never_triggered_has_no_support(self):
        v = [(t, 50.0) for t in range(0, 20000, 250)]
        m = [(t, "ACTIVE") for t in range(0, 20000, 250)]
        c = {
            "kind": "implies",
            "if": {"sig": "v", "op": ">", "value": 135},
            "then": {"sig": "m", "op": "==", "value": "OVR"},
        }
        self.assertEqual(self._run(c, {"v": v, "m": m})["support_ms"], 0)

    def test_no_transition(self):
        st = [(0, "FAILURE"), (250, "OFF"), (500, "STANDBY"), (750, "FAILURE"), (1000, "STANDBY")]
        c = {"kind": "no_transition", "sig": "s", "from": ["FAILURE"], "to": ["OFF"]}
        r = self._run(c, {"s": st})
        self.assertEqual(r["violations"], 1)


class ReportGrouping(unittest.TestCase):
    """24.11: за ночь 20 тредов (функция × коммит) и 57 ответов «🟢 нет нарушений» — теперь один тред здоровья в
    день, ответ — только бег с новым нарушением."""

    def test_one_thread_per_group_and_replies_only_for_violations(self):
        import json as _j
        import os
        import tempfile
        import time as _t

        from orchestrator.agents.care.node_health import NODES, core
        from orchestrator.core.ledger import Ledger
        from orchestrator.core.settings import Settings

        fns = [n for n in NODES if n != "lmb"][:2]
        if len(fns) < 2:
            self.skipTest("нет конфигов функций")
        led = Ledger(os.path.join(tempfile.mkdtemp(prefix="nhr_"), "l.sqlite3"))
        posts = []

        class MM:
            def post_thread(self, target, text, root=None):
                posts.append((root, text))
                return f"p{len(posts)}"

            def update_post(self, pid, text):
                posts.append(("upd:" + pid, text))

        def run(node, bag, bad, sha):
            r = {
                "bag": bag,
                "node": node,
                "versions": [f"сборка {sha}"],
                "sha": sha,
                "at": _t.time(),
                "t_start": 0,
                "reqs": [
                    {"id": "ADAS.X.SM.REQ.001", "title": "t", "verdict": "нарушено" if bad else "ok", "checks": []}
                ],
            }
            led.set_state(core.k_run(node, bag), _j.dumps(r, ensure_ascii=False))
            return r

        new = [
            run(fns[0], "B1", True, "aaa"),
            run(fns[1], "B1", False, "aaa"),
            run(fns[0], "B2", False, "bbb"),
            run("lmb", "B1", False, "aaa"),
        ]
        ctx = SimpleNamespace(
            ledger=led,
            dry_run=False,
            settings=Settings({"notify": {"channel": "c"}}),
            services=SimpleNamespace(mattermost=MM()),
            log=SimpleNamespace(info=lambda *a: None),
        )
        core.report(ctx, new)
        roots = [t for r, t in posts if r is None]
        replies = [t for r, t in posts if r and not r.startswith("upd:")]
        self.assertEqual(len(roots), 1)  # 24.11: один тред здоровья в день — все ноды и версии
        self.assertEqual(len(replies), 1)  # ответ — только бег с нарушением
        self.assertIn("🔴 1", roots[0])
        core.report(ctx, [run(fns[1], "B3", True, "ccc")])  # второй прогон за день — тот же тред, корень правится
        self.assertEqual(len([t for r, t in posts if r is None]), 1)
        self.assertTrue(any(r and r.startswith("upd:") for r, _t in posts))


class ReviewFixes(unittest.TestCase):
    """Ревью 26.11: п.25 (бег без вердиктов — не 🟢), п.23 (бег без GNSS — кэш, не перебор каждые 6 ч)."""

    def test_blank_run_is_not_green(self):
        from orchestrator.agents.care.node_health import core

        nd = SimpleNamespace(title="LMB")
        runs = [{"reqs": [{"id": "a", "verdict": "нет данных"}]}, {"reqs": [{"id": "b", "verdict": "ok"}]}]
        line = core.node_line(nd, runs)
        self.assertIn("🟢 1", line)
        self.assertIn("⚪ 1 без данных", line)

    def test_missing_gnss_is_cached(self):
        import json
        import os
        import tempfile
        from unittest import mock

        from orchestrator.core.ledger import Ledger
        from orchestrator.services.bags import BagError
        from orchestrator.services.bags import fitness as F

        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        store = mock.Mock()
        store.return_value.fetch.side_effect = BagError("топика /GNSSInfo нет в скачанном")
        with mock.patch("orchestrator.services.bags.BagStore", store):
            why, m = F.motion_check(led, "/tmp", "BAG_X")
        self.assertTrue(why and m.get("no_gnss"))
        self.assertTrue(json.loads(led.get_state("bag_fit.BAG_X", ""))["m"]["no_gnss"])
