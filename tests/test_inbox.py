"""inbox: общее ядро адаптеров (запрос, сессия, вердикты, дедуп, лимиты)."""

import unittest
from types import SimpleNamespace

from orchestrator.agents.inbox import core
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings


def _ctx(settings=None, dry=False):
    return Context(Settings(settings or {}), SimpleNamespace(), Ledger(), Logger(quiet=True), dry_run=dry)


class TestInboxCore(unittest.TestCase):
    def test_session_for(self):
        # тикет → сессия задачи (Jira, мой MR); ключи — прежние, они уже в ledger
        self.assertEqual(core.session_for("ADAS-1", None, "t"), ("opencode.session.ADAS-1", True))
        mine = {"id": "g/p!1", "mine": True}
        self.assertEqual(core.session_for("ADAS-1", mine, "t"), ("opencode.session.ADAS-1", True))
        # чужой MR / нет тикета → сессия треда, которую строит адаптер
        self.assertEqual(core.session_for("ADAS-1", {"id": "x", "mine": False}, "t"), ("t", False))
        self.assertEqual(
            core.session_for("", None, "opencode.session.thread-p1"), ("opencode.session.thread-p1", False)
        )

    def test_by_n(self):
        data = {"items": [{"n": "#2", "v": "a"}, {"n": "x"}, {"n": 1, "v": "b"}]}
        self.assertEqual(core.by_n(data), {2: {"n": "#2", "v": "a"}, 1: {"n": 1, "v": "b"}})
        self.assertEqual(core.by_n(data, lambda it: it.get("v")), {2: "a", 1: "b"})
        self.assertEqual(core.by_n(None), {})

    def test_mark_dry_and_seen(self):
        ctx = _ctx(dry=True)
        core.mark(ctx, "jc_seen", "5")
        self.assertFalse(core.seen(ctx, "jc_seen", "5"))  # dry не мутирует дедуп
        ctx = _ctx()
        core.mark(ctx, "jc_seen", "5", "")
        self.assertTrue(core.seen(ctx, "jc_seen", "5"))
        self.assertFalse(core.seen(ctx, "jc_seen", ""))

    def test_limit(self):
        self.assertEqual(core.limit(_ctx(), "jira_comments", "max_works", 3), 3)
        self.assertEqual(core.limit(_ctx({"inbox": {"max_works": 1}}), "jira_comments", "max_works", 3), 1)
        both = {"inbox": {"max_works": 1}, "jira_comments": {"max_works": 2}}
        self.assertEqual(core.limit(_ctx(both), "jira_comments", "max_works", 3), 2)

    def test_to_human(self):
        got = []
        ctx = SimpleNamespace(report=lambda target, text, once=None: got.append((target["id"], text, once)))
        core.to_human(ctx, {"id": "ADAS-1"}, "[коммент](u)", "решай", once="jc:5")
        self.assertEqual(got, [("ADAS-1", "❗ к тебе: [коммент](u) — решай", "jc:5")])

    def test_registry_names_kept(self):
        from orchestrator.core import registry

        registry.load_all()
        for name in ("gitlab_comments", "jira_comments", "gitlab_chat"):
            self.assertIn(name, registry.list_pipelines())


class TestGitlabChatAdapter(unittest.TestCase):
    """«@qwen» в тредах MR опрашивает адаптер GitLab; дедуп glc — прежний ключ mr#тред#последняя нота."""

    def _ctx(self, threads, dry=False):
        import os
        import tempfile

        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "traces"))
        replies = []
        gl = SimpleNamespace(
            qwen_threads=lambda trigger, limit: threads,
            AGENT_MARK="<!-- a -->",
            reply_thread=lambda mr, tid, text, role: replies.append((mr, tid, role)),
        )
        oc = SimpleNamespace(run=lambda prompt, **kw: ("ответ", "ses_g"))
        ctx = Context(
            Settings({"workspace": tmp}),
            SimpleNamespace(gitlab=gl, opencode=oc),
            Ledger(os.path.join(tmp, "l.sqlite3")),
            Logger(quiet=True),
            dry_run=dry,
            run_id="r1",
        )
        return ctx, replies

    def test_old_glc_marks_respected_and_new_answered(self):
        from unittest import mock

        from orchestrator.agents.inbox import gitlab as G
        from orchestrator.agents.inbox import gitlab_chat as GC

        mr = {"id": "g/p!7", "project": "g/p", "branch": "f", "mine": False, "title": "x"}
        old = {"mr": mr, "id": "t1", "last_note_id": "n1", "text": "@qwen старое"}
        new = {"mr": mr, "id": "t2", "last_note_id": "n5", "text": "@qwen новое"}
        ctx, replies = self._ctx([old, new])
        ctx.ledger.mark("glc", "g/p!7#t1#n1")  # отвечено до переезда
        fresh = G.chat_poll(ctx, None)
        self.assertEqual([t["id"] for t in fresh], ["t2"])
        with mock.patch.object(GC, "ensure_repo", return_value=""), mock.patch.object(GC, "repo_lock"):
            G.chat_one(ctx, fresh[0])
        self.assertEqual(replies, [("g/p!7", "t2", "chat")])
        self.assertTrue(ctx.ledger.done("glc", "g/p!7#t2#n5"))
        self.assertEqual(ctx.ledger.get_state("opencode.session.glthread-g-p-7-t2"), "ses_g")

    def test_background_watch_returns_to_thread(self):
        """Ответ «стенд собирается» → слежение; упал — ответ в тред без модели; готов — продолжение хода (24.11)."""
        from unittest import mock

        from orchestrator.agents.inbox import gitlab as G
        from orchestrator.agents.inbox import gitlab_chat as GC
        from orchestrator.services.replay import tool as R

        mr = {"id": "g/p!7", "project": "g/p", "branch": "f", "mine": False, "title": "x"}
        cmd = {"mr": mr, "id": "t2", "last_note_id": "n5", "text": "@qwen сделай A/B тест"}
        ctx, replies = self._ctx([cmd])
        state = {"s-0123456789": ("running", ""), "ab-89abcdef": ("running", "")}
        answers = iter(["стенд s-0123456789 собирается\nпинговни меня через 15 минут", "A/B ab-89abcdef запущен"])
        prompts_seen = []

        def run(prompt, **kw):
            prompts_seen.append(prompt)
            return next(answers), "ses_g"

        ctx.services.opencode = SimpleNamespace(run=run)
        texts = []
        ctx.services.gitlab.reply_thread = lambda mr_id, tid, text, role: (
            replies.append((mr_id, tid, role)),
            texts.append(text),
        )
        ctx.services.gitlab.get_mr = lambda mr_id: {"sha": "5dca2b53a15d00", "state": "opened"}
        with (
            mock.patch.object(R, "bg_state", side_effect=lambda i: state[i]),
            mock.patch.object(GC, "ensure_repo", return_value=""),
            mock.patch.object(GC, "repo_lock"),
        ):
            G.chat_one(ctx, G.chat_poll(ctx, None)[0])
            self.assertIn("вернусь в этот тред сам", texts[-1])
            self.assertNotIn("пинговни", texts[-1])
            self.assertEqual(G.chat_poll(ctx, None), [])  # ещё собирается — молчим
            state["s-0123456789"] = ("ready", "стенд s-0123456789 собран")
            cont = G.chat_poll(ctx, None)
            self.assertEqual([c["last_note_id"][:3] for c in cont], ["bg-"])
            self.assertIn("сделай A/B тест", cont[0]["text"])
            self.assertIn("5dca2b53a1", cont[0]["text"])  # факты GitLab, не клон агента
            self.assertIn("повторно не запускай", cont[0]["text"])
            self.assertEqual(G.chat_poll(ctx, None)[0]["last_note_id"], cont[0]["last_note_id"])  # не потеряно
            n = len(replies)
            G.chat_one(ctx, cont[0])  # продолжение запускает A/B — следим за ним, в тред не пишем (спам)
            self.assertEqual(len(replies), n)
            self.assertEqual(G.chat_poll(ctx, None), [])
            state["ab-89abcdef"] = ("failed", "❗ A/B упал: BagError: нет бэга")
            n = len(replies)
            self.assertEqual(G.chat_poll(ctx, None), [])
            self.assertEqual(len(replies), n + 1)  # упало — ответ в тред без хода модели
            self.assertIn("нет бэга", texts[-1])
            self.assertEqual(len(prompts_seen), 2)
            self.assertEqual(ctx.ledger.states("bgwatch."), {})


if __name__ == "__main__":
    unittest.main()
