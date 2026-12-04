"""Аудит сессий: счёт контекста по источникам и находки (21.11 ADAS-55323 — 836 тыс. знаков, сжатие)."""

import unittest

from orchestrator.agents.infra import session_audit as A


def _tool(name, inp, out):
    return {"type": "tool", "name": name, "state": {"input": inp, "content": [{"type": "text", "text": out}]}}


EXPORT = {
    "messages": [
        {"type": "user", "text": "план " * 100},
        {"type": "system", "text": "The Code Mode tool catalog has changed." + "x" * 9000},
        {"type": "synthetic", "text": "Instructions from: /a/AGENTS.md\n" + "y" * 5000},
        {"type": "synthetic", "text": "Instructions from: /a/AGENTS.md\n" + "y" * 5000},
        {
            "type": "assistant",
            "content": [
                {"type": "reasoning", "text": "думаю " * 10},
                _tool("skill", {"id": "appware-migration"}, "s" * 49000),
                _tool("read", {"filePath": "/w/a.cpp"}, "r" * 12000),
                _tool("read", {"filePath": "/w/a.cpp"}, "r" * 12000),
                _tool("execute", {"code": "await tools.orcgitlab.git_read({})"}, "g" * 59000),
            ],
        },
        {"type": "compaction"},
    ]
}


class TestSessionAudit(unittest.TestCase):
    def test_measure_and_findings(self):
        m = A.measure(EXPORT)
        self.assertEqual((m["turns"], m["compactions"], m["catalogs"]), (1, 1, 1))
        self.assertEqual(m["by"]["скиллы"], 49000)
        self.assertEqual(m["reread"], {"/w/a.cpp": 12000})
        fs = " | ".join(A.findings(m, {**A.DEFAULTS, "total_chars": 100_000}))
        for want in (
            "больше нормы",
            "сжимался",
            "скилл appware-migration",
            "`git_read`",
            "подставлено 2 раз",
            "повторно читал `a.cpp`",
        ):
            self.assertIn(want, fs)

    def test_previous_turn_reasoning_not_in_window(self):
        """preserve_thinking=false: рассуждения прошлого хода в окне не лежат; в «долго рассуждала» — счёт за всё."""
        ex = {
            "messages": [
                {"type": "user", "text": "a"},
                {"type": "assistant", "content": [{"type": "reasoning", "text": "x" * 5000}]},
                {"type": "user", "text": "b"},
                {"type": "assistant", "content": [{"type": "reasoning", "text": "y" * 1000}]},
            ]
        }
        m = A.measure(ex)
        self.assertEqual(m["by"]["рассуждения модели"], 1000)
        self.assertEqual(m["think_all"], 6000)

    def test_reread_counts_repeated_lines_not_paths(self):
        """26.11: дочитывание после обрезки и разные участки — не «впустую»; те же строки — впустую; правка сбрасывает."""

        def lines(a, b):
            return "Read file /w/x.cpp\n" + "".join(f"{i}: {'c' * 20}\n" for i in range(a, b + 1))

        def ex(*calls):
            return {"messages": [{"type": "user", "text": "a"}, {"type": "assistant", "content": list(calls)}]}

        cont = A.measure(
            ex(
                _tool("read", {"path": "/w/x.cpp"}, lines(1, 10)),
                _tool("read", {"path": "/w/x.cpp", "offset": 11}, lines(11, 20)),
            )
        )
        self.assertEqual(cont["reread"], {})
        again = lines(6, 15)  # 5 из 10 строк уже показаны
        part = A.measure(
            ex(
                _tool("read", {"path": "/w/x.cpp"}, lines(1, 10)),
                _tool("read", {"path": "/w/x.cpp", "offset": 6}, again),
            )
        )
        self.assertEqual(part["reread"], {"/w/x.cpp": len(again) // 2})
        edited = A.measure(
            ex(
                _tool("read", {"path": "/w/x.cpp"}, lines(1, 10)),
                _tool("edit", {"path": "/w/x.cpp"}, "ok"),
                _tool("read", {"path": "/w/x.cpp"}, lines(1, 10)),
            )
        )
        self.assertEqual(edited["reread"], {})

    def test_reasoning_share_is_of_everything_incl_all_reasoning(self):
        """26.11: рассуждения прошлых ходов были в числителе, но не в знаменателе — «123% всего»."""
        ex = {
            "messages": [
                {"type": "user", "text": "a" * 1000},
                {"type": "assistant", "content": [{"type": "reasoning", "text": "x" * 5000}]},
                {"type": "user", "text": "b" * 1000},
                {"type": "assistant", "content": [{"type": "reasoning", "text": "y" * 3000}]},
            ]
        }
        m = A.measure(ex)
        self.assertEqual((m["think_all"], m["all"]), (8000, 10000))
        self.assertIn("80% всего", " | ".join(A.findings(m, A.DEFAULTS)))

    def test_clean_session_has_no_findings(self):
        m = A.measure({"messages": [{"type": "user", "text": "коротко"}]})
        self.assertEqual(A.findings(m, A.DEFAULTS), [])


if __name__ == "__main__":
    unittest.main()


class TestAuditReport(unittest.TestCase):
    def test_one_post_with_links_details_in_thread(self):
        import os
        import tempfile
        from types import SimpleNamespace

        from orchestrator.core.context import Context, Logger
        from orchestrator.core.ledger import Ledger
        from orchestrator.core.settings import Settings

        class MM:
            def __init__(self):
                self.posts = []

            def post_thread(self, target, text, root=None):
                self.posts.append((root, text))
                return "r1"

            def permalink(self, pid):
                return f"https://mm/pl/{pid}"

        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        led.set_state("fc.pending.adas/software/lmb!151", "x")
        mm = MM()
        ctx = Context(
            Settings({"notify": {"channel": "c"}}),
            SimpleNamespace(mattermost=mm),
            led,
            Logger(quiet=True),
            dry_run=False,
        )
        m = A.measure(EXPORT)
        fs = A.findings(m, {**A.DEFAULTS, "total_chars": 100_000})
        res = [
            {"sid": "s1", "name": "ADAS-1#prev", "total": m["total"], "m": m, "fs": fs, "once": "k1"},
            {"sid": "s2", "name": "mr-adas-software-lmb-151", "total": 10, "m": m, "fs": fs, "once": "k2"},
            {"sid": "s3", "name": "thread-abc", "total": 5, "findings": 0},
        ]
        A.report(ctx, res)
        root = mm.posts[0][1]
        self.assertIn("🔎 **Аудит сессий** — 2", root)
        self.assertIn("[ADAS-1](https://jira.e-kama.com/browse/ADAS-1) (до ротации)", root)
        self.assertIn("[lmb!151](https://gitlab.int.e-kama.com/adas/software/lmb/-/merge_requests/151)", root)
        self.assertEqual([r for r, _ in mm.posts[1:]], ["r1", "r1"])
        self.assertTrue(led.done("notify", "k1"))
