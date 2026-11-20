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
            "перегружена",
            "сжимался",
            "скилл appware-migration",
            "orcgitlab.git_read",
            "подставлено 2×",
            "повторное чтение",
        ):
            self.assertIn(want, fs)

    def test_clean_session_has_no_findings(self):
        m = A.measure({"messages": [{"type": "user", "text": "коротко"}]})
        self.assertEqual(A.findings(m, A.DEFAULTS), [])


if __name__ == "__main__":
    unittest.main()
