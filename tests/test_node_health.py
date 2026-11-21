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
