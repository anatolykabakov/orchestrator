"""Уведомление «что сделал»: строки юзкейса → одно сообщение на прогон; ❗ — раз на ключ."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.ci import one as FP
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.runtime.runner import Runner
from orchestrator.core.services import FakeGitlab
from orchestrator.core.services.fakes import FakeMattermost


class MM(FakeMattermost):
    """Плоский режим уведомлений (notify.threads: false) — проверяем посты в канал, не треды."""

    def __init__(self):
        super().__init__()
        self.sent = []

    def post(self, target, text):
        self.sent.append((target, text))


MR = {
    "id": "g/p!7",
    "iid": 7,
    "project": "g/p",
    "title": "t",
    "author": "me",
    "mine": True,
    "threads": [],
    "target": "master",
    "behind": True,
    "ci": {"status": "success"},
    "diff": "",
    "sha": "abc",
    "web_url": "https://gl/g/p/-/merge_requests/7",
    "merge_status": "need_rebase",
}


class TestNotify(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nt_")
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "ledger.sqlite3"))
        self.mm, self.gl = MM(), FakeGitlab([dict(MR)])
        self.st = Settings(
            {
                "workspace": self.tmp,
                "state_dir": self.tmp,
                "notify": {"channel": "chan", "skip_jobs": ["chat"], "threads": False},
            }
        )

    def _runner(self):
        def factory(run_id, dry):
            ctx = Context(
                self.st,
                SimpleNamespace(gitlab=self.gl, git=None, mattermost=self.mm),
                self.ledger,
                Logger(quiet=True),
                dry_run=dry,
                run_id=run_id,
            )
            ctx.lockdir = self.tmp
            return ctx

        return Runner(factory, self.ledger)

    def test_one_message_per_run_with_mr_link(self):
        def agent(ctx, _):
            ctx.report(ctx.services.gitlab.get_mr("g/p!7"), "ребейз, push")
            ctx.bind(agent="x").report("ADAS-1", "комментарий в задаче")  # bind — тот же список

        self._runner().run(agent, dry_run=False, job="fix-pipeline")
        self.assertEqual(len(self.mm.sent), 1)
        target, text = self.mm.sent[0]
        self.assertEqual(target, "chan")
        self.assertIn("**fix-pipeline**", text)
        self.assertIn("• [p!7](https://gl/g/p/-/merge_requests/7) — ребейз, push", text)
        self.assertIn("• [ADAS-1](https://jira.e-kama.com/browse/ADAS-1) — комментарий в задаче", text)
        self.assertNotIn("audit --run", text)  # служебная строка прогона убрана

    def test_silent_when_dry_empty_or_skipped_job(self):
        r = self._runner()
        r.run(lambda ctx, _: ctx.report("x", "y"), dry_run=True, job="fix-pipeline")
        r.run(lambda ctx, _: None, dry_run=False, job="fix-pipeline")
        r.run(lambda ctx, _: ctx.report("x", "y"), dry_run=False, job="chat")
        self.assertEqual(self.mm.sent, [])

    def test_human_once_per_key(self):
        def agent(ctx, _):
            ctx.report("g/p!7", "❗ к тебе: z", once="k1")

        r = self._runner()
        r.run(agent, dry_run=False, job="fix-pipeline")
        r.run(agent, dry_run=False, job="fix-pipeline")
        self.assertEqual(len(self.mm.sent), 1)

    def test_fix_pipeline_rebase_reports(self):
        def agent(ctx, _):
            return FP.fix_pipeline_one(ctx, ctx.services.gitlab.get_mr("g/p!7"))

        self._runner().run(agent, dry_run=False, job="fix-pipeline")
        self.assertEqual(len(self.mm.sent), 1)
        self.assertIn("ребейз: серверный rebase на master, push", self.mm.sent[0][1])


class TestDisclosure(unittest.TestCase):
    """Подпись ИИ: «🤖: » в начале + метка роли (GitLab — тег, Jira — anchor, MM — без метки); по метке голоса."""

    def test_mark_once_with_role(self):
        from orchestrator.core.services.disclosure import mark, role_of

        out = mark("Поправил.", "fix_comments")
        self.assertTrue(out.startswith("🤖: Поправил."))
        self.assertTrue(out.endswith("<!-- orc:role:fix_comments -->"))
        self.assertEqual(role_of(out), "fix_comments")
        self.assertEqual(mark(out, "gitlab_comments"), out)  # повторно не ставим
        self.assertEqual(mark(""), "")

    def test_block_start_on_own_line(self):
        from orchestrator.core.services.disclosure import mark

        self.assertTrue(mark("## Что сделано\n- x", "task").startswith("🤖:\n\n## Что сделано"))
        self.assertTrue(mark("h3. Итог", "task", where="jira").startswith("🤖:\n\nh3. Итог"))

    def test_legacy_marker_does_not_suppress_signature(self):
        """claude-plugins!4: ответы со старой меткой <!-- orc:fix-comments --> уходили без подписи ИИ."""
        from orchestrator.core.services.disclosure import mark, role_of

        out = mark("Поправил.\n<!-- orc:fix-comments -->", "fix_comments")
        self.assertTrue(out.startswith("🤖: "))
        self.assertIn("<!-- orc:role:fix_comments -->", out)
        self.assertEqual(role_of("x <!-- orc:fix-comments -->"), "fix_comments")  # читаем по-прежнему

    def test_voices(self):
        from orchestrator.core.services.disclosure import mark, voice

        self.assertEqual(voice("zein", "fix it", "me"), "zein")
        self.assertEqual(voice("me", "сам пишу", "me"), "me")
        self.assertEqual(voice("me", mark("x", "review"), "me"), "ai:review")
        self.assertEqual(voice("me", mark("x", "fix_comments"), "me"), "ai:fix_comments")
        self.assertEqual(voice("me", "ok\n<!-- orc:fix-comments -->", "me"), "ai:fix_comments")  # старая метка
        old = "Поправил.\n\n🤖 _Ответ подготовлен: ИИ-ассистент ревью · AI-generated_"
        self.assertEqual(voice("me", old, "me"), "ai:review")  # прежний футер

    def test_jira_anchor_role(self):
        from orchestrator.core.services.disclosure import mark, plain, role_of

        out = mark("Итог", "task", where="jira")
        self.assertEqual(out, "🤖: Итог\n{anchor:orc-role-task}")
        self.assertNotIn("<!--", out)
        self.assertEqual(role_of(out), "task")
        self.assertEqual(role_of(mark("ответ", "jira", where="jira")), "jira")  # ответ на коммент ≠ итог задачи
        self.assertEqual(mark(out, "task", where="jira"), out)
        self.assertEqual(plain(out), "Итог")

    def test_mm_prefix_only(self):
        from orchestrator.core.services.disclosure import is_ai, mark

        out = mark("Завёл задачу ADAS-1", "chat", where="mm")
        self.assertEqual(out, "🤖: Завёл задачу ADAS-1")
        self.assertTrue(is_ai(out))
        self.assertFalse(is_ai("а робот 🤖: тут в середине"))
        self.assertFalse(is_ai("сам пишу"))


if __name__ == "__main__":
    unittest.main()


class NotifyChunksTest(unittest.TestCase):
    def test_long_report_is_split_by_lines(self):
        from orchestrator.core.runtime.runner import _chunks

        lines = [f"• тред {i}: " + "x" * 600 for i in range(30)]
        msgs = _chunks("**gitlab-comments**", lines, limit=9000)
        self.assertGreater(len(msgs), 1)
        self.assertTrue(all(len(m) <= 9000 for m in msgs))
        self.assertTrue(msgs[0].startswith(f"**gitlab-comments** (1/{len(msgs)})"))
        self.assertEqual(sum(m.count("• тред") for m in msgs), 30)  # ни одна строка не потеряна
        self.assertEqual(_chunks("**x**", ["• a"]), ["**x**\n• a"])


class TestOnceAfterDelivery(unittest.TestCase):
    def test_once_marked_only_after_successful_post(self):
        import tempfile, os
        from types import SimpleNamespace
        from orchestrator.core.context import Context, Logger
        from orchestrator.core.ledger import Ledger
        from orchestrator.core.settings import Settings
        from orchestrator.core.runtime import runner as RN

        class MM(FakeMattermost):
            def __init__(self, fail):
                super().__init__()
                self.fail, self.sent = fail, []

            def post(self, target, msg):
                if self.fail:
                    raise OSError("mm down")
                self.sent.append(msg)

        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        for fail, marked in ((True, False), (False, True)):
            mm = MM(fail)
            ctx = Context(
                Settings({"notify": {"channel": "c", "threads": False}}),
                SimpleNamespace(mattermost=mm),
                led,
                Logger(quiet=True),
                dry_run=False,
            )
            ctx.report("ADAS-1", "❗ к тебе: x", once="k1")
            self.assertFalse(led.done("notify", "k1"))  # до доставки не помечено
            RN._notify(ctx, "job", "p", False)
            self.assertEqual(led.done("notify", "k1"), marked)


class TestPendingNotify(unittest.TestCase):
    """07.12: ❗ не доставлена (TLS-таймаут), а тред уже обработан — повторного прогона нет. Досылается следующим
    уведомлением любой джобы, даже без своих строк."""

    def test_failed_flag_is_resent_by_next_run(self):
        from orchestrator.core.runtime import runner as RN

        class MM(FakeMattermost):
            def __init__(self, fail):
                super().__init__()
                self.fail, self.sent = fail, []

            def post(self, target, msg):
                if self.fail:
                    raise OSError("mm down")
                self.sent.append(msg)

        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))

        def ctx(mm):
            return Context(
                Settings({"notify": {"channel": "c", "threads": False}}),
                SimpleNamespace(mattermost=mm),
                led,
                Logger(quiet=True),
                dry_run=False,
            )

        c = ctx(MM(True))
        c.report("ADAS-1", "❗ к тебе: тред", once="k1")
        c.report("ADAS-1", "ребейз", once="")
        RN._notify(c, "gitlab-comments", "p", False)
        self.assertEqual([it["once"] for it in led.get_json(RN.PENDING)], ["k1"])

        RN._notify(c, "gitlab-comments", "p", False)  # снова сбой — без дублей в очереди
        self.assertEqual(len(led.get_json(RN.PENDING)), 1)

        mm = MM(False)
        RN._notify(ctx(mm), "fix-pipeline", "p", False)  # у прогона своих строк нет
        self.assertTrue(any("❗ к тебе: тред" in m for m in mm.sent))
        self.assertTrue(led.done("notify", "k1"))
        self.assertEqual(led.get_json(RN.PENDING), [])

        # 09.12: три джобы закончились разом — «недоставленное» пришло трижды; очередь забирает одна
        import threading
        import time as _t

        class Slow(MM):
            def post(self, target, msg):
                _t.sleep(0.2)
                super().post(target, msg)

        c = ctx(MM(True))
        c.report("ADAS-2", "❗ к тебе: другой тред", once="k2")
        RN._notify(c, "gitlab-comments", "p", False)
        slow = Slow(False)
        runs = [threading.Thread(target=RN._notify, args=(ctx(slow), j, "p", False)) for j in ("a", "b", "c")]
        for t in runs:
            t.start()
        for t in runs:
            t.join()
        self.assertEqual(sum("другой тред" in m for m in slow.sent), 1)


class TestReviewNotifyFixes(unittest.TestCase):
    """Ревью 26.11: п.58 (разные треды — одна подпись), п.7 (подпись до доставки), п.57 (корень демона — команда)."""

    def _ctx(self, led):
        return Context(
            Settings({"notify": {"channel": "c"}}), SimpleNamespace(), led, Logger(quiet=True), dry_run=False
        )

    def test_signature_keeps_thread(self):
        from orchestrator.core.runtime.notify import signature

        a = "❗ к тебе: [тред](https://g/x!1#note_1200202) — триаж: решать тебе"
        b = "❗ к тебе: [тред](https://g/x!1#note_1200209) — триаж: решать тебе"
        self.assertNotEqual(signature("u", a), signature("u", b))
        self.assertEqual(
            signature("u", "✅ гейт чистый BAG_2026_11_24_08_48_01"),
            signature("u", "✅ гейт чистый BAG_2026_11_25_09_00_00"),
        )

    def test_signature_marked_after_delivery(self):
        from orchestrator.core.runtime import notify as N

        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        led.set_state("notify.thread.ADAS-1", "root1")

        class Down:
            def post_thread(self, target, msg, root=None):
                raise OSError("mm 503")

        class Up:
            def __init__(self):
                self.sent = []

            def post_thread(self, target, msg, root=None):
                self.sent.append(msg)
                return "p"

        item = {"text": "❗ к тебе: CI красный", "ref": "ADAS-1", "unit": "ADAS-1"}
        with self.assertRaises(OSError):
            N.deliver(self._ctx(led), "job", [dict(item)], Down(), "c", lambda h, lines: ["\n".join(lines)])
        up = Up()
        N.deliver(self._ctx(led), "job", [dict(item)], up, "c", lambda h, lines: ["\n".join(lines)])
        self.assertTrue(any("CI красный" in m for m in up.sent))  # после сбоя — не «повтор»

    def test_daemon_roots_are_not_commands(self):
        from orchestrator.agents.chat.mm import from_daemon as _from_daemon
        from orchestrator.core.runtime.notify import _no_mention

        self.assertTrue(_from_daemon("📣 **Оркестратор · 26.11** — сеть\n❗ 13:30 ride-bot: закинь — «@qwen …»"))
        self.assertTrue(_from_daemon("🧵 **ADAS-1** — журнал работы"))
        self.assertFalse(_from_daemon("@qwen продолжи ADAS-1"))
        self.assertEqual(_no_mention("ответь «@qwen закинь ADAS-1»"), "ответь «qwen закинь ADAS-1»")
