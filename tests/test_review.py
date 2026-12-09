"""mr_review по схеме orchestra: первое ревью (review → filter → комменты), сопровождение тредов, апрув."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.tests._stubs import services
from orchestrator.agents.shared import prompts
from orchestrator.agents.review import diff as D
from orchestrator.agents.review import one as O
from orchestrator.agents.review.verify import strip_asides, suggestion
from orchestrator.core.services.engines.opencode import _extract_json
from orchestrator.core.context import Context, Logger
from orchestrator.core.errors import SkipItem
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services import FakeGitlab
from orchestrator.core.services.engines.base import EngineBase

DIFF = """--- a/src/x.cpp
+++ b/src/x.cpp
@@ -10,3 +10,4 @@ void f()
 int a = 1;
-int b = 2;
+int b = 3;
+int c = b / 0;
 return;
"""


class Eng(EngineBase):
    name = "opencode"

    def __init__(self, run_out="", ask_out=""):
        self.run_out, self.ask_out, self.prompts = run_out, ask_out, []

    def run(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.run_out, "sid"

    def ask(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.ask_out


def mr(**kw):
    base = {
        "id": "g/p!5",
        "iid": 5,
        "project": "g/p",
        "title": "Fix",
        "description": "",
        "branch": "b",
        "target": "master",
        "mine": False,
        "sha": "h1",
        "diff": DIFF,
        "threads": [],
        "my_threads": [],
        "draft": False,
        "has_conflicts": False,
        "blocking_resolved": True,
        "pipeline": {"status": "success", "sha": "h1"},
    }
    return {**base, **kw}


class TestAnchors(unittest.TestCase):
    def test_added_lines_new_numbers(self):
        self.assertEqual(D.anchors(DIFF), {"src/x.cpp": [11, 12]})


class TestReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rev_")

    def _ctx(self, gl, eng):
        svc = services(gitlab=gl, engine=eng)
        return Context(
            Settings({"workspace": self.tmp}),
            svc,
            Ledger(os.path.join(self.tmp, "l.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )

    def _run(self, ctx, m):
        with (
            mock.patch.object(O, "ensure_repo", return_value=self.tmp),
            mock.patch.object(D, "_git", return_value=SimpleNamespace(stdout="", returncode=1)),
            mock.patch.object(prompts, "runbooks_once", return_value=("", [])),
        ):
            return O.review_one(ctx, ctx.services.gitlab.get_mr(m["id"]))

    def test_first_review_posts_filtered_and_no_approve_with_findings(self):
        gl = FakeGitlab([mr()])
        eng = Eng(
            run_out="report: деление на ноль в src/x.cpp:12",
            ask_out=json.dumps(
                {
                    "findings": [
                        {"severity": "critical", "file": "src/x.cpp", "line": 12, "comment": "Тут деление на ноль"},
                        {"severity": "nit", "file": "src/x.cpp", "line": 99, "comment": "имя"},
                    ]
                }
            ),
        )
        ctx = self._ctx(gl, eng)
        out = self._run(ctx, mr())
        self.assertEqual(out["posted"], 2)
        self.assertEqual([(p["path"], p["line"]) for p in gl.posted], [("src/x.cpp", 12), ("src/x.cpp", 0)])
        self.assertEqual(out["approval"], "")  # есть замечания — не апрувим
        self.assertIn("ревью: замечаний 2", ctx.reports[0])

    def test_refuted_critical_is_not_posted(self):
        gl = FakeGitlab([mr()])
        eng = Eng(
            run_out="report",
            ask_out=json.dumps(
                {
                    "findings": [
                        {"severity": "critical", "file": "src/x.cpp", "line": 12, "comment": "Тут деление на ноль"},
                        {"severity": "nit", "file": "src/x.cpp", "line": 99, "comment": "имя"},
                    ]
                }
            ),
        )
        runs = []

        def run(prompt, **kw):
            runs.append(kw)
            if "оппонент" in prompt:
                return '{"findings": [{"n": 1, "verdict": "refuted", "evidence": "src/x.cpp:10", "why": "b"}]}', "sid"
            return "report", "sid-review"

        eng.run = run
        ctx = self._ctx(gl, eng)
        out = self._run(ctx, mr())
        self.assertEqual([(p["path"], p["line"]) for p in gl.posted], [("src/x.cpp", 0)])  # остался только nit
        self.assertEqual(out["posted"], 1)
        self.assertEqual(runs[-1].get("resume"), "sid-review")  # проверка — форк сессии ревью
        self.assertTrue(runs[-1].get("fork"))

    def test_confirmed_critical_posts_cause_and_suggestion(self):
        gl = FakeGitlab([mr()])
        eng = Eng(
            run_out="report",
            ask_out=json.dumps(
                {"findings": [{"severity": "critical", "file": "src/x.cpp", "line": 12, "comment": "деление на ноль"}]}
            ),
        )

        def run(prompt, **kw):
            if "оппонент" in prompt:
                return (
                    json.dumps(
                        {
                            "findings": [
                                {
                                    "n": 1,
                                    "verdict": "confirmed",
                                    "evidence": "src/x.cpp:12",
                                    "why": "b != 0 не проверяется",
                                    "comment": "Деление на ноль: автор вписал константу 0. Делить на b.",
                                    "replace": {"from": 12, "to": 12, "code": "int c = b / b;"},
                                }
                            ]
                        }
                    ),
                    "sid",
                )
            return "report", "sid-review"

        eng.run = run
        ctx = self._ctx(gl, eng)
        self._run(ctx, mr())
        body = gl.posted[0]["note"]
        self.assertIn("Деление на ноль: автор", body)
        self.assertIn("```suggestion:-0+0\nint c = b / b;\n```", body)

    def test_confirmed_with_unbacked_premise_is_dropped(self):
        gl = FakeGitlab([mr()])
        eng = Eng(
            run_out="report",
            ask_out=json.dumps(
                {"findings": [{"severity": "critical", "file": "src/x.cpp", "line": 12, "comment": "флаг не доходит"}]}
            ),
        )
        eng.run = lambda prompt, **kw: (
            (
                json.dumps(
                    {
                        "findings": [
                            {
                                "n": 1,
                                "verdict": "confirmed",
                                "premises": [
                                    {"claim": "клиент мимо appware", "code": None},
                                    {"claim": "x", "code": "src/x.cpp:12"},
                                ],
                            }
                        ]
                    }
                ),
                "sid",
            )
            if "оппонент" in prompt
            else ("report", "sid-review")
        )
        ctx = self._ctx(gl, eng)
        out = self._run(ctx, mr())
        self.assertEqual(out["posted"], 0)

    def test_suggestion_outside_anchor_is_dropped(self):
        self.assertEqual(suggestion(12, {"from": 20, "to": 22, "code": "x"}), "")
        self.assertEqual(suggestion(0, {"from": 1, "to": 2, "code": "x"}), "")
        self.assertIn("suggestion:-2+1", suggestion(12, {"from": 10, "to": 13, "code": "x"}))

    def test_found_critical_blocks_approve_even_if_not_posted(self):
        gl = FakeGitlab([mr()])
        eng = Eng(
            run_out="report",
            ask_out=json.dumps(
                {"findings": [{"severity": "critical", "file": "src/x.cpp", "line": 12, "comment": "деление на ноль"}]}
            ),
        )
        ctx = self._ctx(gl, eng)
        ctx.ledger.set_state("review.state.g/p!5", json.dumps({"comments": 6}))  # бюджет MR уже выбран
        out = self._run(ctx, mr())
        self.assertEqual(out["posted"], 0)  # лимит исчерпан — не опубликовали
        self.assertEqual(out["approval"], "")  # но critical найден — не апрувим (H3)
        self.assertEqual(getattr(gl, "approved", []), [])

    def test_clean_first_review_approves(self):
        gl = FakeGitlab([mr()])
        ctx = self._ctx(gl, Eng(run_out="ничего", ask_out='{"findings": []}'))
        out = self._run(ctx, mr())
        self.assertEqual(out["approval"], "approved")
        self.assertEqual(gl.approved, ["g/p!5"])
        self.assertIn("Апрувлю", gl.notes[0]["text"])

    def test_head_moved_during_review_blocks_approve(self):
        """Аудит ponytail: автор запушил, пока шло ревью, и CI на новом head зелёный — не апрувим непросмотренное."""
        gl = FakeGitlab([mr()])
        ctx = self._ctx(gl, Eng(run_out="ничего", ask_out='{"findings": []}'))
        real = gl.get_mr
        reviewed = real("g/p!5")
        gl.get_mr = lambda i: {**real(i), "sha": "h2", "pipeline": {"status": "success", "sha": "h2"}}
        with (
            mock.patch.object(O, "ensure_repo", return_value=self.tmp),
            mock.patch.object(D, "_git", return_value=SimpleNamespace(stdout="", returncode=1)),
            mock.patch.object(prompts, "runbooks_once", return_value=("", [])),
        ):
            out = O.review_one(ctx, reviewed)
        self.assertNotEqual(out["approval"], "approved")
        self.assertFalse(getattr(gl, "approved", []))

    def test_budget_counts_model_reviews_not_queue(self):
        """Аудит ponytail: MR «без изменений» не занимают лимит; сверх лимита — в следующий прогон."""
        a, b, c = mr(id="g/p!5"), mr(id="g/p!6", iid=6), mr(id="g/p!7", iid=7)
        gl = FakeGitlab([a, b, c])
        ctx = self._ctx(gl, Eng(run_out="ничего", ask_out='{"findings": []}'))
        ctx.settings = Settings({"workspace": self.tmp, "review": {"max_mrs_per_run": 1}})
        ctx.ledger.set_state("review.state.g/p!5", json.dumps({"head": "h1"}))  # уже смотрели
        with self.assertRaises(SkipItem) as e:
            self._run(ctx, a)
        self.assertIn("без изменений", str(e.exception))
        self.assertIn("findings", self._run(ctx, b))  # единственное место — у !6
        with self.assertRaises(SkipItem) as e:
            self._run(ctx, c)
        self.assertIn("лимит ревью", str(e.exception))

    def test_red_pipeline_or_open_thread_blocks_approve(self):
        for kw in (
            {"pipeline": {"status": "failed", "sha": "h1"}},
            {"my_threads": [{"id": "t1", "resolved": False, "last_author": "me", "notes": []}]},
            {"blocking_resolved": False},
            {"draft": True},
        ):
            gl = FakeGitlab([mr(**kw)])
            ctx = self._ctx(gl, Eng(ask_out='{"findings": []}'))
            ctx.ledger.set_state("review.state.g/p!5", json.dumps({"head": "h1"}))
            with self.assertRaises(SkipItem):
                self._run(ctx, mr(**kw))
            self.assertFalse(getattr(gl, "approved", []), kw)

    def test_followup_closes_fixed_thread_with_poprav_and_approves(self):
        th = {
            "id": "t1",
            "resolved": False,
            "path": "src/x.cpp",
            "line": 12,
            "last_author": "dev",
            "notes": [{"author": "me", "body": "деление на ноль"}, {"author": "dev", "body": "поправил"}],
        }
        gl = FakeGitlab([mr(sha="h2", my_threads=[th], pipeline={"status": "success", "sha": "h2"})])
        eng = Eng(run_out=json.dumps({"threads": [{"id": "t1", "verdict": "resolved", "reply": None}], "findings": []}))
        ctx = self._ctx(gl, eng)
        ctx.ledger.set_state("review.state.g/p!5", json.dumps({"head": "h1", "comments": 1}))
        with mock.patch.object(D, "delta", return_value=("commits", "diff h1..h2")):
            out = self._run(ctx, mr())
        self.assertEqual(out["closed"], 1)
        self.assertTrue(gl.replies[0]["text"].startswith("Ок, вижу — поправлено."))
        self.assertIn(("g/p!5", "t1"), gl.resolved)
        self.assertEqual(out["approval"], "approved")
        self.assertIn("Все мои замечания закрыты", gl.notes[0]["text"])

    def test_rebase_unknown_blocks_approve(self):
        th = {
            "id": "t1",
            "resolved": False,
            "path": "src/x.cpp",
            "line": 12,
            "last_author": "dev",
            "notes": [{"author": "me", "body": "x"}, {"author": "dev", "body": "поправил"}],
        }
        gl = FakeGitlab([mr(sha="h2", my_threads=[th], pipeline={"status": "success", "sha": "h2"})])
        ctx = self._ctx(gl, Eng(run_out=json.dumps({"threads": [{"id": "t1", "verdict": "resolved"}]})))
        ctx.ledger.set_state("review.state.g/p!5", json.dumps({"head": "h1"}))
        out = self._run(ctx, mr())  # _git → не предок: rebase с неизвестным содержанием
        self.assertEqual((out["closed"], out["approval"]), (1, ""))

    def test_reply_round_limit_hands_over(self):
        th = {
            "id": "t1",
            "resolved": False,
            "path": "src/x.cpp",
            "line": 12,
            "last_author": "dev",
            "notes": [
                {"author": "me", "body": "x"},
                {"author": "dev", "body": "нет"},
                {"author": "me", "body": "да"},
                {"author": "dev", "body": "всё равно нет"},
            ],
        }
        gl = FakeGitlab([mr(sha="h2", my_threads=[th])])
        eng = Eng(
            run_out=json.dumps({"threads": [{"id": "t1", "verdict": "reply", "reply": "ещё раз", "why": "спор"}]})
        )
        ctx = self._ctx(gl, eng)
        ctx.ledger.set_state("review.state.g/p!5", json.dumps({"head": "h1"}))
        out = self._run(ctx, mr())
        self.assertEqual(out["handed"], 1)
        self.assertEqual(gl.replies, [])
        self.assertTrue(any("❗ к тебе: тред ревью" in r for r in ctx.reports))

    def test_no_self_withdraw_without_author_reply(self):
        """lmb!151: замечание о поведении снято по доке без ответа автора — нельзя, только wait."""
        th = {
            "id": "t1",
            "resolved": False,
            "path": "src/x.cpp",
            "line": 12,
            "last_author": "me",
            "notes": [{"author": "me", "body": "гейт режет лид на кривых"}],
        }
        gl = FakeGitlab([mr(sha="h2", my_threads=[th])])
        eng = Eng(run_out=json.dumps({"threads": [{"id": "t1", "verdict": "clarified", "reply": "снимаю"}]}))
        ctx = self._ctx(gl, eng)
        ctx.ledger.set_state("review.state.g/p!5", json.dumps({"head": "h1"}))
        out = self._run(ctx, mr())
        self.assertEqual(out["closed"], 0)
        self.assertEqual((gl.replies, gl.resolved), ([], []))

    def test_my_mr_reviewed_but_not_approved(self):
        gl = FakeGitlab([mr(mine=True)])
        ctx = self._ctx(gl, Eng(run_out="ничего", ask_out='{"findings": []}'))
        out = self._run(ctx, mr(mine=True))
        self.assertEqual(out["approval"], "")
        self.assertFalse(getattr(gl, "approved", []))

    def test_voices_fix_assistant_reply_triggers_followup(self):
        th = {
            "id": "t1",
            "resolved": False,
            "path": "src/x.cpp",
            "line": 12,
            "last_author": "me",
            "notes": [
                {"author": "me", "body": "деление", "voice": "ai:review"},
                {"author": "me", "body": "Поправил в abc", "voice": "ai:fix_comments"},
            ],
        }
        gl = FakeGitlab([mr(mine=True, my_threads=[th])])
        eng = Eng(run_out=json.dumps({"threads": [{"id": "t1", "verdict": "resolved"}]}))
        ctx = self._ctx(gl, eng)
        ctx.ledger.set_state("review.state.g/p!5", json.dumps({"head": "h1"}))  # head тот же, но ответ есть
        with mock.patch.object(D, "delta", return_value=("none", "")):
            out = self._run(ctx, mr())
        self.assertEqual(out["closed"], 1)
        self.assertIn("автор MR (ассистент правок)", eng.prompts[0])

    def test_model_timeout_is_not_clean_review(self):
        gl = FakeGitlab([mr()])
        ctx = self._ctx(gl, Eng(run_out="", ask_out='{"findings": []}'))
        with self.assertRaises(SkipItem):
            self._run(ctx, mr())
        self.assertFalse(getattr(gl, "approved", []))
        self.assertEqual(ctx.ledger.get_state("review.state.g/p!5", ""), "")  # не помечен ревьюенным

    def test_filter_without_json_is_not_clean(self):
        gl = FakeGitlab([mr()])
        ctx = self._ctx(gl, Eng(run_out="отчёт", ask_out="не JSON"))
        with self.assertRaises(SkipItem):
            self._run(ctx, mr())
        self.assertFalse(getattr(gl, "approved", []))


if __name__ == "__main__":
    unittest.main()


class ReportLinksTest(unittest.TestCase):
    def test_links_to_notes(self):
        from orchestrator.core.context import Context

        mr = {"web_url": "https://g/p/-/merge_requests/5"}
        self.assertEqual(
            Context.links(mr, ["11", "12"], "замечаний"),
            "замечаний 2: [#1](https://g/p/-/merge_requests/5#note_11), "
            "[#2](https://g/p/-/merge_requests/5#note_12)",
        )
        self.assertEqual(Context.links(mr, ["", ""], "закрыл тредов"), "закрыл тредов 2")  # id нет — число
        self.assertEqual(Context.links({}, ["11"], "ответил"), "ответил 1")
        self.assertEqual(
            Context.links(mr, ["11"], "поправил", " в 1027bb99"),
            "поправил 1 в 1027bb99: [#1](https://g/p/-/merge_requests/5#note_11)",
        )

    def test_note_id_from_api_answer(self):
        from orchestrator.core.services.gitlab_api.write import _note_id

        self.assertEqual(_note_id({"id": "d1", "notes": [{"id": 77}]}), "77")  # новая дискуссия
        self.assertEqual(_note_id({"id": 78, "body": "x"}), "78")  # нота
        self.assertEqual(_note_id(None), "")


class StripAsides(unittest.TestCase):
    def test_null_with_aside_parses(self):
        t = '{"findings": [{"n": 1, "premises": [{"claim": "x", "code": null (факт ОС: prctl(2) — comm)"}], "verdict": "confirmed"}]}'
        d = _extract_json(strip_asides(t))
        self.assertEqual(d["findings"][0]["premises"][0]["code"], None)
