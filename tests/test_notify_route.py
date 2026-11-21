"""Отчёты по уровням (runtime/notify): рутина — в лог, работа — в тред единицы, ❗/✅ — в канал со ссылкой."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.runtime import notify as N
from orchestrator.runtime import runner as RN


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

    def permalink(self, pid):
        return f"https://mm/pl/{pid}"


MR = {"id": "g/p!7", "project": "g/p", "branch": "ADAS-9/x", "title": "t", "web_url": "https://gl/7"}


class TestNotifyRoute(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.mm = MM()

    def _run(self, job, fn):
        ctx = Context(Settings({"notify": {"channel": "c"}}), SimpleNamespace(mattermost=self.mm), self.led,
                      Logger(quiet=True), dry_run=False)
        fn(ctx)
        RN._notify(ctx, job, job, False)

    def test_levels(self):
        self.assertEqual(N.level("fix-pipeline", "нажал «build eng TDA4 SOC»"), "log")
        self.assertEqual(N.level("fix-pipeline", "appware 2.8.0-dev.40+g1@atom/mr-375 → 2.8.0-dev.41+g2@atom/mr-375 "
                                 "(новая сборка appware!375, из appware!375), push"), "log")
        self.assertEqual(N.level("mr-review", "ревью: апрув"), "log")
        self.assertEqual(N.level("mr-review", "ревью: замечаний 3: [#1]"), "thread")
        self.assertEqual(N.level("work", "❗ к тебе: x"), "channel")
        self.assertEqual(N.level("netcheck", "корп-сеть восстановилась"), "channel")

    def test_routine_to_log_work_to_thread_human_to_channel(self):
        def fn(ctx):
            ctx.report(MR, "нажал «build eng TDA4 SOC»")
            ctx.report(MR, "поправил 2 в abc: [#1], [#2]")
            ctx.report(MR, "❗ к тебе: CI красный, кодер не дал правок")

        self._run("fix-pipeline", fn)
        self.assertEqual(len(self.mm.chan), 2)  # корень треда ADAS-9 + строка ❗
        self.assertIn("🧵 **[ADAS-9]", self.mm.chan[0])
        self.assertIn("❗ к тебе: CI красный", self.mm.chan[1])
        self.assertIn("[тред](https://mm/pl/p1)", self.mm.chan[1])
        self.assertNotIn("нажал", "".join(self.mm.chan) + "".join(t for _, t in self.mm.thread))
        body = self.mm.thread[0][1]
        self.assertIn("поправил 2", body)
        self.assertIn("❗ к тебе", body)  # и в тред — журнал полный

    def test_thread_reused_and_repeat_suppressed(self):
        self._run("work", lambda ctx: ctx.report("ADAS-1", "✅ последний гейт: заезд BAG_2026_11_19_10_50_58 чистый"))
        self._run("work", lambda ctx: ctx.report("ADAS-1", "✅ последний гейт: заезд BAG_2026_11_19_11_00_00 чистый"))
        self.assertEqual(sum("🧵" in x for x in self.mm.chan), 1)
        self.assertEqual(sum("✅" in x for x in self.mm.chan), 1)  # второй — только в тред
        self.assertEqual(len(self.mm.thread), 2)
        self.assertEqual({r for r, _ in self.mm.thread}, {"p1"})

    def test_autonomy_merged_per_mr(self):
        def fn(ctx):
            for i in range(3):
                ctx.report(MR, f"❗ к тебе: [тред](https://gl/7#n{i}) — по рамкам автономии решаешь ты (fix_my_mr): s{i}")

        self._run("gitlab-comments", fn)
        line = self.mm.chan[-1]
        self.assertIn("3 тредов ждут твоего решения (fix_my_mr)", line)
        self.assertIn("https://gl/7#n2", line)

    def test_no_unit_goes_to_channel(self):
        self._run("ride-bot", lambda ctx: ctx.report("ride-bot", "накат 2026.47.4: проверяю"))
        self.assertEqual(len(self.mm.chan), 1)
        self.assertEqual(self.mm.thread, [])


if __name__ == "__main__":
    unittest.main()
