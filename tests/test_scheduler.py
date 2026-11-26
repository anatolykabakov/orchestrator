import tempfile
import unittest

from orchestrator.bootstrap import build_environment
from orchestrator.core.settings import parse_yaml
from orchestrator.runtime import Runner, Scheduler, load_jobs
from orchestrator.runtime.triggers import (
    AtTrigger,
    IntervalTrigger,
    ManualTrigger,
    build_trigger,
    parse_duration,
)

JOBS = """
defaults:
  dry_run: true
jobs:
  digest:
    pipeline: digest
    trigger:
      interval: 10m
  mr-review-now:
    pipeline: mr_review
    trigger: manual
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

    def test_manual_never_autofires(self):
        self.assertIsNone(ManualTrigger().next_after(0))
        self.assertIsNone(build_trigger("manual").next_after(999999))

    def test_at_oneshot(self):
        t = AtTrigger(100)
        self.assertEqual(t.next_after(50), 100)
        self.assertIsNone(t.next_after(101))

    def test_daily_next_slot(self):
        import datetime

        t = build_trigger({"daily": "09:00"})
        day = datetime.date(2026, 11, 5)

        def at(h, m=0):
            return datetime.datetime.combine(day, datetime.time(h, m)).timestamp()

        # до 9:00 → сегодня 9:00; после → завтра 9:00; ровно 9:00 → сейчас
        self.assertEqual(t.next_after(at(7)), at(9))
        self.assertEqual(t.next_after(at(9)), at(9))
        nxt = datetime.datetime.fromtimestamp(t.next_after(at(14)))
        self.assertEqual((nxt.hour, nxt.minute), (9, 0))
        self.assertEqual(nxt.date(), datetime.date(2026, 11, 6))


class TestScheduler(unittest.TestCase):
    def setUp(self):
        self.env = build_environment(tempfile.mkdtemp(prefix="orc_sched_"), quiet=True)
        self.runner = Runner(self.env.ctx_factory, self.env.ledger)
        self.jobs = load_jobs(parse_yaml(JOBS))

    def test_interval_due_manual_not(self):
        sched = Scheduler(self.jobs, self.runner, self.env.log)
        outcomes = sched.tick(now=0)
        fired = {o.name for o in outcomes}
        self.assertIn("digest", fired)  # интервальный — сработал
        self.assertNotIn("mr_review", fired)  # manual — не сам по себе

    def test_interval_not_refiring_same_tick_window(self):
        sched = Scheduler(self.jobs, self.runner, self.env.log)
        sched.tick(now=0)
        # сразу следующий тик в тот же момент — слот уже сдвинут вперёд
        again = sched.tick(now=1)
        self.assertNotIn("digest", {o.name for o in again})

    def test_corp_down_skips_interval_jobs(self):
        """Ревью 26.11 п.60: корп лежит (netcheck) — интервальная джоба с GitLab/Jira не бьётся в таймаут."""
        self.env.ledger.set_state("netcheck.state", '{"ok": false, "since": "x"}')
        sched = Scheduler(self.jobs, self.runner, self.env.log)
        fired = [o for o in sched.tick(now=0) if o is not None]
        self.assertNotIn("digest", {getattr(o, "name", "") for o in fired})
        self.env.ledger.set_state("netcheck.state", '{"ok": true}')
        self.assertTrue(sched._net_down(self.jobs[0]) is False)


if __name__ == "__main__":
    unittest.main()


class TestStopBetweenJobs(unittest.TestCase):
    def test_signal_stops_before_next_job_of_the_tick(self):
        from orchestrator.runtime import loop as L

        ran = []

        class Runner:
            def run(self, agent, value=None, dry_run=False, job=""):
                ran.append(job)
                sched._stop = True  # сигнал пришёл во время первой джобы
                return type("O", (), {"name": job, "status": "ok"})()

        jobs = [L.Job(name=n, pipeline="netcheck", trigger_spec={"interval": "1m"}) for n in ("a", "b")]
        sched = L.Scheduler(jobs, Runner(), log=type("Lg", (), {"info": lambda *a: None, "warn": lambda *a: None})())
        sched.tick(0.0)
        self.assertEqual(ran, ["a"])


class TestDailyCatchUp(unittest.TestCase):
    """O3: daily-слот прошёл, пока демон стоял, — после старта джоба догоняется (не позже 6 ч от слота)."""

    def _sched(self, last_started):
        import datetime
        from orchestrator.runtime import loop as L

        class Led:
            def _q(self, sql, args):
                return [{"t": last_started}]

        runner = type("R", (), {"ledger": Led()})()
        jobs = [L.Job(name="digest", pipeline="digest", trigger_spec={"daily": "09:00"})]
        log = type("Lg", (), {"info": lambda *a: None, "warn": lambda *a: None})()
        day = datetime.date(2026, 11, 5)
        at = lambda h: datetime.datetime.combine(day, datetime.time(h, 0)).timestamp()  # noqa: E731
        return L.Scheduler(jobs, runner, log=log), at

    def test_missed_slot_runs_now(self):
        sched, at = self._sched(last_started=None)
        self.assertEqual([j.name for j in sched.due(at(11))], ["digest"])

    def test_already_ran_today(self):
        sched, at = self._sched(last_started=None)
        sched, at = self._sched(last_started=at(9) + 60)
        self.assertEqual(sched.due(at(11)), [])

    def test_too_late_to_catch_up(self):
        sched, at = self._sched(last_started=None)
        self.assertEqual(sched.due(at(16)), [])  # 7 ч после слота — ждём завтрашнего


class TestPause(unittest.TestCase):
    """var/PAUSE: новые джобы не начинаются, контейнер живёт; файл убран — снова по расписанию."""

    def test_pause_file(self):
        import os
        from orchestrator.runtime import loop as L

        d = tempfile.mkdtemp()
        led = type("Led", (), {"path": os.path.join(d, "ledger.sqlite3"), "_q": lambda self, *a: [{"t": None}]})()
        runner = type("R", (), {"ledger": led})()
        jobs = [L.Job(name="a", pipeline="netcheck", trigger_spec={"interval": "1m"})]
        sched = L.Scheduler(jobs, runner, log=type("Lg", (), {"info": lambda *a: None, "warn": lambda *a: None})())
        open(os.path.join(d, "PAUSE"), "w").close()
        self.assertEqual(sched.due(0.0), [])
        os.remove(os.path.join(d, "PAUSE"))
        self.assertEqual([j.name for j in sched.due(0.0)], ["a"])
