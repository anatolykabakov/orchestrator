"""Очередь work (ledger) и адаптер MM: вопрос — ответ сразу; действие background (или явное «в фоне») —
«взял» и ход из очереди."""

import os
import tempfile
import re
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.shared import act
from orchestrator.agents.chat import mm as MM
from orchestrator.pipelines.work import work as WORK
from orchestrator.core.services import identity
from orchestrator.tests._mm_patch import patch_mm
from orchestrator.agents.work import queue as Q
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings, parse_yaml
from orchestrator.core.services.engines.base import EngineBase

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORDS = {}


class TestLedgerQueue(unittest.TestCase):
    def test_lifecycle_and_restart(self):
        lg = Ledger()
        a = lg.work_enqueue("mm.chat", "p1", "{}")
        self.assertIsNotNone(a)
        self.assertIsNone(lg.work_enqueue("mm.chat", "p1", "{}"))  # тот же ключ — не дублируем
        lg.work_enqueue("mm.chat", "p2", "{}")
        got = lg.work_claim(1)
        self.assertEqual([(r["key"], r["status"], r["attempts"]) for r in got], [("p1", "running", 1)])
        # процесс убит посреди хода — на старте снова queued, первой в очереди
        self.assertEqual(lg.work_requeue(), 1)
        self.assertEqual([r["key"] for r in lg.work_items("queued")], ["p1", "p2"])
        r = lg.work_claim(1)[0]
        self.assertEqual(r["attempts"], 2)
        lg.work_finish(r["id"], "done", "ok")
        self.assertEqual(lg.work_items("done")[0]["key"], "p1")
        self.assertEqual(lg.work_requeue(), 0)


class Oc(EngineBase):
    """Свободный ход: отвечает по очереди из outs (последний — для всех следующих)."""

    def __init__(self, outs=("итог анализа",), fail=0):
        self.prompts, self.kw, self.fail, self.outs = [], [], fail, list(outs)

    def run(self, prompt, **kw):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("модель недоступна")
        self.prompts.append(prompt)
        self.kw.append(kw)
        out = self.outs.pop(0) if len(self.outs) > 1 else self.outs[0]
        return out, "ses_c"


class TestMmQueue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "l.sqlite3"))
        self.replies = []
        self.mm = SimpleNamespace(reply=lambda ch, text, root_id=None: self.replies.append((root_id, text)))

    def ctx(self, oc, settings=WORDS, dry=False):
        return Context(
            Settings({"workspace": self.tmp, **settings}),
            SimpleNamespace(engine=oc, mattermost=self.mm),
            self.ledger,
            Logger(quiet=True),
            dry_run=dry,
            run_id="r1",
        )

    MSG = {"post_id": "p1", "root_id": "r0", "channel_id": "c1", "text": "@qwen проанализируй беги ADAS-1"}

    def test_question_answered_now(self):
        oc = Oc()
        with patch_mm("resolve_ticket", return_value=""):
            MM.handle_one(self.ctx(oc), {**self.MSG, "text": "@qwen что такое EKF?"})
        self.assertEqual(len(oc.prompts), 1)
        self.assertEqual(self.replies, [("r0", "итог анализа")])
        self.assertEqual(self.ledger.work_items(), [])
        self.assertTrue(self.ledger.done("chat", "p1"))

    def test_broken_action_block_retried_then_failed_not_promised(self):
        # 02.12 adas-aw: блок действий не разобрался — в тред ушло «заведу задачу» без задачи. Теперь: обещание не
        # уходит, ход повторяется, исчерпали попытки — «не получилось (N попытки): …»
        oc = Oc(['Заведу задачу на тебя.\n\n```json\n{"actions": [{"ticket": "x" "y"}]}\n```'])
        settings = {**WORDS, "inbox": {"chat_attempts": 2}}
        for _ in range(2):
            with self.assertRaises(ValueError), patch_mm("resolve_ticket", return_value=""):
                MM.handle_one(self.ctx(oc, settings=settings), {**self.MSG, "text": "@qwen заведи задачу"})
        self.assertEqual(len(oc.prompts), 2)  # ход повторён
        self.assertFalse(any("Заведу задачу" in t for _, t in self.replies), self.replies)
        self.assertIn("не получилось (2 попытки)", self.replies[-1][1])
        self.assertIn("блок действий не разобран", self.replies[-1][1])
        self.assertTrue(self.ledger.done("chat", "p1"))

    def test_model_sends_to_background(self):
        """Модель сама: действие background → «взял», задача в очереди, итог — ходом mm_background."""
        oc = Oc(
            [
                '```json\n{"actions": [{"background": "разобрать беги 08_20 — раскачка руля на прямой"}]}\n```',
                "раскачка 0.4° на 1.5 Гц",
            ]
        )
        with patch_mm("resolve_ticket", return_value="ADAS-1"):
            out = MM.handle_one(self.ctx(oc), self.MSG)
            self.assertTrue(out["queued"])
            self.assertEqual(
                self.replies,
                [("r0", "взял: разобрать беги 08_20 — раскачка руля на прямой — " "делаю в фоне, итог напишу сюда")],
            )
            self.assertTrue(self.ledger.done("chat", "p1"))
            res = WORK(self.ctx(oc), None)
        self.assertEqual(res["done"], 1)
        self.assertIn("# ФОНОВАЯ ЗАДАЧА из этого треда\nразобрать беги 08_20", oc.prompts[1])
        self.assertEqual(oc.kw[1]["resume"], "ses_c")  # та же сессия треда
        self.assertEqual(self.replies[-1], ("r0", "раскачка 0.4° на 1.5 Гц"))

    def test_plain_text_is_plain_answer(self):
        """Без блока действий — обычный ответ (в том числе текст, похожий на прежние маркеры)."""
        for text in ("Смотри: В ФОН: это не мне", "В ФОН: разобрать"):
            self.replies.clear()
            with patch_mm("resolve_ticket", return_value=""):
                MM.handle_one(self.ctx(Oc([text])), {**self.MSG, "post_id": text[:5]})
            self.assertEqual(self.replies, [("r0", text)])
        self.assertEqual(self.ledger.work_items(), [])

    def test_failure_retried_then_failed_to_human(self):
        oc = Oc(['```json\n{"actions": [{"background": "разобрать беги"}]}\n```'])
        ctx = self.ctx(oc)
        with patch_mm("resolve_ticket", return_value=""):
            MM.handle_one(ctx, self.MSG)
            oc.fail = 5
            WORK(self.ctx(oc), None)
            self.assertEqual(self.ledger.work_items("queued")[0]["attempts"], 1)  # повторю
            c2 = self.ctx(oc)
            WORK(c2, None)
        self.assertEqual(self.ledger.work_items("failed")[0]["key"], "p1")
        self.assertTrue(any("❗ к тебе" in r for r in c2.reports))

    def test_env_failure_requeued_without_attempt(self):
        """05.12 tsr!82: отказ среды (EnvFailure из run_work) — строка назад в queued, attempt не горит,
        в payload только невышедшие пункты; после капа попыток — обычный путь (failed + «к тебе»)."""
        import json

        from orchestrator.core.errors import EnvFailure

        led = self.ledger
        rest = [{"n": 2, "task": "t2", "to": {"mm": {}}}]
        boom = mock.Mock(side_effect=EnvFailure(f"среда не готова: права |остаток|{json.dumps(rest)}"))
        wid = led.work_enqueue("act.work", "k1", json.dumps({"skey": "s", "items": [{"n": 1, "task": "t1", "to": {}}]}))
        ctx = self.ctx(Oc([]))
        with mock.patch.dict(Q.HANDLERS, {"act.work": boom}):
            with self.assertRaises(EnvFailure):
                Q.run_one(ctx, led.work_claim(1)[0])
        self.assertEqual([w["id"] for w in led.work_items("queued")], [wid])
        row = led.work_claim(1)[0]
        self.assertEqual(row["attempts"], 1)  # попытка не сгорела (MAX(attempts-1,0))
        payload = json.loads(row["payload"])
        self.assertEqual([it["n"] for it in payload["items"]], [2])  # остаток — только невышедшее
        # кап env-повторов исчерпан — обычный путь: attempts не откатывается, после лимита — failed и «❗ к тебе»
        led.set_state(f"work.env.{wid}", "20")
        led._w("UPDATE work SET attempts=2, status='queued' WHERE id=?", (wid,))
        c2 = self.ctx(Oc([]))
        with mock.patch.dict(Q.HANDLERS, {"act.work": boom}):
            with self.assertRaises(EnvFailure):
                Q.run_one(c2, led.work_claim(1)[0])
        self.assertEqual([w["id"] for w in led.work_items("failed")], [wid])

    def test_network_failure_does_not_burn_attempts(self):
        """Ревью 26.11 п.60: обе попытки task.resume ушли в одно окно падения сети — failed."""
        import urllib.error

        led = self.ledger
        wid = led.work_enqueue("task.resume", "ADAS-1@open:1", "{}")
        boom = mock.Mock(side_effect=urllib.error.URLError("urlopen error timed out"))
        ctx = self.ctx(Oc([]))
        with mock.patch.dict(Q.HANDLERS, {"task.resume": boom}):
            for _ in range(3):
                row = led.work_claim(1)[0]
                with self.assertRaises(urllib.error.URLError):
                    Q.run_one(ctx, row)
        self.assertEqual([w["id"] for w in led.work_items("queued")], [wid])
        self.assertEqual(led.work_items("failed"), [])

    def test_dry_does_not_queue(self):
        oc = Oc(['```json\n{"actions": [{"background": "разобрать беги"}]}\n```'])
        with patch_mm("resolve_ticket", return_value=""):
            MM.handle_one(self.ctx(oc, dry=True), self.MSG)
        self.assertEqual(self.ledger.work_items(), [])
        self.assertFalse(self.ledger.done("chat", "p1"))
        self.assertEqual(self.replies, [])


class TestJobs(unittest.TestCase):
    def test_work_job_background(self):
        def load(name):
            with open(os.path.join(HERE, "config", name), encoding="utf-8") as f:
                return parse_yaml(f.read())

        jobs, st = load("jobs.yaml")["jobs"], load("settings.yaml")
        self.assertEqual(jobs["work"]["pipeline"], "work")
        self.assertNotIn("work", st["loop"]["priority_jobs"])  # фон: без приоритета на слот модели
        self.assertIn("chat", st["loop"]["priority_jobs"])


if __name__ == "__main__":
    unittest.main()


class TestTicketFromThread(unittest.TestCase):
    """«Оформи задачей» в треде MM → тикет на меня, сессия треда = сессия задачи, ссылка в тред."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "l.sqlite3"))
        self.ledger.set_state("opencode.session.thread-r0", "ses_thread")
        self.replies = []
        self.mm = SimpleNamespace(reply=lambda ch, text, root_id=None: self.replies.append((root_id, text)))
        self.jira = __import__("orchestrator.core.services", fromlist=["FakeJira"]).FakeJira([])
        self.n0 = len(self.jira.tickets)  # FakeJira([]) — с демо-тикетами
        self.seen = []

    def ctx(
        self,
        answer,
        dry=False,
        settings=None,
        turn='```json\n{"actions": [{"ticket": "добавить поля DaDebug в adas-spec"}]}\n```',
    ):
        seen = self.seen

        class Oc(EngineBase):
            def run(self, prompt, **kw):  # ход чата: модель поняла просьбу завести задачу
                return turn, "ses_thread"

            def run_json(self, prompt, **kw):
                seen.append({**kw, "prompt": prompt})
                return answer, "ses_thread"

        return Context(
            Settings({"workspace": self.tmp, **(settings or {})}),
            SimpleNamespace(engine=Oc(), mattermost=self.mm, jira=self.jira),
            self.ledger,
            Logger(quiet=True),
            dry_run=dry,
            run_id="r1",
        )

    MSG = {"post_id": "p1", "root_id": "r0", "channel_id": "c1", "text": "@qwen заведи задачу по этому"}

    def test_description_gets_thread_and_its_links_by_code(self):
        # 02.12 ADAS-55753: модель выбросила из пересказа ссылку на флеймграфы в Confluence — теперь раздел кодом
        conf = "https://confluence.e-kama.com/display/ADAS/1+Profiling+results%3A+eng+build"
        self.mm.thread = lambda pid: [
            {"post_id": "r0", "author": "timur", "at": 1.0, "text": f"📎 Флеймграфы: [eng]({conf})."},
            {"post_id": "p1", "author": "me", "at": 2.0, "text": "без ссылок"},
        ]
        self.mm.permalink = lambda pid: f"https://mm/pl/{pid}"
        ctx = self.ctx({"summary": "Разложить appware", "description": "пересказ без ссылок"})
        with (
            mock.patch.object(identity, "login", return_value="me"),
            mock.patch.object(identity, "jira_url", return_value="https://jira"),
            patch_mm("resolve_ticket", return_value=""),
        ):
            MM.handle_one(ctx, self.MSG)
        desc = self.jira.tickets[-1]["description"]
        self.assertTrue(desc.startswith("пересказ без ссылок"))
        self.assertIn("## Источник", desc)
        self.assertIn("* Тред: https://mm/pl/r0", desc)
        self.assertIn(f"* {conf}", desc)

    def test_live_creates_assigns_binds_session(self):
        ctx = self.ctx(
            {"summary": "Гейт  скачка\nполосы", "description": "что и зачем"},
            settings={"inbox": {"ticket_project": "LMB", "ticket_type": "Bug"}},
        )
        with (
            mock.patch.object(identity, "login", return_value="me"),
            mock.patch.object(identity, "jira_url", return_value="https://jira"),
        ):
            with patch_mm("resolve_ticket", return_value=""):
                out = MM.handle_one(ctx, self.MSG)
        key = out["ticket"]
        t = self.jira.tickets[-1]
        self.assertEqual(
            (t["id"], t["title"], t["type"], t["description"]), (key, "Гейт скачка полосы", "Bug", "что и зачем")
        )
        self.assertTrue(key.startswith("LMB-"))
        self.assertEqual(self.jira.assigned, [(key, "me")])
        # сессия треда задаче не отдаётся: задача начинает свою (аудит сессий 21.11, ADAS-54796 — 172 тыс. токенов)
        self.assertIsNone(self.ledger.get_state(f"opencode.session.{key}"))
        self.assertEqual(self.seen[0]["resume"], "ses_thread")  # ход — в сессии треда
        self.assertEqual(self.seen[0]["agent"], "orc-reader")
        self.assertIn("(что оформить: добавить поля DaDebug в adas-spec)", self.seen[0]["prompt"])
        self.assertIn(f"[{key}](https://jira/browse/{key})", self.replies[0][1])
        self.assertEqual(self.replies[0][0], "r0")
        self.assertTrue(self.ledger.done("chat", "p1"))

    def _live(self, turn, answer=None):
        ctx = self.ctx(answer or {"summary": "Поля DaDebug", "description": "d"}, turn=turn)
        with (
            mock.patch.object(identity, "login", return_value="me"),
            mock.patch.object(identity, "jira_url", return_value="https://jira"),
            patch_mm("resolve_ticket", return_value=""),
            mock.patch.object(self.jira, "search", return_value=[{"summary": "Поля DaDebug"}], create=True),
        ):
            return MM.handle_one(ctx, self.MSG)

    def test_ticket_and_do_new_queues_task(self):
        """«заведи и сделай» — блок действий ticket + do new: тикет, затем он же в очередь task.run."""
        self.MSG = {**self.MSG, "text": "@qwen заведи задачу по этому и сделай"}
        out = self._live('Заведу и возьму.\n```json\n{"actions": [{"ticket": "поля DaDebug"}, {"do": "new"}]}\n```')
        key = out["actions"][0]["ticket"]["ticket"]
        rows = self.ledger.work_items("queued")
        self.assertEqual([(r["kind"], r["key"]) for r in rows], [(act.TASK_KIND, f"{key}#p1")])
        # 28.11: одно сообщение на запрос — текст модели, под ним строки действий (agents/shared/status)
        self.assertEqual(len(self.replies), 1, self.replies)
        text = self.replies[0][1]
        self.assertTrue(text.startswith("Заведу и возьму."), text)
        self.assertLess(text.index(f"Завёл задачу [{key}]"), text.index("взял:"))
        self.assertTrue(self.ledger.done("chat", "p1"))

    def test_change_request_without_ticket_words_takes_new_ticket(self):
        """03.12: «сделай правки в аддоне, создай мр» — слов «задача/тикет» нет, но тикет тем же блоком берут в работу:
        заводится и встаёт в очередь (раньше — «задачу не завожу — не просили» и «не беру»)."""
        self.MSG = {**self.MSG, "text": "@qwen сделай правки в аддоне, создай мр в адцу и скинь сюда ссылку на мр"}
        out = self._live('```json\n{"actions": [{"ticket": "пулы DA в аддоне"}, {"do": "new"}]}\n```')
        key = out["actions"][0]["ticket"]["ticket"]
        self.assertEqual([r["key"] for r in self.ledger.work_items("queued")], [f"{key}#p1"])
        self.assertNotIn("не завожу", self.replies[-1][1])

    def test_ticket_only_asked_do_new_refused(self):
        """10.12 appware!400: «заведи задачу …» — модель дописала do: new; задача заводится, в работу не встаёт."""
        out = self._live('```json\n{"actions": [{"ticket": "поля DaDebug"}, {"do": "new"}]}\n```')
        self.assertTrue(out["actions"][0]["ticket"]["ticket"])
        self.assertEqual(self.ledger.work_items("queued"), [])
        self.assertIn("делать не просили", self.replies[-1][1])

    def test_ticket_alone_still_needs_ask(self):
        self.MSG = {**self.MSG, "text": "@qwen разбери проблему из этого треда и предложи решение"}
        before = len(self.jira.tickets)
        self._live('```json\n{"actions": [{"ticket": "разбор"}]}\n```')
        self.assertEqual(len(self.jira.tickets), before)
        self.assertIn("не завожу", self.replies[-1][1])

    def test_text_and_background(self):
        out = self._live(
            'Тикет назначен на Даниила, беги разберу.\n```json\n{"actions": [{"background": "разбор бегов"}]}\n```'
        )
        self.assertTrue(out["actions"][0]["background"]["queued"])
        self.assertEqual([r["kind"] for r in self.ledger.work_items("queued")], [MM.WORK_KIND])
        self.assertEqual(len(self.replies), 1, self.replies)  # 28.11: текст и «взял» — одним сообщением
        self.assertTrue(self.replies[0][1].startswith("Тикет назначен на Даниила, беги разберу."))
        self.assertIn("взял: разбор бегов", self.replies[0][1])

    def test_do_new_without_ticket_refused(self):
        self._live('```json\n{"actions": [{"do": "new"}]}\n```')
        self.assertEqual(self.ledger.work_items("queued"), [])
        self.assertIn("не беру", self.replies[-1][1])

    def test_actions_parse(self):
        txt, acts, bad = MM.actions(
            'ответ\n```json\n{"actions": [{"do": "ADAS-1"}, {"x": 1}, {"ticket": " a   b "}]}\n```'
        )
        self.assertEqual((txt, acts, bad), ("ответ", [{"do": "ADAS-1"}, {"ticket": "a b"}], False))
        txt, acts, bad = MM.actions('ответ\n```json\n{"actions": [{"do": "ADAS-1"},]}\n```')
        self.assertEqual((txt, acts, bad), ("ответ", [], True))  # битый блок — только текст
        self.assertEqual(MM.actions('пример:\n```json\n{"a": 1}\n```'), ('пример:\n```json\n{"a": 1}\n```', [], False))
        self.assertEqual(MM.actions("В ФОН: разобрать беги")[1], [])  # прежних маркеров больше нет — просто текст
        self.assertEqual(len(MM.actions('```json\n{"actions": [' + ", ".join(['{"do": "A-1"}'] * 5) + "]}\n```")[1]), 3)

    def test_dry_only_draft(self):
        ctx = self.ctx({"summary": "Гейт", "description": "d"}, dry=True)
        with patch_mm("resolve_ticket", return_value=""):
            out = MM.handle_one(ctx, self.MSG)
        self.assertEqual(out["draft"], "Гейт")
        self.assertEqual(len(self.jira.tickets), self.n0)
        self.assertEqual(self.replies, [])
        self.assertFalse(self.ledger.done("chat", "p1"))
        with open(os.path.join(self.tmp, "traces", "oc-ticket-r1.md"), encoding="utf-8") as f:
            self.assertIn("# Гейт", f.read())

    def test_required_fields_passed_and_failures_capped(self):
        ctx = self.ctx(
            {"summary": "Поля DaDebug", "description": "d"},
            settings={"inbox": {"ticket_fields": {"customfield_10111": "1455"}, "chat_attempts": 2}},
        )
        with (
            mock.patch.object(identity, "login", return_value="me"),
            mock.patch.object(identity, "jira_url", return_value="https://jira"),
            patch_mm("resolve_ticket", return_value=""),
        ):
            MM.handle_one(ctx, self.MSG)
        self.assertEqual(self.jira.tickets[-1]["extra"], {"customfield_10111": "1455"})
        # Jira отказывает — 2 попытки, потом сообщение помечено и ошибка в треде
        self.jira.create = mock.Mock(side_effect=RuntimeError("customfield_10111 required"))
        msg = {**self.MSG, "post_id": "p2"}
        for _ in range(2):
            with (
                self.assertRaises(RuntimeError),
                patch_mm("resolve_ticket", return_value=""),
                mock.patch.object(identity, "login", return_value="me"),
            ):
                MM.handle_one(
                    self.ctx({"summary": "s", "description": "d"}, settings={"inbox": {"chat_attempts": 2}}), msg
                )
        self.assertTrue(self.ledger.done("chat", "p2"))
        # 28.11: промежуточный сбой молчит (👀 и «Смотрю…» остаются), в тред — один итог
        self.assertFalse(any("попробую ещё раз" in t for _, t in self.replies), self.replies)
        self.assertIn("не получилось (2 попытки)", self.replies[-1][1])

    def test_unparsed_retried_then_capped(self):
        """Пересказ не разобран — сбой через inbox.chat_attempts: сразу в тред, повтор, потом пометка
        (раньше SkipItem — молча, ход модели раз в минуту бесконечно)."""
        for _ in range(3):
            with self.assertRaises(RuntimeError), patch_mm("resolve_ticket", return_value=""):
                MM.handle_one(self.ctx({"oops": 1}), self.MSG)
        self.assertEqual(len(self.jira.tickets), self.n0)
        self.assertTrue(self.ledger.done("chat", "p1"))
        self.assertEqual(len(self.replies), 1, self.replies)  # 28.11: промежуточные сбои молчат, итог — один
        self.assertIn("3 попытки", self.replies[0][1])


class TestTaskFromChat(unittest.TestCase):
    """Действие do <ключ> от модели → проверка тикета → очередь → пайплайн task → ссылки на MR в тред."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "l.sqlite3"))
        self.replies = []
        self.mm = SimpleNamespace(reply=lambda ch, text, root_id=None: self.replies.append((root_id, text)))
        from orchestrator.core.services import FakeJira

        self.jira = FakeJira(
            [{"id": "ADAS-54775", "title": "Поля DaDebug"}, {"id": "ADAS-1", "title": "чужая", "mine": False}]
        )

    def ctx(self, out='```json\n{"actions": [{"do": "ADAS-54775"}]}\n```', dry=False):
        class Oc(EngineBase):
            def run(self, prompt, **kw):
                return out, "ses_t"

        return Context(
            Settings({"workspace": self.tmp}),
            SimpleNamespace(engine=Oc(), mattermost=self.mm, jira=self.jira),
            self.ledger,
            Logger(quiet=True),
            dry_run=dry,
            run_id="r1",
        )

    MSG = {"post_id": "p1", "root_id": "r0", "channel_id": "c1", "text": "@qwen сделай задачу про поля DaDebug"}
    RESULT = {
        "ticket": "ADAS-54775",
        "opened": 2,
        "needs": "",
        "details": [
            {"repo": "adas/adas-spec", "title": "поля в DaDebugSnapshot", "action": "", "mr": "adas/adas-spec!160"},
            {
                "repo": "adas/software/navigation/navigation",
                "title": "бамп и конверсия",
                "action": "",
                "mr": "adas/software/navigation/navigation!420",
            },
        ],
    }

    def test_queued_then_task_runs_and_links_mrs(self):
        with patch_mm("resolve_ticket", return_value=""):
            out = MM.handle_one(self.ctx(), self.MSG)
        self.assertTrue(out["queued"])
        self.assertTrue(self.replies[0][1].startswith("взял: ADAS-54775 — Поля DaDebug"))
        self.assertTrue(self.ledger.done("chat", "p1"))
        with (
            mock.patch("orchestrator.agents.task.task_one", return_value=self.RESULT) as task,
            mock.patch.object(identity, "gitlab_url", return_value="https://g"),
        ):
            res = WORK(self.ctx(), None)
        task.assert_called_once()
        self.assertEqual(task.call_args[0][1]["id"], "ADAS-54775")
        self.assertEqual(task.call_args[0][1]["request"], self.MSG["text"].replace("@qwen", "").strip())
        self.assertIn("thread", task.call_args[0][1])  # тред до просьбы — в задачу (03.12 ADAS-55753)
        self.assertEqual(res["done"], 1)
        last = self.replies[-1][1]
        self.assertIn("[adas-spec!160](https://g/adas/adas-spec/-/merge_requests/160)", last)
        self.assertIn("[navigation!420](https://g/adas/software/navigation/navigation/-/merge_requests/420)", last)

    def test_model_text_no_double_ack(self):
        """27.11 тред ADAS-55590: модель ответила «Взял в работу…» + do — в тред одно сообщение, без кодового «взял»."""
        out = 'Взял в работу ADAS-54775: поля DaDebug.\n```json\n{"actions": [{"do": "ADAS-54775"}]}\n```'
        with patch_mm("resolve_ticket", return_value=""):
            res = MM.handle_one(self.ctx(out=out), self.MSG)
        self.assertTrue(res["queued"])
        self.assertEqual([t for _, t in self.replies if "ADAS-54775" in t].__len__(), 1)
        self.assertFalse(any(re.search(r"(?m)^взял:", t) for _, t in self.replies))

    def test_label_does_not_hide_ack(self):
        """27.11 (ревью): тред привязан к тикету (метка «по ADAS-N»), модель ответила без ключа — кодовое «взял» уходит."""
        out = 'Сейчас посмотрю.\n```json\n{"actions": [{"do": "ADAS-54775"}]}\n```'
        tgt = {"key": "task:ADAS-54775", "label": "ADAS-54775", "ticket": "ADAS-54775"}
        with patch_mm("resolve_ticket", return_value=""), patch_mm("target_of", return_value=tgt):
            res = MM.handle_one(self.ctx(out=out), self.MSG)
        self.assertTrue(res["queued"])
        self.assertTrue(any(re.search(r"(?m)^взял: ADAS-54775", t) for _, t in self.replies), self.replies)

    def test_key_match_by_word(self):
        """ADAS-547751 в ответе — не ADAS-54775: «взял» уходит."""
        out = 'Похоже на ADAS-547751.\n```json\n{"actions": [{"do": "ADAS-54775"}]}\n```'
        with patch_mm("resolve_ticket", return_value=""):
            MM.handle_one(self.ctx(out=out), self.MSG)
        self.assertTrue(any(re.search(r"(?m)^взял: ADAS-54775", t) for _, t in self.replies), self.replies)

    def test_deferred_step_needs_in_reply(self):
        """Шаг отложен до зависимости (нет тега) — в тред «ждём: …» рядом с MR других шагов."""
        with patch_mm("resolve_ticket", return_value=""):
            MM.handle_one(self.ctx(), self.MSG)
        res = {**self.RESULT, "needs": "тег adas-spec с !155"}
        with (
            mock.patch("orchestrator.agents.task.task_one", return_value=res),
            mock.patch.object(identity, "gitlab_url", return_value="https://g"),
        ):
            WORK(self.ctx(), None)
        self.assertIn("ждём: тег adas-spec с !155", self.replies[-1][1])

    def test_jira_comment_says_what_we_wait_for(self):
        from orchestrator.agents.task import jira_comment

        plan = {"jira_comment": "Поля добавлены в adas-spec.", "needs": "тег adas-spec с !155"}
        body = jira_comment(plan, [{"mr": "adas/adas-spec!155", "title": "поля", "action": "x"}])
        self.assertIn("Ждём: тег adas-spec с !155", body)
        idle = jira_comment({**plan, "jira_comment": "нечего делать"}, [])
        # шагов нет, ждём тега — «ждём события», а не «нужно уточнить» (ревью 26.11, п.72)
        self.assertIn("Ждём внешнего события", idle)
        self.assertNotIn("нужно уточнить", idle)

    def test_foreign_or_unknown_ticket_refused(self):
        for out in (
            '```json\n{"actions": [{"do": "ADAS-1"}]}\n```',
            '```json\n{"actions": [{"do": "ADAS-999"}]}\n```',
            '```json\n{"actions": [{"do": "эту"}]}\n```',
        ):
            self.replies.clear()
            with patch_mm("resolve_ticket", return_value=""):
                MM.handle_one(self.ctx(out), {**self.MSG, "post_id": out})
            self.assertTrue(self.replies[0][1].startswith("не беру"), self.replies)
        self.assertEqual(self.ledger.work_items(), [])

    def test_same_ticket_not_doubled(self):
        with patch_mm("resolve_ticket", return_value=""):
            MM.handle_one(self.ctx(), self.MSG)
            MM.handle_one(self.ctx(), {**self.MSG, "post_id": "p2"})
        self.assertEqual(len(self.ledger.work_items("queued")), 1)
        self.assertIn("уже в работе", self.replies[-1][1])

    def test_dry_nothing(self):
        with patch_mm("resolve_ticket", return_value=""):
            MM.handle_one(self.ctx(dry=True), self.MSG)
        self.assertEqual((self.ledger.work_items(), self.replies), ([], []))
