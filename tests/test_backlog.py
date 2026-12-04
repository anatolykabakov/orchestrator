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
    return Ctx(
        ledger=led,
        dry_run=False,
        services=SimpleNamespace(opencode=eng),
        log=SimpleNamespace(info=lambda *a: None, warn=lambda *a: None),
    )


class Backlog(unittest.TestCase):
    def test_findings_glued_into_theme_and_counted(self):
        ctx = ctx_with(
            ask=lambda p, **k: {
                "items": [
                    {"n": 1, "theme": "", "title": "каталог инструментов пересылается"},
                    {"n": 2, "theme": "", "title": "каталог инструментов пересылается"},
                ]
            }
        )
        for sid in ("s1", "s2"):
            ctx.ledger.set_state(
                f"review.session.{sid}",
                json.dumps(
                    {
                        "name": sid,
                        "at": __import__("time").time(),
                        "findings": [{"severity": "major", "evidence": "каталог 8 раз", "fix": "кэш", "where": "x.py"}],
                    }
                ),
            )
        self.assertEqual(B.ingest_orc(ctx), 2)
        th = B._themes(ctx, "orc")
        self.assertEqual(len(th), 1)
        self.assertEqual(next(iter(th.values()))["count"], 2)
        self.assertEqual(B.ingest_orc(ctx), 0)  # уже взятые сессии повторно не берутся

    def test_finding_without_theme_waits_not_category_theme(self):
        ctx = ctx_with(ask=lambda p, **k: {"items": []})
        ctx.ledger.set_state(
            "review.session.s1",
            json.dumps(
                {
                    "name": "s1",
                    "at": __import__("time").time(),
                    "findings": [{"category": "tools", "evidence": "e", "fix": "f"}],
                }
            ),
        )
        self.assertEqual(B.ingest_orc(ctx), 0)
        self.assertEqual(B._themes(ctx, "orc"), {})
        ctx.services.opencode.ask_json = lambda p, **k: {
            "items": [{"n": 1, "theme": "", "title": "белый список shell"}]
        }
        self.assertEqual(B.ingest_orc(ctx), 1)  # отложенное взято следующей склейкой
        self.assertEqual([t["title"] for t in B._themes(ctx, "orc").values()], ["белый список shell"])

    def test_merge_duplicates(self):
        ctx = ctx_with(ask=lambda p, **k: {"groups": [{"into": 1, "from": [2, 99], "title": "общий"}]})
        B._save(
            ctx,
            "orc",
            "a",
            {"title": "x", "count": 5, "examples": ["1"], "fresh": False, "verdict": "fixed", "verdict_at": 9},
        )
        B._save(ctx, "orc", "b", {"title": "y", "count": 2, "examples": ["2"], "fresh": True})
        B._save(ctx, "orc", "c", {"title": "z", "count": 1, "examples": []})
        self.assertEqual(B.merge_orc(ctx), 1)
        th = B._themes(ctx, "orc")
        self.assertEqual(sorted(th), ["a", "c"])
        self.assertEqual((th["a"]["count"], th["a"]["title"], th["a"]["examples"]), (7, "общий", ["1", "2"]))
        self.assertEqual(th["a"]["verdict_at"], 0)  # свежее влилось в закрытую — перепроверить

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
        B._save(
            ctx,
            "orc",
            "a",
            {
                "title": "каталог пересылается",
                "count": 5,
                "examples": [],
                "verdict": "confirmed",
                "why": "в opencode.py",
            },
        )
        B._save(ctx, "orc", "b", {"title": "уже чинили", "count": 9, "examples": [], "verdict": "fixed"})
        B._save(ctx, "node", "ADAS.LMB.GEO.REQ.002", {"title": "длина", "count": 6, "bags": {}, "verdict": "known"})
        d = B.digest(ctx)
        self.assertIn("каталог пересылается", d)
        self.assertNotIn("уже чинили", d)
        self.assertIn("известное отклонение", d)


if __name__ == "__main__":
    unittest.main()
