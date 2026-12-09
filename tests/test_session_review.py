"""Ревью сессии: дайджест хронологии для ревьюера и разбор его замечаний (21.11 ADAS-55323)."""

import json
import os
import tempfile
import unittest
import unittest.mock
from types import SimpleNamespace

from orchestrator.agents.infra import session_review as R
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services.engines.base import EngineBase


def _tool(name, inp, out="", err=None):
    st = {"input": inp, "content": [{"type": "text", "text": out}], "status": "error" if err else "completed"}
    if err:
        st["error"] = {"type": "permission.rejected", "message": err}
    return {"type": "tool", "name": name, "state": st}


EXPORT = {
    "messages": [
        {
            "type": "user",
            "time": {"created": 1795212921000},
            "text": "Задание\n# ОТКРЫТЫЕ MR (мои)\n" + "x" * 7000 + "\n# Паспорт ноды gnss\n" + "p" * 900,
        },
        {
            "type": "assistant",
            "agent": "orc-reader",
            "tokens": {"input": 5000, "cache": {"read": 6000}},
            "content": [
                _tool("skill", {"id": "appware-migration"}, "s" * 49000),
                _tool("shell", {"command": "git show x > /tmp/f"}, err="Permission denied: shell"),
            ],
        },
        {
            "type": "assistant",
            "agent": "orc-reader",
            "tokens": {"input": 100, "cache": {"read": 20000}},
            "content": [
                _tool("read", {"filePath": "/workspace/atom/a.cpp"}, "r" * 100),
                _tool("read", {"filePath": "/workspace/atom/a.cpp"}, "r" * 100),
                {"type": "text", "text": '{"steps": []}'},
            ],
        },
        {"type": "compaction"},
    ]
}


class Eng(EngineBase):
    name = "opencode"

    def ask_json(self, prompt, timeout=None):
        self.prompt = prompt
        return {
            "summary": "s",
            "outcome": "partial",
            "findings": [
                {
                    "category": "input",
                    "severity": "major",
                    "at": "ход 1",
                    "evidence": "ОТКРЫТЫЕ MR 7 тыс.",
                    "cost": "контекст",
                    "fix": "фильтр по репам",
                    "where": "agents/task.py",
                },
                {"category": "tools", "severity": "minor", "at": "ход 1 / шаг 1"},
            ],
        }  # без evidence — отброшено


class TestSessionReview(unittest.TestCase):
    def test_digest_shows_blocks_errors_repeats_and_compaction(self):
        d = R.digest(EXPORT, ["21.11 02:23 task.human ADAS-55323 сборка красная"])
        self.assertIn("пик контекста 20100 токенов", d)
        self.assertIn("«# ОТКРЫТЫЕ MR (мои)»", d)
        self.assertIn("skill appware-migration → 49000 зн. [ОГРОМНЫЙ ответ]", d)
        self.assertIn("ОШИБКА permission.rejected", d)
        self.assertIn("повтор ×2", d)
        self.assertIn("СЖАТИЕ КОНТЕКСТА", d)
        self.assertIn("ЧТО ПОТОМ СДЕЛАЛ ОРКЕСТРАТОР", d)

    def test_digest_read_offset_is_continuation_not_repeat(self):
        """26.11: read без offset в дайджесте — дочитывание после обрезки выглядело «повтор ×2»."""
        ex = {
            "messages": [
                {"type": "user", "text": "задание"},
                {
                    "type": "assistant",
                    "content": [
                        _tool("read", {"path": "/w/a.cpp"}, "1: x\n… [обрезано: показано 12000 из 25428 знаков]"),
                        _tool("read", {"path": "/w/a.cpp", "offset": 346}, "346: y"),
                    ],
                },
            ]
        }
        d = R.digest(ex)
        self.assertIn("read /w/a.cpp offset=346", d)
        self.assertIn("обрезан", d)
        self.assertNotIn("повтор ×", d)

    def test_events_include_rows_of_the_sessions_mr(self):
        """26.11 ADAS-55526: git.push записан целью-MR без ключа задачи — ревьюер решил, что пуша не было."""
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.db"))
        ctx = SimpleNamespace(ledger=led, settings={}, log=SimpleNamespace(_fh=None))
        led.audit("act.work", "ADAS-55526", detail="#1 done (MR !430)")
        led.audit("gitlab_comments.session", "adas/software/navigation/navigation!430", detail="ses_abc")
        led.audit("git.push", "adas/software/navigation/navigation!430", detail="aw/typed-publishers-dev")
        led.audit("gitlab_chat.reply", "adas/software/navigation/navigation!430#c67", detail="Сделал")
        led.audit("git.push", "adas/software/navigation/navigation!43", detail="чужой MR")
        ev = "\n".join(R.events(ctx, "ADAS-55526", 0, sid="ses_abc"))
        self.assertIn("git.push adas/software/navigation/navigation!430", ev)
        self.assertIn("gitlab_chat.reply", ev)
        self.assertNotIn("чужой MR", ev)

    def test_events_include_build_gate_from_log(self):
        """26.11 ADAS-55526: build-gate жил только в логе — ревьюер решил, что пуш был без сборки."""
        tmp = tempfile.mkdtemp()
        led = Ledger(os.path.join(tmp, "l.db"))
        log = os.path.join(tmp, "orchestrator.log")
        with open(log, "w") as f:
            f.write(
                "2026-11-26 02:02:06 [info] [job:fix-pipeline] build-gate adas/software/navigation/navigation: сборка…\n"
                "2026-11-26 02:03:37 [info] [job:fix-pipeline] build-gate adas/software/navigation/navigation: КРАСНЫЙ — x\n"
                "2026-11-26 02:08:00 [info] [job:fix-pipeline] build-gate adas/software/navigation/navigation: зелёный\n"
                "2026-11-26 02:08:30 [info] [job:fix-pipeline] build-gate adas/other/repo: зелёный\n"
            )
        ctx = SimpleNamespace(ledger=led, settings={}, log=SimpleNamespace(_fh=SimpleNamespace(name=log)))
        led.audit("gitlab_comments.session", "adas/software/navigation/navigation!430", detail="ses_abc")
        led.audit("git.push", "adas/software/navigation/navigation!430", detail="aw/typed-publishers-dev")
        import datetime as dt

        since = dt.datetime(2026, 11, 26, 2, 0).timestamp()
        ev = R.events(ctx, "ADAS-55526", since, sid="ses_abc", until=R.time.time() + 60)
        gates = [e for e in ev if "build-gate" in e]
        self.assertEqual(len(gates), 3)  # чужая репа не попала
        self.assertIn("зелёный", gates[-1])

    def test_task_push_without_mr_id_still_finds_gate(self):
        """28.11 (ревью ADAS-53850 26.11): push задачи — в audit путём репы и веткой, без «!N»; гейт был, но ревьюер
        его не видел и написал «push без build-gate»."""
        tmp = tempfile.mkdtemp()
        led = Ledger(os.path.join(tmp, "l.db"))
        log = os.path.join(tmp, "orchestrator.log")
        with open(log, "w") as f:
            f.write("2026-11-26 13:04:55 [info] [job:work] build-gate adas/software/navigation/navigation: зелёный\n")
        ctx = SimpleNamespace(ledger=led, settings={}, log=SimpleNamespace(_fh=SimpleNamespace(name=log)))
        led.audit("git.push", "adas/software/navigation/navigation", detail="orc/ADAS-53850 → deaa5f0f")
        import datetime as dt

        since = dt.datetime(2026, 11, 26, 13, 0).timestamp()
        ev = R.events(ctx, "ADAS-53850", since, until=R.time.time() + 60)
        self.assertTrue(any("build-gate adas/software/navigation/navigation зелёный" in e for e in ev))

    def test_review_runs_engine_saves_and_reports(self):
        tmp = tempfile.mkdtemp()
        led = Ledger(os.path.join(tmp, "l.db"))
        eng = Eng()
        ctx = Context(Settings({}), SimpleNamespace(engine=eng), led, Logger(quiet=True), dry_run=False, run_id="r")
        reports = []
        ctx.report = lambda t, text, once="": reports.append(text)
        led.set_state("audit.session.ses_x", json.dumps({"total": 900_000, "name": "ADAS-55323", "findings": ["…"]}))
        R.REPORTS = tmp
        items = R.select(ctx, None)
        self.assertEqual([i["sid"] for i in items], ["ses_x"])
        with unittest.mock.patch.object(R.audit, "_export", return_value=EXPORT):
            out = R.one(ctx, items[0])
        self.assertEqual(out["findings"], 1)
        self.assertIn("# ОТКРЫТЫЕ MR", eng.prompt)
        saved = json.loads(led.get_state("review.session.ses_x"))
        self.assertTrue(os.path.isfile(saved["path"]))
        self.assertEqual(out["once"].split(":")[0], "session_review")
        self.assertIn("ADAS-55323", R._detail({**out, "path": saved["path"]}) + out["name"])
        self.assertEqual(R.select(ctx, None), [])  # не выросла — повторно не ревьюим
        self.assertIn("agents/task.py — 1", R.summary(ctx, 7))


if __name__ == "__main__":
    unittest.main()
