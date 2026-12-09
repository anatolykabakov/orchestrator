"""jira_comments: комментарии людей в моих тикетах — ответ в тикет / к человеку / игнор, как треды MR."""

import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.tests._stubs import gitlab as stub_gitlab
from orchestrator.agents.shared import act
from orchestrator.agents.jira import comments as JC
from orchestrator.agents.work import queue as Q
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services import FakeJira
from orchestrator.core.services.disclosure import mark
from orchestrator.core.services.engines.base import EngineBase

NOW = time.time()


def _c(i, login, body, ago_h=1):
    return {"id": str(i), "author": login.title(), "login": login, "at": NOW - ago_h * 3600, "body": body}


class Eng(EngineBase):
    def __init__(self, items, work=None):
        self.items, self.work, self.prompts, self.agents = items, work, [], []

    def run_json(self, prompt, **kw):
        self.prompts.append(prompt)
        self.agents.append(kw.get("agent"))
        if len(self.prompts) > 1:
            return self.work, "ses_t"
        return {"items": self.items}, "ses_t"

    def dump_session(self, *a):
        return ""


def _drain(ctx) -> list:
    """Джоба work: взять очередь и выполнить (как work.take → work.run_one)."""
    out = []
    for row in ctx.ledger.work_claim(10):
        try:
            out.append(Q.run_one(ctx, row))
        except Exception as e:  # noqa: BLE001 — как ForEach(on_error="collect")
            out.append(e)
    return out


class TestJiraComments(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "ledger.sqlite3"))
        self.ledger.set_state("opencode.session.ADAS-1", "ses_t")
        comments = [
            _c(1, "ivan", "старый вопрос, на который уже ответили", ago_h=5),
            _c(2, "me", mark("ответ ассистента", "jira", where="jira"), ago_h=4),
            _c(3, "gitlab-integration", "GitLab Robot mentioned this issue in MR !5"),
            _c(4, "ivan", "почему порог 1 м/с?"),
            _c(5, "dan", "переделай на 2 м/с к пятнице"),
            _c(6, "me", "заметка: проверить бег 08_20"),
            _c(7, "ivan", "ок", ago_h=24 * 40),  # старше max_age_days (30)
        ]
        self.jira = FakeJira([{"id": "ADAS-1", "title": "Порог", "comments_full": comments}])

    def _ctx(self, eng, settings=None):
        services = SimpleNamespace(jira=self.jira, engine=eng, gitlab=stub_gitlab())
        return Context(
            Settings({"workspace": self.tmp, **(settings or {})}),
            services,
            self.ledger,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )

    def test_pending_after_last_ai_reply_skips_robots_and_old(self):
        with mock.patch.object(JC.identity, "login", return_value="me"):
            items = JC.poll(self._ctx(Eng([])), None)
        self.assertEqual([c["id"] for c in items[0]["comments"]], ["4", "5", "6"])
        self.assertTrue(items[0]["comments"][2]["mine"])

    def test_deferred_comment_survives_later_ai_reply(self):
        ctx = self._ctx(Eng([]))
        comments = [
            _c(10, "ivan", "просьба 1"),
            _c(11, "dan", "просьба 2 — отложена (сверх max_works)"),
            _c(12, "me", mark("ответ на просьбу 1", "jira", where="jira")),
        ]
        ctx.ledger.mark("jc_seen", "10")
        ctx.ledger.mark("jc_later", "11")
        with mock.patch.object(JC.identity, "login", return_value="me"):
            self.assertEqual([c["id"] for c in JC.pending(ctx, comments, "me")], ["11"])

    def test_failed_reply_mid_batch_keeps_rest(self):
        """27.11 (ревью): ответ на #1 ушёл, на #2 Jira упала — #2 не выпадает за последний ответ ИИ."""
        eng = Eng(
            [{"n": 1, "verdict": "answer", "reply": "ответ 1"}, {"n": 2, "verdict": "answer", "reply": "ответ 2"}]
        )
        ctx = self._ctx(eng)
        sent = []

        def answer(ctx, key, c, reply):
            if sent:
                raise OSError("Jira 502")
            sent.append(c["id"])

        with (
            mock.patch.object(JC.identity, "login", return_value="me"),
            mock.patch.object(JC, "open_task_session", return_value=("ses_t", "")),
            mock.patch.object(JC, "answer", side_effect=answer),
        ):
            item = JC.poll(ctx, None)[0]
            with self.assertRaises(OSError):
                JC.handle_one(ctx, item)
        after_ai = item["comments"] + [{"id": "99", "body": mark("ответ 1", "jira", where="jira"), "author": "me"}]
        with mock.patch.object(JC.identity, "login", return_value="me"):
            left = [c["id"] for c in JC.pending(ctx, after_ai, "me")]
        self.assertEqual(left, ["5", "6"])

    def test_busy_task_session_is_skipped_and_woken(self):
        """27.11 (ревью): идёт task.run — не висеть на локе сессии задачи часами; тикет — на следующий прогон."""
        from orchestrator.agents.events import wake
        from orchestrator.core.errors import SkipItem

        ctx = self._ctx(Eng([]))
        with mock.patch("orchestrator.core.slots.session_busy", return_value=True):
            with self.assertRaises(SkipItem):
                JC.handle_one(ctx, {"key": "ADAS-1", "comments": []})
        self.assertIn("ADAS-1", self.ledger.get_state(wake._key("jira-comments"), ""))

    def test_answer_human_ignore(self):
        eng = Eng(
            [
                {"n": 1, "verdict": "answer", "reply": "порог из ТЗ, ekf_lane_estimator.hpp:84"},
                {"n": 2, "verdict": "human", "why": "просят поменять порог и срок"},
                {"n": 3, "verdict": "ignore"},
            ]
        )
        ctx = self._ctx(eng)
        with (
            mock.patch.object(JC.identity, "login", return_value="me"),
            mock.patch.object(JC, "open_task_session", return_value=("ses_t", "")),
            mock.patch.object(act, "open_task_session", return_value=("ses_t", "")),
        ):
            item = JC.poll(ctx, None)[0]
            out = JC.handle_one(ctx, item)
        self.assertEqual((out["answer"], out["human"], out["ignore"]), (1, 1, 1))
        self.assertEqual(len(self.jira.commented), 1)
        self.assertTrue(self.jira.commented[0][1].startswith("[~ivan] порог из ТЗ"))
        self.assertTrue(any("❗ к тебе" in r and "Dan" in r for r in ctx.reports))
        self.assertIn("#2 Dan", eng.prompts[0])
        for i in ("4", "5", "6"):
            self.assertTrue(self.ledger.done("jc_seen", i))

    def test_work_read_only_analysis_answers_with_result(self):
        """«проанализируй беги» → work без MR: ход на чтение, итог — ответом в тикет."""
        eng = Eng(
            [
                {"n": 1, "verdict": "work", "task": "посмотреть беги 08_20, порог cut-in"},
                {"n": 2, "verdict": "human", "why": "сроки"},
                {"n": 3, "verdict": "ignore"},
            ],
            work={
                "addressed": [
                    {
                        "n": 1,
                        "summary": "разобрал беги 08_20",
                        "result": "v_y на дуге до 3.8 м/с, гейт режет лид 41% кадров",
                    }
                ]
            },
        )
        ctx = self._ctx(eng)
        with (
            mock.patch.object(JC.identity, "login", return_value="me"),
            mock.patch.object(JC, "open_task_session", return_value=("ses_t", "")),
            mock.patch.object(act, "open_task_session", return_value=("ses_t", "")),
        ):
            out = JC.handle_one(ctx, JC.poll(ctx, None)[0])
            self.assertEqual(self.jira.commented, [])  # work — в очереди, триаж в тикет не пишет
            self.assertTrue(self.ledger.done("jc_seen", "4"))
            _drain(ctx)
        self.assertEqual(eng.agents, ["orc-reader", "orc-reader"])  # анализ — на чтение
        self.assertIn("Работа только на чтение", eng.prompts[1])
        body = self.jira.commented[0][1]
        self.assertTrue(body.startswith("[~ivan] Сделал: разобрал беги 08_20."))
        self.assertIn("гейт режет лид 41% кадров", body)
        self.assertEqual((out["work"], out["human"]), (1, 1))

    def test_work_draft_result_goes_to_owner_not_author(self):
        """26.11 ADAS-51624: итог-черновик («не публиковал, жду OK») ушёл автору ответом — теперь мне в личку."""
        eng = Eng(
            [{"n": 1, "verdict": "work", "task": "прогнать окна в реплее"}],
            work={
                "addressed": [
                    {
                        "n": 1,
                        "summary": "Прогнал оба окна; в Jira не публиковал (нужен твой OK), текст ответа ниже",
                        "result": "СЛУЧАЙ 2 не воспроизводится",
                    }
                ]
            },
        )
        ctx = self._ctx(eng)
        posted = []
        ctx.services.mattermost = SimpleNamespace(post=lambda target, text: posted.append((target, text)))
        with (
            mock.patch.object(JC.identity, "login", return_value="me"),
            mock.patch.object(JC, "open_task_session", return_value=("ses_t", "")),
            mock.patch.object(act, "open_task_session", return_value=("ses_t", "")),
        ):
            JC.handle_one(ctx, JC.poll(ctx, None)[0])
            _drain(ctx)
        self.assertEqual(self.jira.commented, [])  # автору — ничего
        self.assertEqual(posted[0][0], "self")
        self.assertIn("СЛУЧАЙ 2 не воспроизводится", posted[0][1])

    def test_work_in_mr_lands_and_links_commit(self):
        mr = {
            "id": "g/lmb!151",
            "project": "g/lmb",
            "branch": "feat",
            "mine": True,
            "web_url": "https://g/lmb/-/merge_requests/151",
        }
        eng = Eng(
            [
                {"n": 1, "verdict": "work", "task": "поднять порог до 1.5", "mr": "g/lmb!151"},
                {"n": 2, "verdict": "ignore"},
                {"n": 3, "verdict": "ignore"},
            ],
            work={"addressed": [{"n": 1, "summary": "порог 1.5 м/с"}]},
        )
        ctx = self._ctx(eng)
        ctx.services.git = SimpleNamespace(
            prepared_checkout=lambda p, b: SimpleNamespace(path=self.tmp, project=p), dirty=lambda p: True
        )
        with (
            mock.patch.object(JC.identity, "login", return_value="me"),
            mock.patch.object(JC, "open_task_session", return_value=("ses_t", "")),
            mock.patch.object(act, "open_task_session", return_value=("ses_t", "")),
            mock.patch.object(JC, "_ticket_mrs", return_value=[mr]),
            mock.patch("orchestrator.agents.shared.land.land", return_value=(True, "abc123def456")) as land,
        ):
            out = JC.handle_one(ctx, JC.poll(ctx, None)[0])
            _drain(ctx)
        self.assertEqual(eng.agents[1], "orc-dev")
        land.assert_called_once()
        self.assertIn("Коммит `abc123def456` в [lmb!151|https://g/lmb/-/merge_requests/151]", self.jira.commented[0][1])
        self.assertEqual(out["work"], 1)

    def test_work_coder_failed_is_retried_by_queue(self):
        """Ход работы сорвался — комментарий уже помечен (в очереди), повторяет очередь; не вышло — ❗ к тебе."""
        eng = Eng(
            [
                {"n": 1, "verdict": "work", "task": "анализ"},
                {"n": 2, "verdict": "ignore"},
                {"n": 3, "verdict": "ignore"},
            ],
            work=None,
        )
        ctx = self._ctx(eng)
        with (
            mock.patch.object(JC.identity, "login", return_value="me"),
            mock.patch.object(JC, "open_task_session", return_value=("ses_t", "")),
            mock.patch.object(act, "open_task_session", return_value=("ses_t", "")),
        ):
            JC.handle_one(ctx, JC.poll(ctx, None)[0])
            self.assertIsInstance(_drain(ctx)[0], RuntimeError)
            self.assertEqual(self.ledger.work_items("queued")[0]["kind"], act.WORK_KIND)  # повтор
            _drain(ctx)
        self.assertTrue(self.ledger.done("jc_seen", "4"))
        self.assertEqual(self.ledger.work_items("failed")[0]["key"], "ADAS-1#4")
        self.assertEqual(self.jira.commented, [])
        self.assertTrue(any("❗ к тебе: фоновая работа act.work ADAS-1#4" in r for r in ctx.reports))

    def test_work_goes_to_queue_grouped_by_mr(self):
        """triage → по заданию work на группу (MR / на чтение): {ticket, mr, tasks, comments}; dry — не ставит."""
        mr = {"id": "g/lmb!151", "project": "g/lmb", "branch": "feat", "mine": True, "threads": [1]}
        eng = Eng(
            [
                {"n": 1, "verdict": "work", "task": "беги"},
                {"n": 2, "verdict": "work", "task": "порог", "mr": "g/lmb!151"},
                {"n": 3, "verdict": "ignore"},
            ]
        )
        ctx = self._ctx(eng)
        with (
            mock.patch.object(JC.identity, "login", return_value="me"),
            mock.patch.object(JC, "open_task_session", return_value=("ses_t", "")),
            mock.patch.object(act, "open_task_session", return_value=("ses_t", "")),
            mock.patch.object(JC, "_ticket_mrs", return_value=[mr]),
        ):
            out = JC.handle_one(ctx, JC.poll(ctx, None)[0])
        rows = self.ledger.work_items("queued")
        self.assertEqual(
            [(r["kind"], r["key"]) for r in rows], [(act.WORK_KIND, "ADAS-1#4"), (act.WORK_KIND, "ADAS-1#5")]
        )
        p = json.loads(rows[1]["payload"])
        self.assertEqual(
            (p["ticket"], p["mr"], p["items"][0]["n"]),
            ("ADAS-1", {k: mr[k] for k in ("id", "project", "branch", "mine")}, 2),
        )
        self.assertEqual((p["items"][0]["to"]["jira"]["id"], p["items"][0]["to"]["jira"]["login"]), ("5", "dan"))
        self.assertIsNone(json.loads(rows[0]["payload"])["mr"])
        self.assertEqual(out["work"], 2)
        self.assertEqual(eng.agents, ["orc-reader"])  # в триаже — только ход триажа

    def test_autonomy_table_applies_to_jira(self):
        """Общая политика (agents/shared/act): анализ по чужому комментарию — по рамкам «спросить» → к тебе, не в очередь."""
        eng = Eng(
            [{"n": 1, "verdict": "work", "task": "беги"}, {"n": 2, "verdict": "ignore"}, {"n": 3, "verdict": "ignore"}]
        )
        ctx = self._ctx(eng, {"autonomy": {"read": {"other": "ask"}}})
        with (
            mock.patch.object(JC.identity, "login", return_value="me"),
            mock.patch.object(JC, "open_task_session", return_value=("ses_t", "")),
            mock.patch.object(act, "open_task_session", return_value=("ses_t", "")),
        ):
            out = JC.handle_one(ctx, JC.poll(ctx, None)[0])
        self.assertEqual((out["work"], out["human"]), (0, 1))
        self.assertEqual(self.ledger.work_items("queued"), [])
        self.assertTrue(any("рамкам автономии" in r for r in ctx.reports))

    def test_unparsed_model_answer_is_retried_later(self):
        class Bad(Eng):
            def run_json(self, prompt, **kw):
                return "мусор", "ses_t"

        ctx = self._ctx(Bad([]))
        with (
            mock.patch.object(JC.identity, "login", return_value="me"),
            mock.patch.object(JC, "open_task_session", return_value=("ses_t", "")),
            mock.patch.object(act, "open_task_session", return_value=("ses_t", "")),
        ):
            item = JC.poll(ctx, None)[0]
            with self.assertRaises(Exception):
                JC.handle_one(ctx, item)
        self.assertFalse(self.ledger.done("jc_seen", "4"))
        self.assertEqual(self.jira.commented, [])


if __name__ == "__main__":
    unittest.main()
