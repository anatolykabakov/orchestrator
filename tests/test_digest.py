import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.reports.digest import (
    collect_events,
    classify_mr,
    extract_key,
    narrate,
    parse_status,
    render,
    thread_split,
    threads_line,
    urgency,
)
from orchestrator.bootstrap import build_environment
from orchestrator.core import registry
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.runtime import Runner
from orchestrator.core.services.engines.base import EngineBase


def _sig(**kw):
    base = dict(
        draft=False,
        ci="success",
        unresolved=0,
        last_by_me=False,
        approved=0,
        approvals_required=1,
        reviewers=1,
        has_conflicts=False,
        updated_days=1,
    )
    base.update(kw)
    return base


class TestClassify(unittest.TestCase):
    def test_draft(self):
        self.assertEqual(classify_mr(_sig(draft=True)), "draft")

    def test_red_ci_or_conflict_is_waiting_author(self):
        self.assertEqual(classify_mr(_sig(ci="failed")), "waiting_author")
        self.assertEqual(classify_mr(_sig(has_conflicts=True)), "waiting_author")

    def test_unresolved_ball_in_court(self):
        self.assertEqual(classify_mr(_sig(unresolved=1, last_by_me=False)), "waiting_author")
        self.assertEqual(classify_mr(_sig(unresolved=1, last_by_me=True)), "waiting_rereview")

    def test_stuck_no_reviewer_no_approvals(self):
        self.assertEqual(classify_mr(_sig(reviewers=0, approved=0, updated_days=4)), "stuck")

    def test_ready_when_approved_and_green(self):
        self.assertEqual(classify_mr(_sig(approved=1, approvals_required=1, ci="success")), "ready")

    def test_waiting_review_default(self):
        self.assertEqual(classify_mr(_sig(reviewers=1, approved=0, updated_days=1)), "waiting_review")
        self.assertEqual(classify_mr(_sig(reviewers=0, approved=0, updated_days=0)), "stuck")  # без ревьюера — мой ход

    def test_stale(self):
        self.assertEqual(classify_mr(_sig(reviewers=1, approved=0, updated_days=30)), "stale")


class TestLink(unittest.TestCase):
    def test_extract_key(self):
        self.assertEqual(extract_key("ADAS-52486: foo"), "ADAS-52486")
        self.assertEqual(extract_key("no key", "feature/ADAS-99/x"), "ADAS-99")
        self.assertEqual(extract_key("nothing"), "")

    def test_urgency_order(self):
        self.assertLess(urgency("waiting_author"), urgency("waiting_review"))
        self.assertLess(urgency("waiting_review"), urgency("draft"))


class TestDigestPipeline(unittest.TestCase):
    def test_renders_on_fakes(self):
        env = build_environment(tempfile.mkdtemp(prefix="dig_"), quiet=True)
        out = Runner(env.ctx_factory, env.ledger).run(registry.resolve("digest"), dry_run=True)
        self.assertEqual(out.status, "ok")
        self.assertIn("СТАТУС", out.value["digest"])
        self.assertIn("counts", out.value)


class TestDigestDegraded(unittest.TestCase):
    """27–30.11: таймаут Jira / 401 GitLab ронял весь дайджест (за 14 дней дошёл 8 раз) — теперь выходит с пометкой."""

    def run_digest(self, env):
        out = Runner(env.ctx_factory, env.ledger).run(registry.resolve("digest"), dry_run=True)
        self.assertEqual(out.status, "ok", out.detail)
        return out.value["digest"]

    def env(self):
        return build_environment(tempfile.mkdtemp(prefix="dig_"), quiet=True)

    @staticmethod
    def boom(*a, **k):
        raise TimeoutError("<urlopen error timed out>")

    def test_jira_down_uses_ticket_cache(self):
        import json
        import time as _t

        env = self.env()
        at = _t.time() - 3600
        cache = {"at": at, "tickets": [{"id": "ADAS-7", "title": "из кэша", "status": "In Progress", "messages": []}]}
        env.ledger.set_state("my_tickets", json.dumps(cache))
        env.settings._data.setdefault("jira_close", {})["tickets_cache_s"] = 0  # кэш «протух» — идём в Jira
        env.services.jira.poll = self.boom
        text = self.run_digest(env)
        self.assertIn(
            f"⚠ Jira недоступна (таймаут) — задачи из кэша от {_t.strftime('%d.%m %H:%M', _t.localtime(at))}", text
        )
        self.assertIn("ADAS-7", text)

    def test_jira_down_without_cache(self):
        env = self.env()
        env.services.jira.poll = self.boom
        self.assertIn("⚠ Jira недоступна (таймаут) — задачи не показаны", self.run_digest(env))

    def test_gitlab_401_digest_without_mrs(self):
        import urllib.error

        def unauthorized(*a, **k):
            raise urllib.error.HTTPError("https://gl/api/v4/merge_requests", 401, "Unauthorized", {}, None)

        env = self.env()
        env.services.gitlab.open_mrs = unauthorized
        self.assertIn("⚠ GitLab недоступен (HTTP 401) — MR не показаны", self.run_digest(env))

    def test_healthy_digest_has_no_warning(self):
        self.assertNotIn("⚠ Jira", self.run_digest(self.env()))

    def test_jira_hygiene_section_reads_ticket_cache(self):
        # было `_ctx.ledger` — NameError глотал except, раздел не выходил ни разу (лог: «гигиена Jira не собралась»)
        import json

        env = self.env()
        tk = {"id": "ADAS-8", "title": "t", "status": "Backlog", "messages": [{"text": "описание задачи " * 5}]}
        env.ledger.set_state("my_tickets", json.dumps({"at": 0, "tickets": [tk]}))
        from unittest import mock

        with mock.patch(
            "orchestrator.core.services.facts.jira_hygiene", return_value=["  ADAS-8 в «Backlog» — проверка"]
        ):
            self.assertIn("🗂 JIRA НЕ ПО ФАКТУ\n  ADAS-8 в «Backlog» — проверка", self.run_digest(env))


class TestThreads(unittest.TestCase):
    def test_split_by_last_author(self):
        threads = [
            {"author": "nik", "last_author": "me", "resolvable": True},
            {"author": "nik", "last_author": "me", "resolvable": True},
            {"author": "dan", "last_author": "me", "resolvable": True},
            {"author": "pav", "last_author": "pav", "resolvable": True},
            {"author": "x", "last_author": "x", "resolvable": True, "resolved": True},
            {"author": "y", "last_author": "y", "resolvable": False},
        ]
        sp = thread_split(threads, "me")
        self.assertEqual(sp, {"wait_me": 1, "wait_rev": {"nik": 2, "dan": 1}})
        self.assertEqual(threads_line(sp), "1 ждут тебя · 3 ждут ревьюера (nik 2, dan 1)")

    def test_parse_status_block(self):
        text = "думаю…\n=== status ===\n- Ждём Никиту.\n\nСпорное: тред про сброс.\n=== x ==="
        self.assertEqual(parse_status(text), "Ждём Никиту.\nСпорное: тред про сброс.")
        self.assertEqual(parse_status("без блока"), "")


class StatusOpencode(EngineBase):
    """Сессия ADAS-1 тёплая; статус-ход отвечает блоком; батч — строкой `N) …`."""

    def __init__(self, status="=== status ===\nЖдём Никиту (2).\nСпорное: тред про сброс."):
        self.status, self.runs, self.asks, self.deleted = status, [], [], []

    def run(self, prompt, *, cwd, agent=None, resume="", fork=False, **_):
        self.runs.append({"prompt": prompt, "agent": agent, "resume": resume, "fork": fork})
        return self.status, ("ses_fork" if fork else resume or "ses_new")

    def delete_session(self, sid, cwd):
        self.deleted.append(sid)

    def ask(self, prompt, **_):
        self.asks.append(prompt)
        return "1) батч-строка"

    def session_exists(self, sid, cwd):
        return sid == "ses_task"

    def dump_session(self, *a):
        return ""


class TestSessionNarrate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="dig_s_")
        os.makedirs(os.path.join(tmp, "var"))
        self.ledger = Ledger(os.path.join(tmp, "var", "ledger.sqlite3"))
        self.ledger.set_state("opencode.session.ADAS-1", "ses_task")
        self.settings = Settings({"workspace": tmp})
        mr = {"id": "g/lmb!150", "project": "g/lmb", "branch": "fix/ADAS-1", "mine": True}
        self.sig = {
            "id": "g/lmb!150",
            "title": "Draft: ADAS-1: x",
            "bucket": "draft",
            "ci": "none",
            "wait_me": 0,
            "wait_rev": {"nik": 2},
            "mr": mr,
        }

    def ctx(self, oc, **settings):
        st = self.settings if not settings else Settings({**self.settings._data, **settings})
        services = SimpleNamespace(engine=oc, gitlab=None, jira=None, mattermost=None)
        return Context(st, services, self.ledger, Logger(quiet=True), dry_run=True, run_id="r")

    def units(self):
        return [
            {
                "kind": "ticket",
                "key": "ADAS-1",
                "title": "J3",
                "status": "In Progress",
                "mrs": [dict(self.sig)],
                "bucket": "draft",
            },
            {
                "kind": "ticket",
                "key": "ADAS-2",
                "title": "Need info",
                "status": "Need Info",
                "mrs": [],
                "bucket": "no_mr",
            },
        ]

    def test_task_with_mr_gets_status_from_its_session(self):
        oc = StatusOpencode()
        units = narrate(self.ctx(oc), self.units())
        self.assertEqual(len(oc.runs), 1)  # тёплая — только статус-ход, без восстановления
        run = oc.runs[0]
        self.assertEqual((run["resume"], run["agent"], run["fork"]), ("ses_task", "orc-reader", True))
        # форк: сессия задачи не засоряется — ключ не сдвинут, форк удалён
        self.assertEqual(self.ledger.get_state("opencode.session.ADAS-1"), "ses_task")
        self.assertEqual(oc.deleted, ["ses_fork"])
        self.assertIn("2 ждут ревьюера (nik 2)", oc.runs[0]["prompt"])
        self.assertEqual(units[0]["note"], "Ждём Никиту (2).\nСпорное: тред про сброс.")
        self.assertTrue(units[0].get("from_session"))
        # тикет без MR — в батч, MR из сессии в батч не идёт
        self.assertEqual(len(oc.asks), 1)
        self.assertIn("ADAS-2", oc.asks[0])
        self.assertNotIn("g/lmb!150", oc.asks[0])
        text = render(self.ctx(oc), units)["digest"]
        self.assertIn("     → Ждём Никиту (2).\n", text)  # статус — одна строка
        self.assertNotIn("Спорное: тред про сброс.", text)
        self.assertIn("треды: 2 ждут ревьюера (nik 2)", text)

    def test_session_without_status_block_falls_back_to_batch(self):
        oc = StatusOpencode(status="сбой формата")
        units = narrate(self.ctx(oc), self.units())
        self.assertFalse(units[0].get("from_session"))
        self.assertIn("g/lmb!150", oc.asks[0])

    def test_cold_start_budget(self):
        self.ledger.set_state("opencode.session.ADAS-1", "")  # сессии нет
        oc = StatusOpencode()
        narrate(self.ctx(oc, digest={"max_cold_starts": 0}), self.units())
        self.assertEqual(oc.runs, [])  # бюджет 0 — холодных стартов нет, всё в батч


NOW = 1_800_000_000.0
LINK = "https://time.e-kama.com/atom/pl/18ipm3b8cxtps5mneeicbowdp1"


class EvGitlab:
    def me(self):
        return "me"

    def mr_notes(self, mr_id):
        return [
            {
                "author": "nik",
                "at": NOW - 900,
                "agent": False,
                "path": "a.cpp",
                "line": 3,
                "text": "старое",
                "thread": "t",
                "system": False,
                "resolved": False,
            },
            {
                "author": "nik",
                "at": NOW + 10,
                "agent": False,
                "path": "a.cpp",
                "line": 3,
                "text": f"согласен, см. {LINK}",
                "thread": "t",
                "system": False,
                "resolved": False,
            },
            {
                "author": "me",
                "at": NOW + 20,
                "agent": True,
                "path": "",
                "line": 0,
                "text": "Поправил <!-- orc:fix-comments -->",
                "thread": "u",
                "system": False,
                "resolved": False,
            },
        ]


class EvJira:
    def comments_full(self, key):
        return [
            {"author": "GitLab Robot", "at": NOW + 5, "body": "mentioned this issue in commit"},
            {"author": "Иван", "at": NOW + 30, "body": "перенесли на спринт 47"},
        ]


class EvMM:
    def __init__(self):
        self.threads = []

    def search(self, terms):
        return [
            {"post_id": "p1", "author": "dan", "at": NOW + 40, "text": "по ADAS-1 ок"},
            {"post_id": "p0", "author": "x", "at": NOW + 42, "text": "про ADAS-54384 бамп"},
            {
                "post_id": "p2",
                "author": "me",
                "at": NOW + 41,
                "text": "СТАТУС ADAS-1 ADAS-2 ADAS-3",
            },  # сводка — не обсуждение
        ]

    def thread(self, pid):
        self.threads.append(pid)
        return [{"post_id": "p3", "author": "zein", "at": NOW + 50, "text": "делаем в два этапа"}]


class TestEvents(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(":memory:")
        self.ledger.set_state("task.ADAS-1.jira_status", "Open")

    def test_collects_new_events_from_all_sources(self):
        mm = EvMM()
        services = SimpleNamespace(gitlab=EvGitlab(), jira=EvJira(), mattermost=mm)
        ctx = Context(Settings({}), services, self.ledger, Logger(quiet=True), dry_run=False)
        u = {
            "kind": "ticket",
            "key": "ADAS-1",
            "status": "In Progress",
            "mrs": [{"id": "g/lmb!150", "mr": {"description": ""}}],
        }
        ev = collect_events(ctx, u, since=NOW)
        text = "\n".join(ev)
        self.assertNotIn("старое", text)  # до since
        self.assertIn("[GitLab lmb!150 a.cpp:3] nik: согласен", text)
        self.assertIn("агент (от тебя): Поправил", text)
        self.assertNotIn("orc:fix-comments", text)
        self.assertIn("[Jira] Иван: перенесли на спринт 47", text)
        self.assertNotIn("GitLab Robot", text)
        self.assertIn("[Jira] статус: Open → In Progress", text)
        self.assertIn("[MM] dan: по ADAS-1 ок", text)
        self.assertNotIn("СТАТУС ADAS-1", text)
        self.assertNotIn("ADAS-54384", text)  # поиск MM вернул чужой тикет — отброшен
        self.assertEqual(mm.threads, ["18ipm3b8cxtps5mneeicbowdp1"])  # тред по ссылке из MR
        self.assertIn("[MM тред] zein: делаем в два этапа", text)
        self.assertEqual(self.ledger.get_state("task.ADAS-1.jira_status"), "In Progress")

    def test_source_failure_keeps_cursor(self):
        """27.11 (ревью): GitLab 5xx при сборе событий — курсор задачи не двигается, событие покажет следующий дайджест."""
        from orchestrator.agents.reports import digest as D

        gl = EvGitlab()
        gl.mr_notes = lambda mr: (_ for _ in ()).throw(OSError("502"))
        services = SimpleNamespace(gitlab=gl, jira=EvJira(), mattermost=EvMM())
        ctx = Context(Settings({}), services, self.ledger, Logger(quiet=True), dry_run=False)
        u = {
            "kind": "ticket",
            "key": "ADAS-1",
            "status": "In Progress",
            "mrs": [{"id": "g/lmb!150", "mr": {"description": ""}}],
            "events_since": NOW,
        }
        collect_events(ctx, u, since=NOW)
        self.assertTrue(u.get("events_partial"))
        ok = {"kind": "ticket", "key": "ADAS-2", "status": "", "mrs": [], "events_since": NOW}
        D._mark_events(ctx, [u, ok], NOW + 100)
        self.assertEqual(self.ledger.get_state(D._events_key(u), ""), "")
        self.assertEqual(self.ledger.get_state(D._events_key(ok), ""), str(NOW + 100))


class TestMcpTools(unittest.TestCase):
    def test_mr_discussions_groups_threads(self):
        from orchestrator.core.mcp import gitlab as m

        from orchestrator.core.mcp.gitlab_tools import common as GC

        GC._GL = EvGitlab()
        try:
            out = m._mr_discussions({"mr": "g/lmb!150"})
        finally:
            GC._GL = None
        self.assertIn("### тред t a.cpp:3 — открыт", out)
        self.assertIn("nik: согласен", out)
        self.assertIn("агент: Поправил", out)
        self.assertNotIn("orc:fix-comments", out)


class TestNoteLine(unittest.TestCase):
    def test_note_is_one_capped_line(self):
        from orchestrator.agents.reports.digest import NOTE_MAX, _note_lines

        out = _note_lines("слово " * 100 + "\nвторая строка")
        self.assertEqual(len(out), 1)
        self.assertLessEqual(len(out[0]), NOTE_MAX + 8)
        self.assertTrue(out[0].endswith("…"))


class TestDigestFromChat(unittest.TestCase):
    def test_chat_digest_handler_runs(self):
        """«@qwen digest» — обработчик очереди импортирует сбор дайджеста по актуальному имени (ревью 09.12)."""
        from unittest import mock

        from orchestrator.agents.chat import mm_work
        from orchestrator.agents.reports import digest

        to = {"channel": "c", "root": "r"}
        with (
            mock.patch.object(digest, "collect", return_value=[]) as collect,
            mock.patch.object(digest, "narrate", return_value="n"),
            mock.patch.object(digest, "compose", return_value=("текст", None)),
            mock.patch.object(mm_work.status, "finish", return_value=5) as finish,
            mock.patch.object(mm_work.status, "key", return_value="k"),
        ):
            out = mm_work.run_digest(SimpleNamespace(), {"to": to})
        collect.assert_called_once()
        finish.assert_called_once_with(mock.ANY, to, "текст")
        self.assertEqual(out, {"to": "k", "chars": 5})


if __name__ == "__main__":
    unittest.main()


class TestIdle(unittest.TestCase):
    def test_idle_mark(self):
        from orchestrator.agents.reports.digest import _idle_days, _mr_lines
        import time as _t

        old = {"id": "g/p!1", "bucket": "draft", "title": "t", "mr": {"updated_at": "2026-11-01T10:00:00Z"}}
        self.assertGreaterEqual(_idle_days(old, _t.mktime((2026, 11, 10, 10, 0, 0, 0, 0, 0))), 8)
        self.assertIn("дн. без движения", _mr_lines(old, False)[0])
        fresh = {**old, "mr": {"updated_at": _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime())}}
        self.assertNotIn("без движения", _mr_lines(fresh, False)[0])


class TestPipelineState(unittest.TestCase):
    def test_pipeline_line_and_pending(self):
        import json
        import tempfile
        from types import SimpleNamespace
        from orchestrator.agents.reports import digest as Dg
        from orchestrator.core.ledger import Ledger

        tmp = tempfile.mkdtemp()
        led = Ledger(os.path.join(tmp, "ledger.sqlite3"))
        led.set_state("task.ADAS-1.plan", json.dumps({"type": "feature", "steps": [{"repo": "a/x"}, {"repo": "a/y"}]}))
        led.set_state("ticket_mrs.ADAS-1", json.dumps({"at": 0, "mrs": [{"project": "a/x", "state": "merged"}]}))
        led.set_state("task_review.ADAS-1", json.dumps({"done": False, "gaps": [{}], "code_task": True}))
        led.set_state(
            "analysis_review.ADAS-2", json.dumps({"complete": False, "missing": [{}, {}], "contradictions": [{}]})
        )
        led.mark("notify", "jira_close.ask:ADAS-3:sig")
        led.mark("notify", "analysis_review:ADAS-2:sig:ok")
        os.makedirs(os.path.join(tmp, "lessons"))
        open(os.path.join(tmp, "lessons", "ADAS-4.json"), "w").write("[]")
        ctx = SimpleNamespace(ledger=led, settings={})
        self.assertEqual(Dg.pipeline_line(ctx, "ADAS-1").strip(), "⚙ MR смержено 1 из 2; ревью задачи: пробелов 1")
        self.assertIn("противоречий в выводах 1", Dg.pipeline_line(ctx, "ADAS-2"))
        self.assertEqual(Dg.pipeline_line(ctx, "ADAS-9"), "")
        pend = "\n".join(Dg.pending_commands(ctx))
        self.assertIn("`закрой ADAS-3`", pend)
        self.assertIn("`в ревью ADAS-2`", pend)
        self.assertIn("`прими уроки ADAS-4`", pend)
        # закрыл руками — тикета нет среди моих незакрытых (кэш my_tickets): вопросы сняты, уроки остаются
        led.set_state("my_tickets", json.dumps({"at": 0, "tickets": [{"id": "ADAS-1"}]}))
        pend = "\n".join(Dg.pending_commands(ctx))
        self.assertNotIn("ADAS-3", pend)
        self.assertNotIn("ADAS-2", pend)
        self.assertIn("`прими уроки ADAS-4`", pend)


class TestLinksAndChat(unittest.TestCase):
    def test_links(self):
        from orchestrator.agents.reports import digest as Dg

        self.assertRegex(Dg.tlink("ADAS-1"), r"^\[ADAS-1\]\(https?://.+/browse/ADAS-1\)$")
        self.assertEqual(
            Dg.mlink({"id": "a/b/nav!5", "web_url": "https://gl/a/b/nav/-/merge_requests/5"}),
            "[nav!5](https://gl/a/b/nav/-/merge_requests/5)",
        )
        self.assertEqual(Dg.mlink({"id": "a/b/nav!5"}), "nav!5")

    def test_chat_skips_daemon_posts(self):
        from orchestrator.agents.chat import mm as MM
        from orchestrator.core.services.disclosure import mark

        self.assertTrue(MM.from_daemon("**jira-close**\n• ADAS-1 — закрыть? команда боту: `закрой ADAS-1` @qwen"))
        self.assertTrue(MM.from_daemon("СТАТУС · 12 задач/MR"))
        self.assertTrue(MM.from_daemon(mark("Дайджест … @qwen закрой ADAS-52486", "chat", where="mm")))
        self.assertFalse(MM.from_daemon("@qwen digest"))


class TestChatThread(unittest.TestCase):
    def test_thread_block(self):
        from types import SimpleNamespace
        from orchestrator.agents.chat import mm as MM
        from orchestrator.core.settings import Settings
        from orchestrator.core.services.disclosure import mark

        posts = [
            {"post_id": "r", "author": "ivan", "text": "катаем 2.7.0 завтра?"},
            {"post_id": "a", "author": "me", "text": mark("ответ бота", "chat", where="mm")},
            {"post_id": "q", "author": "me", "text": "@qwen что тут решили"},
        ]
        ctx = SimpleNamespace(
            settings=Settings({}),
            services=SimpleNamespace(mattermost=SimpleNamespace(thread=lambda r: posts)),
            log=SimpleNamespace(info=lambda *a: None),
        )
        out = MM.thread_block(ctx, {"post_id": "q", "root_id": "r"})
        self.assertIn("ivan: катаем 2.7.0 завтра?", out)
        self.assertIn("ассистент:", out)
        self.assertNotIn("что тут решили", out)
        self.assertEqual(MM.thread_block(ctx, {"post_id": "r", "root_id": "r"}), "")


class TestJobProblems(unittest.TestCase):
    def test_partial_and_error_listed(self):
        import tempfile
        from types import SimpleNamespace
        from orchestrator.agents.reports import digest as Dg
        from orchestrator.core.ledger import Ledger

        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        for rid, st in (("a", "partial"), ("b", "error"), ("c", "ok")):
            led.start_run(rid, "fix-pipeline", "fix_pipeline", "interval", False)
            led.finish_run(rid, st, f"det-{rid}")
        out = "\n".join(Dg.job_problems(SimpleNamespace(ledger=led)))
        self.assertIn("fix-pipeline: 2 раз(а)", out)
        self.assertNotIn("det-c", out)


class TestModelHealth(unittest.TestCase):
    def test_counts(self):
        import json
        import tempfile
        import time
        from types import SimpleNamespace
        from unittest import mock
        from orchestrator.agents.reports import digest as Dg
        from orchestrator.core.ledger import Ledger

        d = tempfile.mkdtemp()
        log = os.path.join(d, "model_turns.jsonl")
        now = time.time()
        with open(log, "w") as f:
            for r in (
                {"at": now, "dur": 60, "ok": True, "json_ok": True},
                {"at": now, "dur": 2820, "ok": False},
                {"at": now, "dur": 120, "ok": True, "json_ok": False},
                {"at": now - 3 * 86400, "dur": 1, "ok": False},
            ):
                f.write(json.dumps(r) + "\n")
        led = Ledger(os.path.join(d, "l.sqlite3"))
        led.audit("fix_comments.fix", "x", "ok")
        led.audit("fix_comments.human", "x", "ok")
        with mock.patch("orchestrator.core.services.engines.opencode._turns_log", return_value=log):
            out = "\n".join(Dg.model_health(SimpleNamespace(ledger=led)))
        self.assertIn("ходов 3: без итога 1 (33%), JSON не разобран 1 из 2", out)
        self.assertIn("самый долгий 47 мин", out)
        self.assertIn("сделано само 1, отдано тебе 1", out)


class TestNoteClip(unittest.TestCase):
    def test_note_cut_by_sentence(self):
        from orchestrator.agents.reports.digest import NOTE_MAX, _note_lines

        first = (
            "MR не нужен — причина уже исправлена в master (ADAS-50888, ADAS-51479, !149) и ждёт проверки на сборке. "
        )
        line = _note_lines(first + "Но статус держат, потому что фикс не проверен на ездящей сборке: " + "x " * 80)[0]
        self.assertTrue(line.endswith("ждёт проверки на сборке."))
        self.assertLessEqual(len(line.strip()), NOTE_MAX + 2)
