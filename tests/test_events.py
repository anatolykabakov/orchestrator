"""События по работе: watch (снимок MR/тикетов → события), dispatch → обработчики, журнал карточки, дедуп."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.events import watch as W
from orchestrator.core import events
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services import units


def _mr(sha="a1", pipe="running", merge="checking"):
    return {
        "id": "g/lmb!182",
        "project": "g/lmb",
        "branch": "fix/ADAS-7-x",
        "title": "ADAS-7: полоса",
        "mine": True,
        "sha": sha,
        "pipeline": {"status": pipe},
        "merge_status": merge,
        "web_url": "https://gl/182",
    }


class TestEvents(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.mrs = [_mr()]
        self.tickets = [
            {"key": "ADAS-7", "summary": "полоса", "status": "В работе", "status_category": "indeterminate"}
        ]
        self.states = {"g/lmb!182": "opened"}
        gl = SimpleNamespace(open_mrs=lambda: self.mrs, mr_state=lambda p, i: {"state": self.states[f"{p}!{i}"]})
        jira = SimpleNamespace(
            search=lambda jql, limit=50: [t for t in self.tickets if "key =" not in jql or t["key"] in jql]
        )
        self.ctx = Context(
            Settings({}),
            SimpleNamespace(gitlab=gl, jira=jira),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )

    def kinds(self):
        return [e["kind"] for e in self.led.events_for("ADAS-7")]

    def test_first_snapshot_silent_then_changes(self):
        self.assertEqual(W.poll(self.ctx, None)["events"], 0)  # после перезапуска — не лавина «новых»
        self.mrs = [_mr(sha="b2", pipe="failed", merge="ci_must_pass")]
        self.tickets[0]["status"] = "In Review"
        self.assertEqual(W.poll(self.ctx, None)["events"], 4)
        self.assertEqual(sorted(self.kinds()), ["mr.head", "mr.merge_status", "mr.pipeline", "ticket.status"])
        self.assertEqual(W.poll(self.ctx, None)["events"], 0)  # без изменений — тишина
        ev = units.events(self.led, "ADAS-7", 10)
        self.assertIn("lmb!182: CI running → failed", [e["text"] for e in ev])
        self.assertIn("статус В работе → In Review", [e["text"] for e in ev])

    def test_merged_and_ticket_gone(self):
        W.poll(self.ctx, None)
        self.mrs, self.states["g/lmb!182"] = [], "merged"
        self.tickets = [{"key": "ADAS-8", "summary": "другая", "status": "Backlog", "status_category": "new"}]
        W.poll(self.ctx, None)
        self.assertEqual(sorted(self.kinds()), ["mr.merged", "ticket.gone"])

    def test_merged_survives_emit_failure(self):
        """Сбой записи события «влит» — снимок не снят, следующий опрос событие повторит (ревью 09.12)."""
        W.poll(self.ctx, None)
        self.mrs, self.states["g/lmb!182"] = [], "merged"
        with mock.patch.object(W.events, "emit", side_effect=RuntimeError("database is locked")):
            with self.assertRaises(RuntimeError):
                W.poll(self.ctx, None)
        self.assertTrue(self.led.get_state("watch.mr.g/lmb!182"))
        W.poll(self.ctx, None)
        self.assertIn("mr.merged", self.kinds())
        self.assertFalse(self.led.get_state("watch.mr.g/lmb!182"))

    def test_transient_empty_snapshot_keeps_baseline(self):
        """Сбой опроса (пустой список MR / тикетов) не сбрасывает базу и не даёт ложных «ушло»."""
        W.poll(self.ctx, None)
        self.mrs, self.tickets = [], []  # MR открыт, просто не пришёл
        self.assertEqual(W.poll(self.ctx, None)["events"], 0)
        self.assertTrue(self.led.get_state("watch.mr.g/lmb!182"))
        self.assertTrue(self.led.get_state("watch.ticket.ADAS-7"))
        self.mrs = [_mr(sha="c3")]
        self.tickets = [
            {"key": "ADAS-7", "summary": "полоса", "status": "В работе", "status_category": "indeterminate"}
        ]
        W.poll(self.ctx, None)
        self.assertIn("mr.head", self.kinds())  # изменение после сбоя — событие

    def test_repeated_transition_is_new_event(self):
        W.poll(self.ctx, None)
        for st in ("In Review", "В работе", "In Review"):
            self.tickets[0]["status"] = st
            W.poll(self.ctx, None)
        self.assertEqual(self.kinds().count("ticket.status"), 3)

    def test_dispatch_handlers(self):
        W.poll(self.ctx, None)
        self.mrs = [_mr(sha="b2")]
        self.tickets[0]["status"] = "In Review"
        W.poll(self.ctx, None)
        with (
            mock.patch("orchestrator.agents.ci.scenarios.check", return_value={"rollbacks": 1}) as chk,
            mock.patch("orchestrator.agents.tickets.close_plan.one", return_value={"steps": [1, 2]}) as one,
        ):
            out = events.dispatch(self.ctx)
        chk.assert_called_once()
        self.assertEqual(chk.call_args[0][1]["sha"], "b2")
        one.assert_called_once()
        notes = {e["kind"]: e["notes"] for e in out}
        self.assertEqual(notes["mr.head"], ["handlers.pins_on_head: откатов пина 1"])
        self.assertEqual(notes["ticket.status"], ["handlers.refresh_close: шагов до закрытия 2"])
        self.assertEqual(self.led.events_pending(), [])  # обработаны

    def test_network_failure_retried_not_marked(self):
        """27.11 (ревью): обработчик упал по сети — событие не помечено, повтор следующим тиком; не сеть — помечено."""
        import urllib.error

        W.poll(self.ctx, None)
        self.mrs = [_mr(sha="b2")]
        W.poll(self.ctx, None)
        with mock.patch("orchestrator.agents.ci.scenarios.check", side_effect=urllib.error.URLError("timed out")):
            events.dispatch(self.ctx)
        self.assertEqual([e["kind"] for e in self.led.events_pending()], ["mr.head"])
        with mock.patch("orchestrator.agents.ci.scenarios.check", side_effect=ValueError("bug")):
            events.dispatch(self.ctx)
        self.assertEqual(self.led.events_pending(), [])

    def test_merged_resumes_waiting_task(self):
        from orchestrator.agents.task import wait as TW

        self.ledger_wait = TW.remember(self.ctx, "ADAS-5", "ждём мержа g/lmb!182")  # пока открыт — ждём
        self.ctx.services.gitlab.mr_state = lambda p, i: {"state": "merged"}
        W.poll(self.ctx, None)
        self.mrs = []
        W.poll(self.ctx, None)
        with mock.patch("orchestrator.agents.tickets.close_plan.one", return_value={"steps": []}):
            events.dispatch(self.ctx)
        self.assertEqual([w["kind"] for w in self.led.work_items("queued")], [TW.RESUME_KIND])

    def test_handler_failure_isolated(self):
        calls = []
        events.on("x.test")(lambda ctx, ev: (_ for _ in ()).throw(RuntimeError("boom")))
        events.on("x.test")(lambda ctx, ev: calls.append(ev["unit"]) or "ok")
        events.emit(self.ctx, "t", "ADAS-1", "x.test", "x:1", text="тест")
        self.assertIsNone(events.emit(self.ctx, "t", "ADAS-1", "x.test", "x:1"))  # дедуп
        out = events.dispatch(self.ctx)
        self.assertEqual(calls, ["ADAS-1"])
        self.assertIn("RuntimeError: boom", out[0]["notes"][0])
        self.assertEqual(json.loads(json.dumps(units.events(self.led, "ADAS-1")))[-1]["text"], "тест")


if __name__ == "__main__":
    unittest.main()


class TestJobsRegistered(unittest.TestCase):
    def test_every_job_pipeline_is_registered(self):
        """Пайплайн каждой джобы из config/jobs.yaml есть в реестре (prereqs не попал в импорт пакета — джоба падала)."""
        from orchestrator import agents  # noqa: F401 — регистрация
        from orchestrator.core import registry
        from orchestrator.core.settings import parse_yaml

        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "jobs.yaml")
        with open(path, encoding="utf-8") as f:
            jobs = parse_yaml(f.read()).get("jobs") or {}
        registry.load_all() if hasattr(registry, "load_all") else None
        missing = [
            j["pipeline"]
            for j in jobs.values()
            if isinstance(j, dict) and j.get("pipeline") and j["pipeline"] not in registry.list_pipelines()
        ]
        self.assertEqual(missing, [])
