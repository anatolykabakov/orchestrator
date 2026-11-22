import io
import json
import sys
import unittest
from unittest import mock

from orchestrator.services import mcp_gitlab as M


class McpCache(unittest.TestCase):
    def test_repeat_read_call_is_served_from_cache(self):
        calls = []
        tools = {"mr_info": ({}, [], "", lambda a: calls.append(a) or "ответ"),
                 "ci_job_play": ({}, [], "", lambda a: calls.append(a) or "нажал")}
        req = lambda i, n: json.dumps({"id": i, "method": "tools/call", "params": {"name": n, "arguments": {"mr": "g/p!1"}}})
        stdin = io.StringIO("\n".join([req(1, "mr_info"), req(2, "mr_info"), req(3, "ci_job_play"), req(4, "ci_job_play")]) + "\n")
        out = []
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(M, "_send", out.append):
            M.serve(tools, "t")
        texts = [o["result"]["content"][0]["text"] for o in out]
        self.assertEqual(len(calls), 3)  # mr_info — один раз, ci_job_play (действие) — оба
        self.assertTrue(texts[1].startswith("(повтор"))
        self.assertEqual(texts[3], "нажал")


if __name__ == "__main__":
    unittest.main()
