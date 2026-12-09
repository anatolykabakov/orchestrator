import datetime
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.bootstrap import build_environment
from orchestrator.core.settings import parse_yaml
from orchestrator.core.runtime import Runner, Scheduler, load_jobs
from orchestrator.core.runtime.triggers import IntervalTrigger, build_trigger, parse_duration

JOBS = """
jobs:
  netcheck:
    trigger:
      interval: 10m
  mr-review:
    pipeline: mr_review
    trigger:
      daily: "09:00"
"""


class TestTriggers(unittest.TestCase):
    def test_parse_duration(self):
        self.assertEqual(parse_duration("30s"), 30)
        self.assertEqual(parse_duration("5m"), 300)
        self.assertEqual(parse_duration("2h"), 7200)

    def test_interval_inclusive_slot(self):
        t = IntervalTrigger(600)
        self.assertEqual(t.next_after(0), 0)  # due сразу
        self.assertEqual(t.next_after(1), 600)  # следующий слот
        self.assertEqual(t.next_after(600), 600)

    def test_unknown_trigger_is_an_error(self):
        for spec in (None, "manual", {"at": "09:00"}):
            with self.assertRaises(ValueError):
                build_trigger(spec)

    def test_daily_next_slot(self):
        t = build_trigger({"daily": "09:00"})
        day = datetime.date(2026, 11, 5)

        def at(h, m=0):
            return datetime.datetime.combine(day, datetime.time(h, m)).timestamp()

        # до 9:00 → сегодня 9:00; ровно 9:00 → сейчас; после → завтра 9:00
        self.assertEqual(t.next_after(at(7)), at(9))
        self.assertEqual(t.next_after(at(9)), at(9))
        nxt = datetime.datetime.fromtimestamp(t.next_after(at(14)))
        self.assertEqual((nxt.hour, nxt.minute, nxt.date()), (9, 0, datetime.date(2026, 11, 6)))


class TestScheduler(unittest.TestCase):
    def setUp(self):
        self.env = build_environment(tempfile.mkdtemp(prefix="orc_sched_"), quiet=True)
        self.runner = Runner(self.env.ctx_factory, self.env.ledger)
        self.jobs = load_jobs(parse_yaml(JOBS))

    def _sched(self, **kw):
        return Scheduler(self.jobs, self.runner, self.env.log, **kw)

    def test_pipeline_defaults_to_job_name(self):
        self.assertEqual([(j.name, j.pipeline) for j in self.jobs], [("netcheck", "netcheck"), ("mr-review", "mr_review")])

    def test_interval_due_daily_waits_for_its_slot(self):
        sched = self._sched()
        started, _ = sched.launch(now=0)
        sched.wait()
        self.assertEqual(started, ["netcheck"])

    def test_interval_not_refiring_in_same_slot(self):
        sched = self._sched()
        sched.launch(now=0)
        sched.wait()
        started, _ = sched.launch(now=1)
        self.assertEqual(started, [])

    def test_interrupted_job_starts_right_away(self):
        sched = self._sched(interrupted={"mr-review"})
        with mock.patch.object(self.runner, "run", return_value=SimpleNamespace(name="mr_review", status="ok")):
            started, _ = sched.launch(now=0)
            sched.wait()
        self.assertEqual(sorted(started), ["mr-review", "netcheck"])

    def test_corp_down_skips_interval_jobs(self):
        """Корп-сеть лежит (netcheck) — интервальная джоба с GitLab/Jira не бьётся в таймаут; netcheck — работает."""
        self.env.ledger.set_state("netcheck.state", '{"ok": false}')
        sched = self._sched()
        job = load_jobs(parse_yaml("jobs:\n  fix-pipeline:\n    pipeline: fix_pipeline\n    trigger: 5m\n"))[0]
        self.assertTrue(sched._net_down(job))
        self.assertFalse(sched._net_down(self.jobs[0]))  # netcheck — без корп-сети
        self.env.ledger.set_state("netcheck.state", '{"ok": true}')
        self.assertFalse(sched._net_down(job))

    def test_hung_job_reported_once(self):
        """Фоновая джоба дольше HUNG_S — одна строка в канал, не каждый тик."""
        sched = self._sched()
        posted = []
        mm = SimpleNamespace(post=lambda target, text: posted.append(text))
        fake_ctx = SimpleNamespace(services=SimpleNamespace(mattermost=mm), settings={"notify.channel": "~orc"})
        sched._started_at = {"work": 0.0}
        with (
            mock.patch.object(sched, "running", return_value=["work"]),
            mock.patch.object(self.runner, "ctx_factory", return_value=fake_ctx),
        ):
            sched._check_hung(now=sched.HUNG_S - 1)
            sched._check_hung(now=sched.HUNG_S + 1)
            sched._check_hung(now=sched.HUNG_S + 60)
        self.assertEqual(len(posted), 1)
        self.assertIn("work", posted[0])


if __name__ == "__main__":
    unittest.main()
