"""Отчёты по уровням (core/runtime/notify): рутина — в лог, работа — в тред единицы, ❗/✅ — в канал со ссылкой."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.runtime import notify as N
from orchestrator.core.runtime import runner as RN


class MM:
    def __init__(self):
        self.chan, self.thread, self.n = [], [], 0

    def post(self, target, text):
        self.chan.append(text)

    def post_thread(self, target, text, root_id=None):
        self.n += 1
        if root_id:
            self.thread.append((root_id, text))
        else:
            self.chan.append(text)
        return f"p{self.n}"

    def update_post(self, pid, text):
        self.updated = (pid, text)

    def permalink(self, pid):
        return f"https://mm/pl/{pid}"


MR = {"id": "g/p!7", "project": "g/p", "branch": "ADAS-9/x", "title": "t", "web_url": "https://gl/7"}


class TestNotifyRoute(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.mm = MM()

    def _run(self, job, fn):
        ctx = Context(
            Settings({"notify": {"channel": "c"}}),
            SimpleNamespace(mattermost=self.mm),
            self.led,
            Logger(quiet=True),
            dry_run=False,
        )
        fn(ctx)
        RN._notify(ctx, job, job, False)

    def test_levels(self):
        self.assertEqual(N.level("fix-pipeline", "нажал «build eng TDA4 SOC»"), "log")
        self.assertEqual(
            N.level(
                "fix-pipeline",
                "appware 2.8.0-dev.40+g1@atom/mr-375 → 2.8.0-dev.41+g2@atom/mr-375 "
                "(новая сборка appware!375, из appware!375), push",
            ),
            "log",
        )
        self.assertEqual(N.level("mr-review", "ревью: апрув"), "log")
        self.assertEqual(N.level("mr-review", "ревью: замечаний 3: [#1]"), "thread")
        self.assertEqual(N.level("work", "❗ к тебе: x"), "channel")
        self.assertEqual(N.level("netcheck", "корп-сеть восстановилась"), "channel")

    def test_unit_lines_only_in_thread_flag_on_root(self):
        def fn(ctx):
            ctx.report(MR, "нажал «build eng TDA4 SOC»")
            ctx.report(MR, "поправил 2 в abc: [#1], [#2]")
            ctx.report(MR, "❗ к тебе: CI красный, кодер не дал правок")

        self._run("fix-pipeline", fn)
        self.assertEqual(len(self.mm.chan), 1)  # только корень треда ADAS-9
        self.assertIn("🧵 **[ADAS-9]", self.mm.chan[0])
        body = self.mm.thread[0][1]
        self.assertIn("поправил 2", body)
        self.assertIn("❗ к тебе", body)
        self.assertNotIn("нажал", body)
        self.assertEqual(self.mm.updated[0], "p1")
        self.assertIn("❗ ждёт тебя", self.mm.updated[1])

    def test_repeat_suppressed_in_thread(self):
        self._run("work", lambda ctx: ctx.report("ADAS-1", "✅ последний гейт: заезд BAG_2026_11_19_10_50_58 чистый"))
        self._run("work", lambda ctx: ctx.report("ADAS-1", "✅ последний гейт: заезд BAG_2026_11_19_11_00_00 чистый"))
        self.assertEqual(sum("🧵" in x for x in self.mm.chan), 1)
        self.assertEqual(len(self.mm.thread), 1)

    def test_unit_inferred_from_text(self):
        self._run("work", lambda ctx: ctx.report("work#77", "❗ к тебе: task.resume ADAS-55324@step:x не вышла"))
        self.assertEqual(len(self.mm.chan), 1)
        self.assertIn("ADAS-55324", self.mm.chan[0])  # корень треда задачи, а не строка в канале
        self.assertEqual(len(self.mm.thread), 1)
        self.assertEqual(N.infer_unit("ride-bot", "какую катать? ADAS-1, ADAS-2"), "")

    def test_autonomy_merged_per_mr(self):
        def fn(ctx):
            for i in range(3):
                ctx.report(
                    MR, f"❗ к тебе: [тред](https://gl/7#n{i}) — по рамкам автономии решаешь ты (fix_my_mr): s{i}"
                )

        self._run("gitlab-comments", fn)
        line = self.mm.thread[-1][1]
        self.assertIn("3 тредов ждут твоего решения (fix_my_mr)", line)
        self.assertIn("https://gl/7#n2", line)

    def test_no_unit_goes_to_daily_thread(self):
        # 24.11: строки без единицы работы — в тред дня «📣 Оркестратор · ДД.ММ», не корнями в канал
        self._run("ride-bot", lambda ctx: ctx.report("ride-bot", "накат 2026.47.4: проверяю"))
        self._run("netcheck", lambda ctx: ctx.report("netcheck", "❗ корп-сеть недоступна"))
        self.assertEqual(len(self.mm.chan), 1)  # один корень — тред дня (фейк кладёт корни в chan)
        self.assertIn("Оркестратор", self.mm.chan[0])
        self.assertEqual(len(self.mm.thread), 2)  # строки обоих прогонов — ответами в нём


if __name__ == "__main__":
    unittest.main()
