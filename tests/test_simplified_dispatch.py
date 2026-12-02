"""Таблица проверок пунктов open_items (CHECKS) и итог треда после правки/разделения (inbox.gitlab._final)."""

import time
import unittest
from types import SimpleNamespace

from orchestrator.agents.care.tickets import open_items as OI
from orchestrator.agents.inbox import gitlab as GC
from orchestrator.tests._stubs import gitlab as stub_gitlab, services as stub_services

QUIET = SimpleNamespace(info=lambda *a: None, warn=lambda *a: None)


def _ctx(**services):
    return SimpleNamespace(services=stub_services(**services), settings={}, log=QUIET, ledger=None)


class TestChecks(unittest.TestCase):
    def test_every_handled_kind_has_a_check(self):
        for kind in ("merge", "release", "build", "thread", "mr_ci", "mr_head", "mention", "aw_gate", "ride_check"):
            self.assertIn(kind, OI.CHECKS)

    def test_mr_gone_short_circuits_thread_ci_and_head(self):
        gl = stub_gitlab(mr_state=lambda proj, iid: {"state": "merged"})
        ctx = _ctx(gitlab=gl)
        for kind, ref in (("thread", "g/p!3#t1"), ("mr_ci", "g/p!3"), ("mr_head", "g/p!3@abc")):
            self.assertEqual(OI.check_one(ctx, "ADAS-1", {"kind": kind, "ref": ref}), "MR merged")

    def test_mr_head_new_commit(self):
        gl = stub_gitlab(mr_state=lambda proj, iid: {"state": "opened", "sha": "def456"})
        ctx = _ctx(gitlab=gl)
        self.assertEqual(OI.check_one(ctx, "ADAS-1", {"kind": "mr_head", "ref": "g/p!3@abc"}), "новый коммит")
        self.assertEqual(OI.check_one(ctx, "ADAS-1", {"kind": "mr_head", "ref": "g/p!3@def"}), "")

    def test_approval_counts(self):
        sig = {"approvals_required": 2, "approved": 2}
        ctx = _ctx(gitlab=stub_gitlab(get_mr=lambda ref: {}, mr_signals=lambda mr: sig))
        self.assertEqual(OI.check_one(ctx, "ADAS-1", {"kind": "approval", "ref": "g/p!3"}), "апрувов 2/2")

    def test_check_error_is_not_closed(self):
        def boom(*a):
            raise RuntimeError("API")

        ctx = _ctx(gitlab=stub_gitlab(mr_state=boom))
        self.assertEqual(OI.check_one(ctx, "ADAS-1", {"kind": "merge", "ref": "g/p!3"}), "")

    def test_note_expires_mention_does_not(self):
        old = time.time() - 30 * 86400
        ctx = _ctx()
        note = OI.check_one(ctx, "ADAS-1", {"kind": "note", "ref": "x", "since": old})
        self.assertEqual(note, "истёк срок без проверки")
        self.assertEqual(OI.check_one(ctx, "ADAS-1", {"kind": "mention", "ref": "p1", "since": old}), "")


class TestFinalVerdict(unittest.TestCase):
    MR = {"id": "g/p!5"}
    T = {"id": "abcdef12"}

    def v(self, verdict, **kw):
        return {"verdict": verdict, "reply": "", "deferred": "", "desc": "", "task": "", **kw}

    def final(self, v, **landed):
        return GC._final(_ctx(), self.MR, 1, self.T, v, GC._Landed(**landed))

    def test_fix_landed_reply_names_commit(self):
        verdict, reply, _ = self.final(self.v(GC.FIX), sha="abc1234", landed=True, addressed={1: "поправил имя."})
        self.assertEqual((verdict, reply), (GC.FIX, "Поправил в abc1234: поправил имя."))

    def test_fix_not_landed_goes_to_human_coder_failed_is_postponed(self):
        self.assertEqual(self.final(self.v(GC.FIX), addressed={1: "x"})[0], GC.HUMAN)
        self.assertIsNone(self.final(self.v(GC.FIX), coder_failed=True))
        self.assertIsNone(self.final(self.v(GC.FIX), postponed={1}))

    def test_split_ok_failed_and_postponed(self):
        ok = {"ok": True, "mode": "раздельно", "mr": "g/p!6", "sha": "s1", "files": ["a", "b"]}
        verdict, reply, _ = self.final(self.v(GC.SPLIT, title="тесты"), splits={1: ok})
        self.assertEqual(verdict, GC.SPLIT)
        self.assertIn("Разделил: тесты — в g/p!6 (в целевую ветку, собирается отдельно)", reply)
        self.assertIn("(2) вернул", reply)
        verdict, _, v = self.final(self.v(GC.SPLIT), splits={1: {"ok": False, "why": "конфликт"}})
        self.assertEqual((verdict, v["why"]), (GC.HUMAN, "разделение не вышло: конфликт"))
        self.assertIsNone(self.final(self.v(GC.SPLIT)))  # одно разделение за прогон — этот тред следующим


if __name__ == "__main__":
    unittest.main()
