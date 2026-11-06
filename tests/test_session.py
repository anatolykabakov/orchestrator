import os
import tempfile
import unittest

from orchestrator_mvp.core.session import (
    TaskSession, SessionStore, compact, select_cutoff, total_tokens,
    message_tokens, repair_dangling_tool_calls,
)
from orchestrator_mvp.services.llm import ScriptedBackend


def _big(role, chars, **extra):
    return {"role": role, "content": "x" * chars, **extra}


class TestTokens(unittest.TestCase):
    def test_counts_content_and_tool_calls(self):
        m = {"role": "assistant", "content": "x" * 400,
             "tool_calls": [{"id": "t1", "name": "read", "arguments": {"path": "a.cpp"}}]}
        # content 400/4=100 + имя+args + 4 служебных
        self.assertGreater(message_tokens(m), 100)
        self.assertEqual(total_tokens([{"role": "user", "content": "x" * 40}]), 10 + 4)


class TestCutoff(unittest.TestCase):
    def test_tail_never_starts_on_tool_result(self):
        msgs = [
            _big("user", 400),
            {"role": "assistant", "content": "y" * 4000,
             "tool_calls": [{"id": "t1", "name": "grep", "arguments": {}}]},
            {"role": "tool", "tool_call_id": "t1", "content": "z" * 400},
            _big("assistant", 400),
        ]
        for keep in (50, 150, 300, 600, 5000):
            cut = select_cutoff(msgs, keep)
            if cut < len(msgs):
                self.assertNotEqual(msgs[cut]["role"], "tool",
                                    f"хвост начался с tool при keep={keep}")

    def test_zero_when_nothing_to_compact(self):
        msgs = [_big("user", 40)]
        self.assertEqual(select_cutoff(msgs, 5000), 0)


class TestCompact(unittest.TestCase):
    def setUp(self):
        self.backend = ScriptedBackend(default="- цель: X\n- решение: covered ADAS-52774")

    def test_head_summarized_tail_verbatim_pointers_kept(self):
        msgs = [
            _big("user", 4000),
            {"role": "assistant", "content": "a" * 4000,
             "tool_calls": [{"id": "t1", "name": "diff", "arguments": {}}]},
            {"role": "tool", "tool_call_id": "t1", "content": "b" * 4000},
            {"role": "user", "content": "коммент ревьюера: см ADAS-52774 и ldw!29"},
        ]
        out = compact(self.backend, msgs, keep_tokens=200)
        # голова ушла в сводку
        self.assertTrue(out[0].get("compaction"))
        self.assertIn("СВОДКА", out[0]["content"])
        # хвост дословно: указатели сохранены
        joined = "\n".join(m["content"] for m in out)
        self.assertIn("ADAS-52774", joined)
        self.assertIn("ldw!29", joined)
        # хвост начинался с user → вставлен шов-ассистент
        self.assertTrue(any(m["role"] == "assistant" and "продолжаю" in m["content"] for m in out))
        self.assertLess(total_tokens(out), total_tokens(msgs))

    def test_noop_when_small(self):
        msgs = [_big("user", 40)]
        self.assertEqual(compact(self.backend, msgs, keep_tokens=5000), msgs)


class TestRepair(unittest.TestCase):
    def test_dangling_tool_call_gets_interrupted(self):
        msgs = [
            {"role": "assistant", "content": "работаю",
             "tool_calls": [{"id": "t1", "name": "a", "arguments": {}},
                            {"id": "t2", "name": "b", "arguments": {}}]},
            {"role": "tool", "tool_call_id": "t1", "content": "готово"},
        ]
        out = repair_dangling_tool_calls(msgs)
        self.assertEqual(out[-1]["role"], "tool")
        self.assertEqual(out[-1]["tool_call_id"], "t2")
        self.assertIn("INTERRUPTED", out[-1]["content"])

    def test_complete_history_untouched(self):
        msgs = [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "name": "a", "arguments": {}}]},
            {"role": "tool", "tool_call_id": "t1", "content": "ok"},
        ]
        self.assertEqual(len(repair_dangling_tool_calls(msgs)), 2)


class TestRecordTrajectory(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="orc_traj_")

    def test_trace_compact_pointers_not_dumps(self):
        from orchestrator_mvp.services.agentloop import Trajectory, Step
        ts = TaskSession.open(self.dir, "ADAS-5")
        traj = Trajectory(
            steps=[Step("grep", {"pattern": "imageFail"}, "z" * 5000),
                   Step("file", {"path": "usable.cpp"}, "y" * 5000)],
            final="вывод: дефект на usable.cpp L12")
        ts.record_trajectory(traj, label="review")
        kinds = [m.get("kind") for m in ts.messages]
        self.assertEqual(kinds.count("tool"), 2)
        self.assertIn("analysis", kinds)
        tool_msg = next(m for m in ts.messages if m.get("kind") == "tool")
        self.assertLess(len(tool_msg["content"]), 400)   # дамп обрезан
        self.assertIn("grep", tool_msg["content"])       # указатель (имя+args) сохранён
        self.assertIn("usable.cpp", ts.messages[-1]["content"])  # вывод сохранён

    def test_empty_trajectory_noop(self):
        from orchestrator_mvp.services.agentloop import Trajectory
        ts = TaskSession.open(self.dir, "ADAS-6")
        ts.record_trajectory(Trajectory())
        self.assertEqual(ts.messages, [])


class TestStore(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="orc_sess_")

    def test_roundtrip_and_atomic(self):
        store = SessionStore(self.dir)
        s = store.load("ADAS-52774")
        self.assertEqual(s["messages"], [])
        s["messages"].append({"role": "user", "content": "hi"})
        store.save(s)
        self.assertTrue(os.path.exists(store.path("ADAS-52774")))
        self.assertFalse(os.path.exists(store.path("ADAS-52774").with_suffix(".tmp")))
        self.assertEqual(store.load("ADAS-52774")["messages"][0]["content"], "hi")
        self.assertIn("ADAS-52774", store.list())

    def test_rejects_bad_id(self):
        with self.assertRaises(ValueError):
            SessionStore(self.dir).path("bad/id")

    def test_corrupt_file_degrades_to_empty(self):
        store = SessionStore(self.dir)
        store.path("ADAS-1").write_text("{ broken", encoding="utf-8")
        self.assertEqual(store.load("ADAS-1")["messages"], [])


class TestTaskSession(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="orc_ts_")

    def test_events_persist_and_continue_across_runs(self):
        ts = TaskSession.open(self.dir, "ADAS-52774")
        ts.event("plan", "1) проверить флаг 2) поправить node.cpp").save()
        ts.event("decision", "covered", mr="ldw!29", why="покрыто adcu_soc_sw!2819").save()
        # новый «ран» — поднимаем ту же задачу
        ts2 = TaskSession.open(self.dir, "ADAS-52774")
        self.assertEqual(len(ts2.messages), 2)
        self.assertIn("[PLAN]", ts2.messages[0]["content"])
        self.assertEqual(ts2.messages[1]["mr"], "ldw!29")

    def test_compact_if_needed_respects_threshold(self):
        backend = ScriptedBackend(default="сводка: цель X, решение covered")
        ts = TaskSession.open(self.dir, "ADAS-1", backend, threshold_tokens=200, keep_tokens=80)
        for _ in range(5):
            ts.user("y" * 800)  # ~200 токенов каждое
        self.assertGreater(ts.tokens(), 200)
        self.assertTrue(ts.compact_if_needed())
        self.assertLessEqual(ts.tokens(), 200 + 300)  # после сжатия в пределах порога+сводка
        # повторный вызов под порогом — no-op
        small = TaskSession.open(self.dir, "ADAS-2", backend, threshold_tokens=100000)
        small.user("hi")
        self.assertFalse(small.compact_if_needed())

    def test_compact_without_backend_is_noop(self):
        ts = TaskSession.open(self.dir, "ADAS-3", backend=None, threshold_tokens=1)
        ts.user("y" * 4000)
        self.assertFalse(ts.compact_if_needed())

    def test_digest_includes_summary_and_tail(self):
        backend = ScriptedBackend(default="ключевой факт: флаг node_run_config.json")
        ts = TaskSession.open(self.dir, "ADAS-9", backend, threshold_tokens=200, keep_tokens=80)
        for _ in range(5):
            ts.user("z" * 800)
        ts.user("указатель ADAS-9 ветка feature/x")
        ts.compact_if_needed()
        d = ts.digest()
        self.assertIn("ADAS-9", d)


if __name__ == "__main__":
    unittest.main()
