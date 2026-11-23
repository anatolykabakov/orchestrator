import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.infra import backlog as B
from orchestrator.core.ledger import Ledger


class Ctx(SimpleNamespace):
    pass


def ctx_with(ask=None, run=None):
    led = Ledger(os.path.join(tempfile.mkdtemp(prefix="bl_"), "l.sqlite3"))
    eng = SimpleNamespace(ask_json=ask or (lambda p, **k: {}), run=run or (lambda p, **k: ("", "")))
    return Ctx(ledger=led, dry_run=False, services=SimpleNamespace(opencode=eng),
               log=SimpleNamespace(info=lambda *a: None, warn=lambda *a: None))


class Backlog(unittest.TestCase):
    def test_findings_glued_into_theme_and_counted(self):
        ctx = ctx_with(ask=lambda p, **k: {"items": [{"n": 1, "theme": "", "title": "каталог инструментов пересылается"},
                                                     {"n": 2, "theme": "", "title": "каталог инструментов пересылается"}]})
        for sid in ("s1", "s2"):
            ctx.ledger.set_state(f"review.session.{sid}", json.dumps(
                {"name": sid, "at": __import__("time").time(), "findings": [{"severity": "major", "evidence": "каталог 8 раз", "fix": "кэш", "where": "x.py"}]}))
        self.assertEqual(B.ingest_orc(ctx), 2)
        th = B._themes(ctx, "orc")
        self.assertEqual(len(th), 1)
        self.assertEqual(next(iter(th.values()))["count"], 2)
        self.assertEqual(B.ingest_orc(ctx), 0)  # уже взятые сессии повторно не берутся

    def test_verify_without_ref_is_unproven(self):
        out = json.dumps({"verdict": "confirmed", "premises": [{"claim": "x", "ref": None}], "why": "w"})
        ctx = ctx_with(run=lambda p, **k: (out, "sid"))
        B._save(ctx, "orc", "t1", {"title": "t", "count": 3, "examples": ["e"], "fresh": True})
        B.verify_orc(ctx)
        self.assertEqual(B._themes(ctx, "orc")["t1"]["verdict"], "unproven")

    def test_node_verdicts(self):
        self.assertEqual(B._node_verdict({"deviation": "ADAS-50723: x", "bags": {}}), "known")
        sus = {"bags": {"b": {"evidence": [{"suspect": True}, {"suspect": True}]}}}
        self.assertEqual(B._node_verdict(sus), "measure_suspect")
        cand = {"bags": {"b": {"evidence": [{"suspect": True}, {"suspect": False}]}}}
        self.assertEqual(B._node_verdict(cand), "lmb_candidate")

    def test_digest_lists_open_themes(self):
        ctx = ctx_with()
        B._save(ctx, "orc", "a", {"title": "каталог пересылается", "count": 5, "examples": [], "verdict": "confirmed", "why": "в opencode.py"})
        B._save(ctx, "orc", "b", {"title": "уже чинили", "count": 9, "examples": [], "verdict": "fixed"})
        B._save(ctx, "node", "ADAS.LMB.GEO.REQ.002", {"title": "длина", "count": 6, "bags": {}, "verdict": "known"})
        d = B.digest(ctx)
        self.assertIn("каталог пересылается", d)
        self.assertNotIn("уже чинили", d)
        self.assertIn("известное отклонение", d)


if __name__ == "__main__":
    unittest.main()
