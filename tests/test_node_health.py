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


class SummaryTitle(unittest.TestCase):
    def test_root_is_short_title_and_violations(self):
        runs = [
            {"reqs": [{"id": "R1", "title": "пара", "verdict": "нарушено"}, {"id": "R2", "title": "горизонт", "verdict": "ok"}]},
            {"reqs": [{"id": "R1", "title": "пара", "verdict": "ok"}, {"id": "R3", "title": "поворот", "verdict": "нет данных"}]},
        ]
        text, _ = N._summary("2026.46.4", runs, {"R1": {"bad": 0, "n": 2}})
        self.assertEqual(
            text.splitlines(),
            [
                "📈 **Здоровье LMB · накат 2026.46.4** — замечаний 1",
                "- R1 «пара» — бэгов: 1 из 2, ↑ хуже",
                "остальные 1 — без нарушений",  # R3 без оценки — не считается
            ],
        )

    def test_clean_and_build(self):
        runs = [{"reqs": [{"id": "R2", "title": "горизонт", "verdict": "ok"}]}]
        text, _ = N._summary("сборка abc123", runs, {})
        self.assertEqual(text.splitlines(), ["📈 **Здоровье LMB · сборка abc123** — замечаний 0", "все 1 — без нарушений"])


class ReportThread(unittest.TestCase):
    def test_root_is_one_line_and_summary_reply_is_edited_in_place(self):
        import json
        import os
        import tempfile

        from orchestrator.core.context import Context, Logger
        from orchestrator.core.ledger import Ledger
        from orchestrator.core.settings import Settings

        posts, edits = [], []

        class MM:
            def post_thread(self, channel, text, root=None):
                posts.append((text, root))
                return f"p{len(posts)}"

            def update_post(self, pid, text):
                edits.append((pid, text))

        ctx = Context(
            Settings({"notify": {"channel": "orc"}}),
            SimpleNamespace(mattermost=MM()),
            Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
        run = {
            "bag": "BAG_A", "versions": ["2026.46.4"], "t_start": 0, "metrics": {}, "episodes": [],
            "reqs": [{"id": "R1", "title": "пара", "verdict": "нарушено", "checks": []}],
        }
        ctx.ledger.set_state("node_health.lmb.BAG_A", json.dumps(run, ensure_ascii=False))

        N.report(ctx, [run])
        self.assertEqual(posts[0], ("📈 **Здоровье LMB · накат 2026.46.4** — замечаний 1", None))
        self.assertEqual(posts[1], ("- R1 «пара» — бэгов: 1 из 1", "p1"))
        self.assertTrue(posts[2][0].startswith("**BAG_A**") and posts[2][1] == "p1")

        N.report(ctx, [run])  # следующий замер той же версии: корень и сводка правятся, сводка не дублируется
        self.assertEqual(edits, [("p1", posts[0][0]), ("p2", posts[1][0])])
        self.assertEqual([p[0][:9] for p in posts[3:]], ["**BAG_A**"])
