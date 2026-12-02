import io
import json
import sys
import unittest
from unittest import mock

from orchestrator.agents.mcp import gitlab as M
from orchestrator.agents.mcp.gitlab_tools import common as GC  # клиенты MCP живут здесь
from orchestrator.agents.mcp import server as S


class McpCache(unittest.TestCase):
    def test_repeat_read_call_is_served_from_cache(self):
        calls = []
        tools = {
            "mr_info": ({"mr": M._STR}, [], "", lambda a: calls.append(a) or "ответ"),
            "ci_job_play": ({"mr": M._STR}, [], "", lambda a: calls.append(a) or "нажал"),
        }
        req = lambda i, n: json.dumps(
            {"id": i, "method": "tools/call", "params": {"name": n, "arguments": {"mr": "g/p!1"}}}
        )
        stdin = io.StringIO(
            "\n".join([req(1, "mr_info"), req(2, "mr_info"), req(3, "ci_job_play"), req(4, "ci_job_play")]) + "\n"
        )
        out = []
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(S, "_send", out.append):
            M.serve(tools, "t")
        texts = [o["result"]["content"][0]["text"] for o in sorted(out, key=lambda o: o["id"])]  # ответы — по id
        self.assertEqual(len(calls), 3)  # mr_info — один раз, ci_job_play (действие) — оба
        self.assertTrue(texts[1].startswith("(повтор"))
        self.assertEqual(texts[3], "нажал")

    def test_key_lock_removed_after_call(self):
        """27.11 (ревью): MCP живёт днями — лок на ключ вызова не копится."""
        import threading

        tools = {"mr_info": ({"mr": M._STR}, [], "", lambda a: "ответ")}
        keylocks = {}
        with mock.patch.object(S, "_send"):
            S._call(tools, {}, threading.Lock(), 1, "mr_info", {"mr": "g/p!1"}, keylocks)
        self.assertEqual(keylocks, {})

    def test_gitlab_file_line_numbers_accept_int(self):
        """26.11: gitlab_file({start: 262}) отклонялся валидатором opencode «start: Expected string»."""
        props = next(t for t in M._tool_list() if t["name"] == "gitlab_file")["inputSchema"]["properties"]
        for k in ("start", "end", "max_chars"):
            self.assertEqual({s["type"] for s in props[k]["anyOf"]}, {"integer", "string"})
        got = []
        fake = mock.Mock(file=lambda *a, **kw: got.append((a, kw)) or "ok")
        with mock.patch.object(GC, "_gl", return_value=fake):
            M._gitlab_file({"project": "g/p", "path": "a.cpp", "start": 262, "end": 292, "max_chars": 4000})
        self.assertEqual(got, [(("g/p", "a.cpp", "HEAD", 262, 292), {"max_chars": 4000})])


if __name__ == "__main__":
    unittest.main()
