"""Таблица проверок пунктов open_items (CHECKS) и итог треда после правки/разделения (inbox/gitlab/reply.final_reply)."""

import time
import unittest
from types import SimpleNamespace

from orchestrator.agents.care.tickets import open_items as OI
from orchestrator.agents.care.tickets.open_items import checks as OIC
from orchestrator.agents.inbox.gitlab.models import FIX, HUMAN, SPLIT, Outcome, Verdict
from orchestrator.agents.inbox.gitlab.reply import final_reply
from orchestrator.tests._stubs import gitlab as stub_gitlab, services as stub_services

QUIET = SimpleNamespace(info=lambda *a: None, warn=lambda *a: None)


def _ctx(**services):
    return SimpleNamespace(services=stub_services(**services), settings={}, log=QUIET, ledger=None)


class TestChecks(unittest.TestCase):
    def test_every_handled_kind_has_a_check(self):
        for kind in ("merge", "release", "build", "thread", "mr_ci", "mr_head", "mention", "aw_gate", "ride_check"):
            self.assertIn(kind, OIC.CHECKS)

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
        return Verdict(verdict, thread=self.T, n=1, **kw)

    def final(self, v, **landed):
        return final_reply(_ctx(), self.MR, v, Outcome(**landed))

    def test_fix_landed_reply_names_commit(self):
        verdict, reply, _ = self.final(self.v(FIX), sha="abc1234", landed=True, addressed={1: "поправил имя."})
        self.assertEqual((verdict, reply), (FIX, "Поправил в abc1234: поправил имя."))

    def test_fix_not_landed_goes_to_human_coder_failed_is_postponed(self):
        self.assertEqual(self.final(self.v(FIX), addressed={1: "x"})[0], HUMAN)
        self.assertIsNone(self.final(self.v(FIX), coder_failed=True))
        self.assertIsNone(self.final(self.v(FIX), postponed={1}))

    def test_fix_failed_on_environment_is_postponed_not_handed(self):
        # 05.12 lmb!201: conan без профиля — правки ушли «человеку» и больше не повторялись
        self.assertIsNone(self.final(self.v(FIX), env_failed="default build profile doesn't exist"))
        landed = self.final(self.v(FIX), sha="abc", landed=True, addressed={1: "ок"}, env_failed="x")
        self.assertEqual(landed[0], FIX)  # легла — среда не при чём

    def test_fix_claimed_but_file_not_in_commit_goes_to_human(self):
        # 07.12 tlr!61: «вернул пробелы в README», а README в коммите не изменён — не «Поправил в …»
        v = self.v(FIX, task="README.md: вернуть два пробела в конце строк")
        verdict, reply, out = self.final(v, sha="e68f485", landed=True, addressed={1: "вернул"}, files=[".gitignore"])
        self.assertEqual((verdict, reply), (HUMAN, ""))
        self.assertIn("README.md в коммите e68f485 не изменён", out.why)
        ok = self.final(v, sha="e68f485", landed=True, addressed={1: "вернул"}, files=["README.md"])
        self.assertEqual(ok[0], FIX)
        nameless = self.v(FIX, task="переименовать переменную")
        self.assertEqual(self.final(nameless, sha="s", landed=True, addressed={1: "ок"}, files=["a.cpp"])[0], FIX)

    def test_split_ok_failed_and_postponed(self):
        ok = {"ok": True, "mode": "раздельно", "mr": "g/p!6", "sha": "s1", "files": ["a", "b"]}
        verdict, reply, _ = self.final(self.v(SPLIT, title="тесты"), splits={1: ok})
        self.assertEqual(verdict, SPLIT)
        self.assertIn("Разделил: тесты — в g/p!6 (в целевую ветку, собирается отдельно)", reply)
        self.assertIn("(2) вернул", reply)
        verdict, _, v = self.final(self.v(SPLIT), splits={1: {"ok": False, "why": "конфликт"}})
        self.assertEqual((verdict, v.why), (HUMAN, "разделение не вышло: конфликт"))
        self.assertIsNone(self.final(self.v(SPLIT)))  # одно разделение за прогон — этот тред следующим


if __name__ == "__main__":
    unittest.main()
