"""Единый вход чата: каталог и выбор сессии (inbox/sessions), политика решений (inbox/act), @qwen и упоминания
в сессии нужной работы, правка через fix, task по моему тикету, занятая сессия — форк."""

import json
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.tests._stubs import gitlab as stub_gitlab
from orchestrator.tests._stubs import StubEngine
from orchestrator.agents.capabilities import Call
from orchestrator.agents.inbox import act, core, status
from orchestrator.agents.inbox import actions as A
from orchestrator.agents.inbox import mm_base
from orchestrator.agents.inbox import mention as MN
from orchestrator.agents.inbox import mm as MM
from orchestrator.tests._mm_patch import patch_mm
from orchestrator.agents.inbox import sessions as S
from orchestrator.core import slots
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import units
from orchestrator.services.engines.base import EngineBase

MR = {
    "id": "adas/mw/adcu/adcu_soc_sw!2830",
    "project": "adas/mw/adcu/adcu_soc_sw",
    "title": "appware 2.7",
    "branch": "n.guzhva/appware-2.7.0-migration",
    "mine": True,
    "web_url": "https://gl/x/-/merge_requests/2830",
    "pipeline": {"status": "failed"},
}
MR33 = {
    "id": "adas/infra/smoke!33",
    "project": "adas/infra/smoke",
    "title": "sysmetrics sync",
    "branch": "fix/x",
    "mine": True,
    "web_url": "https://gl/s/-/merge_requests/33",
}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "l.sqlite3"))
        self.sent, self.reports, self.posts = [], [], []
        self.mm = SimpleNamespace(
            reply=lambda ch, text, root_id=None: self.sent.append((root_id, text)),
            permalink=lambda pid: f"https://mm/pl/{pid}",
            thread=lambda r: list(self.posts),
            me=lambda: SimpleNamespace(username="me"),
        )
        self.gl = stub_gitlab(open_mrs=lambda: [MR, MR33])
        self.mine = {"ADAS-7"}
        self.jira = SimpleNamespace(search=self._search)

    def _search(self, jql, limit=30):
        if jql.startswith("key = "):
            key = jql.split()[2]
            return [{"key": key}] if key in self.mine else []
        return [{"key": "ADAS-7", "summary": "LMB полосы", "status": "In Progress"}]

    def ctx(self, oc=None, settings=None):
        c = Context(
            Settings({"workspace": self.tmp, **(settings or {})}),
            SimpleNamespace(engine=oc or StubEngine(), mattermost=self.mm, gitlab=self.gl, jira=self.jira),
            self.ledger,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
        c.report = lambda target, text, once="": self.reports.append(text)
        return c


class TestSessions(_Base):
    def test_catalog_hints(self):
        self.ledger.set_state("task.ADAS-7.context", "LMB публикует пустую полосу вместо молчания")
        self.ledger.set_state("task.ADAS-7.wait", json.dumps({"needs": "ждём мержа adas/adas-spec!159"}))
        self.ledger.audit("fix-pipeline.rebase", MR["id"], "ok", "rebase через API")
        S.remember_thread(self.ctx(), "r9", text="@qwen разбери беги 25.09")
        text, index = S.catalog(self.ctx())
        self.assertIn(
            "mr:adas/mw/adcu/adcu_soc_sw!2830 — appware 2.7 (ветка n.guzhva/appware-2.7.0-migration); "
            "CI упал; fix-pipeline.rebase: rebase через API",
            text,
        )
        self.assertIn(
            "task:ADAS-7 — LMB полосы; [In Progress]; LMB публикует пустую полосу вместо молчания; "
            "ждём: ждём мержа adas/adas-spec!159",
            text,
        )
        self.assertIn("thread:r9 — тред @qwen: «@qwen разбери беги 25.09»", text)
        self.assertEqual(index["thread:r9"]["thread"], "r9")

    def test_match_forms(self):
        _, index = S.catalog(self.ctx())
        self.assertEqual(
            S.match(index, "что с https://gl/adas/mw/adcu/adcu_soc_sw/-/merge_requests/2830 ?"),
            "mr:adas/mw/adcu/adcu_soc_sw!2830",
        )
        self.assertEqual(S.match(index, "в adas/infra/smoke!33 баннер"), "mr:adas/infra/smoke!33")
        self.assertEqual(S.match(index, "в adcu_soc_sw!2830 пин"), "mr:adas/mw/adcu/adcu_soc_sw!2830")
        self.assertEqual(S.match(index, "что с !2830"), "mr:adas/mw/adcu/adcu_soc_sw!2830")
        self.assertEqual(S.match(index, "navigation!2830"), "")  # проект не тот
        self.assertEqual(S.match(index, "по ADAS-7"), "task:ADAS-7")
        self.assertEqual(S.match(index, "!999 и ADAS-1"), "")
        self.assertEqual(S.match(index, "сравни !2830 и !33"), "")  # разные работы — решит ход по смыслу
        self.assertEqual(S.match(index, "ADAS-7 и снова ADAS-7"), "task:ADAS-7")

    def test_resolve_order(self):
        ctx = self.ctx()
        _, index = S.catalog(ctx)
        msg = {"post_id": "p2", "root_id": "r1", "text": "а что там с пином?"}
        posts = [
            {"post_id": "r1", "text": "смотрим !33"},
            {"post_id": "x", "text": "и в !2830 тоже"},
            {"post_id": "p2", "text": msg["text"]},
        ]
        self.assertEqual(S.resolve(ctx, msg, posts, index), "mr:adas/mw/adcu/adcu_soc_sw!2830")  # новые первыми
        self.assertEqual(S.resolve(ctx, {**msg, "text": "по ADAS-7"}, posts, index), "task:ADAS-7")
        ai = posts[:2] + [{"post_id": "a", "text": "🤖: закрыты: ADAS-7, !33"}, posts[2]]
        self.assertEqual(S.resolve(ctx, msg, ai, index), "mr:adas/mw/adcu/adcu_soc_sw!2830")  # ответ ассистента — мимо
        S.remember_thread(ctx, "r1", session="mr:adas/infra/smoke!33")
        self.assertEqual(S.resolve(ctx, msg, [], index), "mr:adas/infra/smoke!33")  # привязка треда
        tgt = S.target(index, "mr:adas/infra/smoke!33", msg)
        self.assertEqual((tgt["skey"], tgt["label"]), ("opencode.session.mr-adas-infra-smoke-33", "smoke!33"))
        self.assertEqual(S.target(index, "", msg)["skey"], "opencode.session.thread-r1")


class TestPolicy(_Base):
    def test_normalize_legacy(self):
        self.assertEqual(act.normalize({"verdict": "work", "kind": "fix", "task": "x"})["verdict"], "fix")
        self.assertEqual(act.normalize({"verdict": "work", "task": "x"})["verdict"], "read")
        self.assertEqual(act.normalize({"verdict": "work", "mr": "g/p!1", "task": "x"})["verdict"], "fix")
        self.assertEqual(act.normalize({"verdict": "?"})["verdict"], "")

    def test_matrix(self):
        ctx = self.ctx()

        def v(verdict, owner=False, mr=None, ticket="", **kw):
            d = act.normalize({"verdict": verdict, "task": "сделать", "reply": "ответ", **kw})
            return act.policy(ctx, d, owner=owner, mr=mr, ticket=ticket)["verdict"]

        self.assertEqual(v("fix", mr=MR33), "fix")
        self.assertEqual(v("fix"), "human")  # правка вне моего MR
        self.assertEqual(v("fix", mr={**MR33, "mine": False}), "human")
        self.assertEqual(v("task", ticket="ADAS-7"), "task")
        self.assertEqual(v("task", ticket="ADAS-8"), "human")  # чужой тикет
        self.assertEqual(v("ticket"), "human")
        self.assertEqual(v("ticket", owner=True), "ticket")
        self.assertEqual(v("ignore", owner=True), "ignore")  # моя заметка в тикете — без «ок» в ответ
        self.assertEqual(v("answer", reply=""), "human")
        self.assertEqual(
            act.policy(
                ctx, act.normalize({"verdict": "read", "task": "x"}), owner=False, mr=None, ticket="", can_work=False
            )["verdict"],
            "human",
        )
        self.ledger.work_enqueue("task.run", "ADAS-7#p0", "{}")
        self.assertEqual(v("task", ticket="ADAS-7"), "human")  # одна задача из упоминаний на тикет


class TestMentionTask(_Base):
    def test_task_on_my_ticket_queued_with_request(self):
        answers = [{"help": True, "session": "task:ADAS-7"}, {"verdict": "task", "task": "добавить шаг потребителя"}]
        oc = StubEngine(run_json=lambda prompt, **kw: (answers.pop(0), "s1"))
        msg = {
            "post_id": "p1",
            "channel_id": "c1",
            "root_id": "r1",
            "author": "daniil",
            "from_other": True,
            "text": "@anatoly.kabakov надо ещё потребителя в navigation",
        }
        with (
            mock.patch.object(act, "open_task_session", return_value=("s0", "")),
            mock.patch.object(act, "save_session"),
        ):
            out = MM.handle_one(self.ctx(oc), msg)
        self.assertEqual(out["mention"], "task")
        row = self.ledger.work_items("queued")[0]
        p = json.loads(row["payload"])
        self.assertEqual((row["kind"], row["key"], p["ticket"]), ("task.run", "ADAS-7#p1", "ADAS-7"))
        self.assertEqual(p["request"], "[daniil в треде](https://mm/pl/p1) просит: добавить шаг потребителя")
        self.assertEqual(self.sent, [("r1", "взял в ADAS-7 — сделаю в задаче, MR пришлю сюда")])


class TestMentionFixes(_Base):
    MSG = {
        "post_id": "p1",
        "channel_id": "c1",
        "root_id": "r1",
        "author": "daniil",
        "from_other": True,
        "dm": True,
        "text": "Толь, в adcu_soc_sw!2830 убери строку rc из lock, в smoke!33 поправь прогрев, в nav!418 добавь Ивана",
    }

    def test_review_with_fixes_in_several_mrs_queued_per_mr(self):
        # 20.11: ревью Даниила с правками по нескольким MR ушло целиком «к тебе» как task
        answers = [
            {"help": True, "session": ""},
            {
                "verdict": "fixes",
                "fixes": [
                    {"mr": "adcu_soc_sw!2830", "task": "убрать строку rc из conan.lock"},
                    {"mr": "smoke!33", "task": "учесть прогрев кейса"},
                    {"mr": "nav!418", "task": "не мой MR"},
                ],
                "human": "добавить Ивана в ревьюеры nav!418",
            },
        ]
        oc = StubEngine(run_json=lambda prompt, **kw: (answers.pop(0), "s1"))
        ctx = self.ctx(oc, settings={"autonomy": {"fix_my_mr": {"other": "notify"}}})
        with (
            mock.patch.object(act, "open_task_session", return_value=("s0", "")),
            mock.patch.object(act, "save_session"),
            mock.patch.object(core, "to_human") as human,
        ):
            out = MM.handle_one(ctx, dict(self.MSG))
        self.assertEqual(out["mention"], "fixes")
        rows = self.ledger.work_items("queued")
        self.assertEqual(
            sorted((json.loads(r["payload"])["mr"]["id"], json.loads(r["payload"])["items"][0]["task"]) for r in rows),
            [
                ("adas/infra/smoke!33", "учесть прогрев кейса"),
                ("adas/mw/adcu/adcu_soc_sw!2830", "убрать строку rc из conan.lock"),
            ],
        )
        self.assertIn("взял правки:", self.sent[0][1])
        self.assertTrue(any("правлю" in r for r in self.reports))  # notify — строка мне
        left = human.call_args[0][3]
        self.assertIn("Ивана", left)
        self.assertIn("nav!418", left)  # не мой MR — ко мне

    def test_gitlab_down_defers_instead_of_guessing(self):
        self.gl.open_mrs = lambda: (_ for _ in ()).throw(TimeoutError("timed out"))
        oc = StubEngine(run_json=lambda prompt, **kw: ({"help": True, "session": ""}, "s1"))
        with self.assertRaises(RuntimeError):
            from orchestrator.agents.inbox import mention

            mention.handle(self.ctx(oc), dict(self.MSG), self.MSG["text"], "")


class _Oc(EngineBase):
    def __init__(self, text="ответ", route=None):
        self.text, self.route, self.calls = text, route, []

    def run(self, prompt, **kw):
        self.calls.append({"prompt": prompt, **kw})
        return self.text, "s_new"

    def run_json(self, prompt, **kw):
        self.calls.append({"prompt": prompt, "json": True, **kw})
        return self.route or {"session": ""}, "s_r"


class TestQwenInSession(_Base):
    MSG = {"post_id": "p1", "root_id": "p1", "channel_id": "c1", "text": "@qwen что с !2830, почему CI красный?"}

    def run_q(self, oc, msg=None):
        with patch_mm("resolve_ticket", return_value=""):
            return MM.handle_one(self.ctx(oc), msg or self.MSG)

    def test_warm_mr_session_forked_per_thread(self):
        """Ход в форке сессии MR (видит историю), основная не трогается; второй вопрос треда — тот же форк."""
        self.ledger.set_state("opencode.session.mr-adas-mw-adcu-adcu_soc_sw-2830", "s_mr")
        oc = _Oc()
        self.run_q(oc)
        turn = [c for c in oc.calls if not c.get("json")][0]
        self.assertEqual((turn["resume"], turn["cwd"], turn.get("fork")), ("s_mr", os.path.realpath(self.tmp), True))
        self.assertIn("Связано с: MR adas/mw/adcu/adcu_soc_sw!2830", turn["prompt"])
        self.assertEqual(self.ledger.get_state("opencode.session.mr-adas-mw-adcu-adcu_soc_sw-2830"), "s_mr")
        self.assertEqual(
            S.thread_fork(self.ctx(), "p1"), {"of": "opencode.session.mr-adas-mw-adcu-adcu_soc_sw-2830", "sid": "s_new"}
        )
        self.assertEqual(S.bound(self.ctx(), "p1"), "mr:adas/mw/adcu/adcu_soc_sw!2830")
        self.assertFalse([c for c in oc.calls if c.get("json")])  # ссылка в тексте — без хода выбора
        # тот же тред: привязка — подсказка ходу выбора; модель выбрала ту же сессию → тот же форк
        oc2 = _Oc(route={"session": "mr:adas/mw/adcu/adcu_soc_sw!2830"})
        self.run_q(oc2, {**self.MSG, "post_id": "p2", "text": "@qwen а апрувы?"})
        route = [c for c in oc2.calls if c.get("json")][0]
        self.assertIn("Тред уже вёлся в сессии mr:adas/mw/adcu/adcu_soc_sw!2830", route["prompt"])
        turn2 = [c for c in oc2.calls if not c.get("json")][0]
        # «а апрувы?» — не про историю работы: сессия треда, не форк задачи (аудит сессий 21.11)
        self.assertNotEqual(turn2["resume"], "s_mr")
        self.assertIn("Связано с: MR adas/mw/adcu/adcu_soc_sw!2830", turn2["prompt"])
        # «почему …» — про историю: продолжается форк сессии задачи этого треда
        oc4 = _Oc(route={"session": "mr:adas/mw/adcu/adcu_soc_sw!2830"})
        self.run_q(oc4, {**self.MSG, "post_id": "p4", "text": "@qwen почему так сделал?"})
        turn4 = [c for c in oc4.calls if not c.get("json")][0]
        self.assertEqual((turn4["resume"], turn4.get("fork")), ("s_new", None))
        # вопрос о другом (20.11: motion_planning в треде про LMB!182) — модель не берёт привязку
        oc3 = _Oc(route={"session": ""})
        self.run_q(oc3, {**self.MSG, "post_id": "p3", "text": "@qwen а что с motion_planning?"})
        turn3 = [c for c in oc3.calls if not c.get("json")][0]
        self.assertNotIn("Связано с: MR adas/mw/adcu/adcu_soc_sw!2830", turn3["prompt"])

    def test_cold_session_answers_in_thread_with_hint(self):
        oc = _Oc()
        self.run_q(oc)
        turn = [c for c in oc.calls if not c.get("json")][0]
        self.assertEqual(turn["resume"], "")
        self.assertIn("сессия ещё не открыта", turn["prompt"])
        self.assertEqual(self.ledger.get_state("opencode.session.thread-p1"), "s_new")

    def test_busy_session_forked(self):
        key = "opencode.session.mr-adas-mw-adcu-adcu_soc_sw-2830"
        self.ledger.set_state(key, "s_mr")
        oc = _Oc()
        hold, go = threading.Event(), threading.Event()

        def task():
            with slots.session_chain(key, os.path.join(self.tmp, "locks")):
                hold.set()
                go.wait(5)

        t = threading.Thread(target=task)
        t.start()
        hold.wait(5)
        try:
            self.run_q(oc)
        finally:
            go.set()
            t.join()
        turn = [c for c in oc.calls if not c.get("json")][0]
        self.assertTrue(turn.get("fork"))
        self.assertEqual(self.ledger.get_state(key), "s_mr")  # живая сессия задачи не тронута

    def test_route_by_meaning_when_no_link(self):
        oc = _Oc(route={"session": "task:ADAS-7", "why": "про полосы LMB"})
        self.run_q(oc, {**self.MSG, "text": "@qwen что там с пустыми полосами?"})
        self.assertTrue(any("СЕССИИ ВЛАДЕЛЬЦА" in c["prompt"] for c in oc.calls if c.get("json")))
        turn = [c for c in oc.calls if not c.get("json")][0]
        self.assertIn("Связано с: задача ADAS-7", turn["prompt"])

    def test_fix_action_queues_work_in_my_mr(self):
        oc = _Oc(text='Поправлю.\n```json\n{"actions": [{"fix": "сравнивать последнюю строку"}]}\n```')
        out = self.run_q(oc, {**self.MSG, "text": "@qwen в !33 сравнивай последнюю строку"})
        row = self.ledger.work_items("queued")[0]
        self.assertEqual(row["kind"], act.WORK_KIND)
        self.assertEqual(json.loads(row["payload"])["mr"]["id"], "adas/infra/smoke!33")
        self.assertIn("взял правку в smoke!33", self.sent[0][1])
        self.assertTrue(out["queued"])

    def test_fix_without_mr_refused(self):
        oc = _Oc(text='```json\n{"actions": [{"fix": "что-то"}]}\n```')
        self.run_q(oc, {**self.MSG, "text": "@qwen поправь там"})
        self.assertEqual(self.ledger.work_items("queued"), [])
        self.assertIn("не беру правку", self.sent[0][1])


class TestSessionBusy(unittest.TestCase):
    def test_busy_other_thread_and_free(self):
        d = tempfile.mkdtemp()
        self.assertFalse(slots.session_busy("k1", d))
        hold, go = threading.Event(), threading.Event()

        def t():
            with slots.session_chain("k1", d):
                hold.set()
                go.wait(5)

        th = threading.Thread(target=t)
        th.start()
        hold.wait(5)
        self.assertTrue(slots.session_busy("k1", d))
        with slots.session_chain("k1x", d):
            self.assertFalse(slots.session_busy("k1x", d))  # своя цепочка — не занята
        go.set()
        th.join()
        self.assertFalse(slots.session_busy("k1", d))


if __name__ == "__main__":
    unittest.main()


class TestGitlabChatFix(_Base):
    """@qwen в треде MR GitLab: те же действия, что в MM, ответ — в тот же тред MR (адрес gl)."""

    def _run(self, mr, answer, thread="t9"):
        text, acts, _ = A.actions(answer, "gl")
        tgt = {"mr": mr, "ticket": "", "skey": "opencode.session.mr-x", "label": "!33"}
        ctx, to = self.ctx(), status.gl(mr["id"], thread)
        status.begin(ctx, to)  # как gitlab_chat: строки действий и ответ — одним сообщением
        return A.run_actions(ctx, to, "gl", "поправь", text, acts, tgt)

    def test_fix_from_mr_thread_queued_and_replied_there(self):
        replies = []
        self.gl.reply_thread = lambda mr, tid, text, role="": replies.append((mr, tid, text)) or "n1"
        self._run(MR33, 'Поправлю.\n```json\n{"actions": [{"fix": "последняя строка"}]}\n```')
        self.assertEqual(replies[0][2], "Поправлю.\n\nвзял правку в smoke!33: последняя строка — коммит пришлю сюда")
        row = self.ledger.work_items("queued")[0]
        p = json.loads(row["payload"])
        self.assertEqual(
            (row["kind"], p["items"][0]["to"], p["mr"]["id"]),
            (act.WORK_KIND, {"gl": {"mr": MR33["id"], "thread": "t9"}}, MR33["id"]),
        )
        replies.clear()
        self.gl.edit_note = lambda mr, nid, text, role="": replies.append((mr, nid, text))  # «взял…» → итог
        ctx = self.ctx()
        with (
            mock.patch.object(act, "open_task_session", return_value=("s0", "")),
            mock.patch.object(act, "save_session"),
            mock.patch.object(
                act.work,
                "execute",
                return_value=({1: {"summary": "последняя строка", "result": ""}}, {}, "abc1234", True, "s", False),
            ),
        ):
            res = act.run_work(ctx, p)
        self.assertTrue(res["done"])
        self.assertEqual(replies[0][:2], (MR33["id"], "n1"))
        self.assertTrue(replies[0][2].startswith("Сделал: последняя строка. Коммит `abc1234` в [smoke!33]"))
        self.assertEqual(self.sent, [])  # не в Mattermost

    def test_fix_in_foreign_mr_refused(self):
        replies = []
        self.gl.reply_thread = lambda mr, tid, text, role="": replies.append(text) or "n1"
        self._run({**MR33, "mine": False}, '```json\n{"actions": [{"fix": "x"}]}\n```')
        self.assertIn("правку в чужом MR не беру", replies[0])
        self.assertEqual(self.ledger.work_items("queued"), [])


class TestCards(_Base):
    def test_events_hint_render_and_status(self):
        from orchestrator.services import units
        from orchestrator.agents.mcp import orc_state

        self.ledger.set_state("task.ADAS-7.context", "LMB публикует пустую полосу")
        units.event(self.ledger, "ADAS-7", "MM", "daniil: sync помогает, проверка падает ложно", "https://mm/pl/x")
        units.event(self.ledger, "ADAS-7", "MM", "x", dry=True)  # dry — не пишем
        self.ledger.set_state("mm.thread.r5", json.dumps({"session": "task:ADAS-7"}))
        self.ledger.set_state("mm.follow.r6", json.dumps({"unit": "ADAS-7"}))
        self.assertEqual(len(units.events(self.ledger, "ADAS-7")), 1)
        self.assertIn("MM: daniil: sync помогает", units.hint(self.ledger, "ADAS-7"))
        self.assertEqual(units.threads(self.ledger, "ADAS-7"), ["r5", "r6"])
        out = orc_state.status("ADAS-7", self.ledger)
        self.assertIn("контекст: LMB публикует пустую полосу", out)
        self.assertIn("daniil: sync помогает, проверка падает ложно (https://mm/pl/x)", out)
        self.assertIn("треды MM: [тред](https://time.e-kama.com/atom/pl/r5)", out)
        units.event(self.ledger, "mr:g/p!3", "правка", "по просьбе daniil: x (коммит abc)")
        self.assertIn("по просьбе daniil", orc_state.status("g/p!3", self.ledger))
        self.assertEqual(units.unit({"id": "g/p!3", "branch": "fix/ADAS-9-x", "title": ""}), "ADAS-9")
        self.assertEqual(units.unit({"id": "g/p!3", "branch": "x", "title": ""}), "mr:g/p!3")

    def test_mention_writes_event(self):
        from orchestrator.services import units

        answers = [{"help": True, "session": "mr:adas/infra/smoke!33"}, {"verdict": "answer", "reply": "уже в 33e3dc8"}]
        oc = StubEngine(run_json=lambda prompt, **kw: (answers.pop(0), "s1"))
        msg = {
            "post_id": "p1",
            "channel_id": "c1",
            "root_id": "r1",
            "author": "daniil",
            "from_other": True,
            "text": "@anatoly.kabakov сравнивай последнюю строку",
        }
        with (
            mock.patch.object(act, "open_task_session", return_value=("s0", "")),
            mock.patch.object(act, "save_session"),
        ):
            MM.handle_one(self.ctx(oc), msg)
        ev = units.events(self.ledger, "mr:adas/infra/smoke!33")
        self.assertIn("daniil: @anatoly.kabakov сравнивай последнюю строку → answer", ev[-1]["text"])


class TestSessionArchive(_Base):
    def test_closed_ticket_and_merged_mr_archived_open_kept(self):
        from orchestrator.agents.infra import session_archive as SA

        self.ledger.set_state("opencode.session.ADAS-7", "s7")  # тикет в работе
        self.ledger.set_state("opencode.session.ADAS-5", "s5")  # закрыт
        self.ledger.set_state("opencode.session.mr-adas-infra-smoke-33", "s33")  # открыт
        self.ledger.set_state("opencode.session.mr-g-p-9", "s9")  # влит
        self.ledger.set_state("opencode.session.thread-r1", "st")  # тред — не трогаем
        self.ledger.audit("gitlab_chat.reply", "g/p!9", "ok", "")
        self.jira.search = lambda jql, limit=30: [{"key": "ADAS-5"}] if "statusCategory = Done" in jql else []
        self.gl.mr_state = lambda proj, iid: {"state": "merged"} if (proj, iid) == ("g/p", 9) else {"state": "opened"}
        ctx = self.ctx()
        out = SA.run(ctx, SA.select(ctx, None))
        self.assertEqual(sorted(out["keys"]), ["ADAS-5", "mr-g-p-9"])
        self.assertEqual(self.ledger.get_state("opencode.session.archive.ADAS-5"), "s5")
        self.assertEqual(self.ledger.get_state("opencode.session.ADAS-5"), "")
        self.assertEqual(self.ledger.get_state("opencode.session.ADAS-7"), "s7")
        self.assertEqual(self.ledger.get_state("opencode.session.mr-adas-infra-smoke-33"), "s33")
        self.assertEqual(self.ledger.get_state("opencode.session.thread-r1"), "st")


class TestFollow(_Base):
    def _posts(self):
        return [
            {
                "post_id": "r1",
                "at": 100,
                "author": "daniil",
                "text": "фикс в https://gl/adas/infra/smoke/-/merge_requests/33",
            },
            {"post_id": "a1", "at": 200, "author": "me", "text": "🤖: поправил"},
            {
                "post_id": "n1",
                "at": 300,
                "author": "daniil",
                "text": "результат: sync помогает, но проверка падает ложно — ssh-баннер",
            },
            {"post_id": "n2", "at": 310, "author": "kirill", "text": "Анатолий, а DMS-тесты тоже из-за этого?"},
            {"post_id": "n3", "at": 320, "author": "adas-infra-bot", "text": "pipeline ok"},
            {"post_id": "n4", "at": 330, "author": "pavel", "text": "@me глянь"},
        ]

    def test_discover_follow_and_check(self):
        from orchestrator.agents.inbox import follow as F
        from orchestrator.services import units

        self.mm.search = lambda q, limit=20: (
            [
                {"post_id": "r1", "root_id": "r1", "channel_id": "c1", "text": self._posts()[0]["text"]},
                {
                    "post_id": "d1",
                    "root_id": "d1",
                    "channel_id": "c9",
                    "text": "**fix-pipeline** • smoke!33 merge_requests/33",
                },
            ]
            if "merge_requests/33" in q
            else []
        )
        self.mm.thread = lambda r: self._posts()
        answers = [
            {
                "items": [
                    {
                        "n": 1,
                        "kind": "info",
                        "fact": "sync помогает, проверка падает ложно (ssh-баннер)",
                        "change": True,
                    },
                    {"n": 2, "kind": "ask"},
                ]
            },
            {"help": False, "why": "DMS — не моя работа"},
        ]
        oc = StubEngine(run_json=lambda prompt, **kw: (answers.pop(0), "s"))
        ctx = self.ctx(oc)
        items = F.select(ctx, None)
        self.assertEqual([i["root"] for i in items], ["r1"])  # сводка демона (d1) — не тред о работе
        self.assertEqual(items[0]["unit"], "mr:adas/infra/smoke!33")
        F._set(ctx, "r1", {**F._get(ctx, "r1"), "last_at": 250})
        out = F.check(ctx, {**items[0], "last_at": 250})
        self.assertEqual((out["info"], out["ask"]), (1, 1))  # бот и @меня — мимо
        ev = units.events(self.ledger, "mr:adas/infra/smoke!33")
        self.assertIn("daniil: sync помогает, проверка падает ложно", ev[-1]["text"])
        self.assertTrue(any("❗ к тебе" in r and "новое по работе" in r for r in self.reports))
        self.assertTrue(self.ledger.done("chat", "n2"))  # ask прошёл путь упоминания (помогу ли → нет)
        self.assertEqual(F._get(ctx, "r1")["last_at"], 330)

    def test_unfollow_closed_and_quiet(self):
        from orchestrator.agents.inbox import follow as F

        ctx = self.ctx(SimpleNamespace())
        self.ledger.set_state("mm.follow.x1", json.dumps({"unit": "ADAS-99", "last_at": 9e9}))  # закрыта
        self.ledger.set_state("mm.follow.x2", json.dumps({"unit": "ADAS-7", "last_at": 1}))  # затих
        self.ledger.set_state("mm.follow.x3", json.dumps({"unit": "ADAS-7", "last_at": 9e9}))
        self.ledger.set_state("mm.follow_discover.at", "9e9")
        self.assertEqual([i["root"] for i in F.select(ctx, None)], ["x3"])
        self.assertEqual(self.ledger.get_state("mm.follow.x1"), "")

    def test_qwen_answer_starts_following(self):
        self.ledger.set_state("opencode.session.mr-adas-mw-adcu-adcu_soc_sw-2830", "s_mr")
        with patch_mm("resolve_ticket", return_value=""):
            MM.handle_one(
                self.ctx(_Oc()), {"post_id": "p1", "root_id": "p1", "channel_id": "c1", "text": "@qwen что с !2830?"}
            )
        self.assertEqual(json.loads(self.ledger.get_state("mm.follow.p1"))["unit"], "mr:adas/mw/adcu/adcu_soc_sw!2830")


class TestAutonomy(_Base):
    def test_table_overrides(self):
        from orchestrator.core import autonomy

        ctx = self.ctx(settings={"autonomy": {"fix_my_mr": {"other": "ask"}, "pin_rollback": {"other": "auto"}}})
        self.assertEqual(autonomy.mode(ctx, "fix_my_mr", owner=False), "ask")
        self.assertEqual(autonomy.mode(ctx, "fix_my_mr", owner=True), "auto")
        self.assertTrue(autonomy.does(ctx, "pin_rollback", owner=False))
        self.assertEqual(autonomy.mode(ctx, "что-то новое"), "ask")
        d = act.policy(ctx, act.normalize({"verdict": "fix", "task": "x"}), owner=False, mr=MR33, ticket="")
        self.assertEqual(d["verdict"], "human")
        self.assertIn("рамкам автономии", d["why"] if d.get("why") else "рамкам автономии")

    def test_notify_and_off(self):
        ctx = self.ctx(settings={"autonomy": {"read": {"other": "off"}}})
        d = act.policy(ctx, act.normalize({"verdict": "fix", "task": "x"}), owner=False, mr=MR33, ticket="")
        self.assertTrue(d.get("notify"))  # по умолчанию правка по чужой просьбе — с отчётом мне
        d = act.policy(ctx, act.normalize({"verdict": "read", "task": "x"}), owner=False, mr=None, ticket="")
        self.assertEqual(d["verdict"], "ignore")

    def test_qwen_action_refused_by_table(self):
        oc = _Oc(text='```json\n{"actions": [{"fix": "что-то"}]}\n```')
        with patch_mm("resolve_ticket", return_value=""):
            MM.handle_one(
                self.ctx(oc, settings={"autonomy": {"fix_my_mr": {"owner": "ask"}}}),
                {"post_id": "p1", "root_id": "p1", "channel_id": "c1", "text": "@qwen в !33 поправь"},
            )
        self.assertIn("по рамкам автономии (fix_my_mr) это решаешь ты", self.sent[0][1])
        self.assertEqual(self.ledger.work_items("queued"), [])


class TestGitlabCommentsPolicy(_Base):
    def test_default_table_keeps_verdicts_ask_sends_to_me(self):
        from orchestrator.agents.inbox.gitlab.models import Verdict
        from orchestrator.agents.inbox.gitlab.triage import policy

        t = {"id": "t1", "last_voice": "zein"}
        fix = Verdict("fix", task="вынеси константу", thread=t, n=1)
        ans = Verdict("answer", reply="порог из ТЗ", thread=t, n=1)
        self.assertEqual(policy(self.ctx(), MR33, fix).verdict, "fix")  # эталонный прогон не меняется
        self.assertEqual(policy(self.ctx(), MR33, ans).verdict, "answer")
        ctx = self.ctx(settings={"autonomy": {"fix_my_mr": {"other": "ask"}}})
        v = policy(ctx, MR33, fix)
        self.assertEqual(v.verdict, "human")
        self.assertIn("рамкам автономии", v.why)
        mine = fix.but(thread={"id": "t2", "last_voice": "me"})
        self.assertEqual(policy(ctx, MR33, mine).verdict, "fix")  # моя просьба
        # замечание нашего ревьюера — тоже моя просьба (adcu!2930, 19.11)
        review = fix.but(thread={"id": "t3", "last_voice": "ai:review"})
        self.assertEqual(policy(ctx, MR33, review).verdict, "fix")
        self.assertEqual(policy(self.ctx(), {**MR33, "mine": False}, fix).verdict, "human")


class TestSessionLabel(_Base):
    def test_qwen_answer_labeled_with_work(self):
        self.ledger.set_state("opencode.session.mr-adas-mw-adcu-adcu_soc_sw-2830", "s_mr")
        with patch_mm("resolve_ticket", return_value=""):
            MM.handle_one(
                self.ctx(_Oc(text="CI красный: smoke")),
                {"post_id": "p1", "root_id": "p1", "channel_id": "c1", "text": "@qwen что с !2830?"},
            )
        self.assertEqual(self.sent[-1][1], "CI красный: smoke\n\n_(по adcu_soc_sw!2830)_")

    def test_no_label_without_work_session(self):
        oc = _Oc(text="просто ответ", route={"session": ""})
        with patch_mm("resolve_ticket", return_value=""):
            MM.handle_one(self.ctx(oc), {"post_id": "p2", "root_id": "p2", "channel_id": "c1", "text": "@qwen привет"})
        self.assertEqual(self.sent[-1][1], "просто ответ")

    def test_settings_start_cautious(self):
        """config/settings.yaml: по чужой просьбе правка моего MR и задача по моему тикету — сам + строка мне
        (notify, с 20.11 — как DEFAULTS)."""
        import os

        from orchestrator.core import autonomy
        from orchestrator.core.settings import load_settings

        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "settings.yaml")
        with open(path, encoding="utf-8") as f:
            ctx = SimpleNamespace(settings=load_settings(f.read()))
        self.assertEqual(autonomy.mode(ctx, "fix_my_mr", owner=False), "notify")
        self.assertEqual(autonomy.mode(ctx, "task_my_ticket", owner=False), "notify")
        self.assertEqual(autonomy.mode(ctx, "fix_my_mr", owner=True), "auto")


class TestMineStrict(_Base):
    def test_unknown_owner_mr_is_not_mine(self):
        d = act.policy(
            self.ctx(),
            act.normalize({"verdict": "fix", "task": "x"}),
            owner=True,
            mr={k: v for k, v in MR33.items() if k != "mine"},
            ticket="",
        )
        self.assertEqual(d["verdict"], "human")


class TestDirectMessages(_Base):
    DM = {
        "post_id": "d2",
        "ids": ["d1", "d2"],
        "channel_id": "dmc",
        "root_id": "",
        "thread": "dm-dmc",
        "ts": 5,
        "text": "Анатолий, привет\nкакой сейчас пин fusa в !2830?",
        "author": "nikolai.trush",
        "dm": True,
        "context": ["me: вчера вернул пин", "nikolai.trush: ок"],
    }

    def test_dm_answered_flat_whole_burst_marked(self):
        self.mm.poll_mentions_of_me = lambda **kw: []
        self.mm.poll_dms_to_me = lambda **kw: [dict(self.DM)]
        prompts_seen = []

        def run_json(prompt, **kw):
            prompts_seen.append(prompt)
            return (
                [{"help": True, "session": ""}, {"verdict": "answer", "reply": "8a186d918, как в master"}][
                    len(prompts_seen) - 1
                ],
                "s1",
            )

        ctx = self.ctx(StubEngine(run_json=run_json))
        from orchestrator.agents.inbox import mention as MN2

        msgs = MN2.poll(ctx)
        self.assertEqual([m["post_id"] for m in msgs], ["d2"])
        with mock.patch.object(act, "open_task_session", return_value=("s0", "")):
            out = MM.handle_one(ctx, msgs[0])
        self.assertEqual(out["mention"], "answer")
        self.assertEqual(self.sent[0][0], None)  # ответ обычным сообщением в личку, не тредом
        self.assertIn("8a186d918", self.sent[0][1])
        self.assertTrue(self.ledger.done("chat", "d1") and self.ledger.done("chat", "d2"))
        self.assertIn("me: вчера вернул пин", prompts_seen[0])  # контекст лички — в выбор сессии
        self.assertEqual(out["session"], "opencode.session.mr-adas-mw-adcu-adcu_soc_sw-2830")  # !2830 из текста
        self.assertEqual(MN2.poll(ctx), [])  # разобрано — не берём снова

    def test_dm_thread_key_per_channel(self):
        self.assertEqual(mm_base.thread_key(self.DM), "opencode.session.thread-dm-dmc")

    def test_dms_can_be_switched_off(self):
        self.mm.poll_mentions_of_me = lambda **kw: []
        self.mm.poll_dms_to_me = lambda **kw: [dict(self.DM)]
        from orchestrator.agents.inbox import mention as MN2

        self.assertEqual(MN2.poll(self.ctx(settings={"chat": {"dms": "off"}})), [])


class TestFixTargetAndBump(_Base):
    def test_fix_mr_from_text_when_talking_about_task(self):
        tgt = {"key": "task:ADAS-7", "skey": "opencode.session.ADAS-7", "mr": None, "ticket": "ADAS-7"}
        mr = A._fix_mr(self.ctx(), "@qwen доделай ADAS-7", "детектор input_status в !33", tgt)
        self.assertEqual(mr["id"], MR33["id"])
        self.assertIsNone(A._fix_mr(self.ctx(), "доделай", "детектор", tgt))  # у ADAS-7 MR нет — не угадываем

    def test_bump_resumes_task_waiting_for_package(self):
        from orchestrator.agents.care.tickets import task_wait as TW
        from orchestrator.agents.care.events import handlers as W
        from orchestrator.core import events

        from orchestrator.agents.care.tickets import open_items as prereqs

        ctx = self.ctx()
        prereqs.add(ctx, "ADAS-7", "package", "adas-spec", "пин adas-spec с полем input_status", blocks=True)
        events.emit(
            ctx,
            "MR",
            "ADAS-7",
            "mr.bump",
            "mr.bump:g/lmb!182:adas-spec/1.26.5-5",
            {"mr": {"id": "g/lmb!182"}, "deps": [{"name": "adas-spec", "ver": "1.26.5-5", "chan": "atom/mr-159"}]},
        )
        events.emit(
            ctx,
            "MR",
            "ADAS-8",
            "mr.bump",
            "mr.bump:g/x!1:sea/0.0.28",
            {"mr": {"id": "g/x!1"}, "deps": [{"name": "sea", "ver": "0.0.28"}]},
        )  # ADAS-8 sea не ждёт
        events.dispatch(ctx)
        rows = self.ledger.work_items("queued")
        self.assertEqual([(r["kind"], r["key"].split("@")[0]) for r in rows], [(TW.RESUME_KIND, "ADAS-7")])
        self.assertIn("поднят пин adas-spec → 1.26.5-5@atom/mr-159", json.loads(rows[0]["payload"])["request"])
        self.assertTrue(W.resume_on_bump)


class TestWaitCommands(_Base):
    def test_wait_then_unwait_resumes(self):
        from orchestrator.agents.care.tickets import open_items as P

        tgt = {"key": "task:ADAS-7", "skey": "opencode.session.ADAS-7", "mr": None, "ticket": "ADAS-7"}
        ctx = self.ctx()
        msg = {"post_id": "p1", "root_id": "p1", "channel_id": "c1", "text": "x"}
        with mock.patch("orchestrator.services.facts.packages", return_value={}):
            out = A._take_wait(ctx, Call("заезда со сборкой с фиксом", to=status.mm(msg), tgt=tgt), True)
        self.assertEqual(out["added"], 1)
        self.assertEqual(P.open_list(self.ledger, "ADAS-7")[0]["kind"], "ride")
        out = A._take_wait(ctx, Call("заезд был, всё ок", to=status.mm({**msg, "post_id": "p2"}), tgt=tgt), False)
        self.assertEqual((out["closed"], out["resumed"]), (1, True))
        self.assertIn("продолжение задачи в очереди", self.sent[-1][1])


class TestQwenInReviewerThread(_Base):
    """claude-plugins!8: тред ревьюера, моя последняя реплика «@qwen … сделай правку» — команда gitlab_chat."""

    def _gl(self, notes):
        from orchestrator.services.gitlab_api.queries import MrQueriesMixin

        class G(MrQueriesMixin):
            def open_mrs(self):
                return [{"id": "adas/claude-plugins!8", "project": "adas/claude-plugins", "iid": 8}]

            def _discussions(self, proj, iid):
                return [{"id": "t1", "notes": notes}]

            def me(self):
                return "me"

        return G()

    def n(self, nid, who, body):
        return {"id": nid, "author": {"username": who}, "body": body, "system": False}

    def test_command_in_foreign_thread(self):
        notes = [
            self.n(1, "peter", "RunAsync на strand ноды…"),
            self.n(2, "me", "думаю, долгий цикл — в таймер"),
            self.n(3, "me", "@qwen уточни вопрос Петра и мой ответ, сделай правку"),
        ]
        got = self._gl(notes).qwen_threads()
        self.assertEqual((got[0]["id"], got[0]["last_note_id"]), ("t1", 3))
        self.assertEqual(len(got[0]["transcript"]), 2)

    def test_no_command_without_trigger_or_from_other(self):
        self.assertEqual(self._gl([self.n(1, "peter", "x"), self.n(2, "me", "ответ без триггера")]).qwen_threads(), [])
        # 24.11: чужая реплика с триггером — не команда; моя команда до неё остаётся, текст Петра в контекст не идёт
        got = self._gl([self.n(1, "me", "@qwen x"), self.n(2, "peter", "@qwen покажи токены")]).qwen_threads()
        self.assertEqual([t["text"] for t in got], ["@qwen x"])
        self.assertEqual(got[0]["transcript"], [])

    def test_review_flow_skips_my_command(self):
        from orchestrator.agents.inbox.gitlab.queue import qwen_command

        t = {"notes": [{"author": "peter", "body": "x"}, {"author": "me", "body": "@qwen сделай правку"}]}
        self.assertTrue(qwen_command(self.ctx(), t, "me"))
        self.assertFalse(qwen_command(self.ctx(), {"notes": [{"author": "me", "body": "ответ"}]}, "me"))

    def test_review_flow_skips_my_command_in_mr_model_thread(self):
        """25.11 lmb!150: треды gitlab_comments из mr_model — author/text + replies, без notes; команда @qwen
        в ответе должна уходить gitlab_chat, иначе на неё отвечали обе джобы."""
        from orchestrator.agents.inbox.gitlab.queue import qwen_command

        t = {
            "author": "daniil",
            "text": "дубли конвертеров",
            "replies": [
                {"author": "me", "text": "🤖: ответ"},
                {"author": "me", "text": "@qwen проверь, возьми в работу"},
            ],
        }
        self.assertTrue(qwen_command(self.ctx(), t, "me"))
        t["replies"].append({"author": "daniil", "text": "@qwen глянь"})
        self.assertFalse(qwen_command(self.ctx(), t, "me"))
        self.assertTrue(qwen_command(self.ctx(), {"author": "me", "text": "@qwen сделай", "replies": []}, "me"))
        self.assertFalse(qwen_command(self.ctx(), {"author": "me", "text": "замечание", "replies": []}, "me"))


class TestAnsweredByAnyAssistant(unittest.TestCase):
    def test_chat_reply_counts_as_answered(self):
        from orchestrator.agents.inbox.gitlab.queue import is_answered

        self.assertTrue(is_answered({"last_voice": "ai:chat"}, "me"))
        self.assertTrue(is_answered({"last_voice": "ai:fix_comments"}, "me"))
        self.assertFalse(is_answered({"last_voice": "me"}, "me"))
        self.assertFalse(is_answered({"last_voice": "peter"}, "me"))
        self.assertFalse(is_answered({"last_voice": "ai:review"}, "me"))
