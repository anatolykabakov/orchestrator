"""Аудит 28.11 №17/№20: один корень треда на единицу работы из двух потоков; частичная доставка не повторяется;
build-gate чужой репы с похожим путём не засчитывается сессии."""

import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

from orchestrator.agents.infra import session_review as R
from orchestrator.core.ledger import Ledger
from orchestrator.core.runtime import notify as N


class SlowMM:
    def __init__(self, fail_on: str = ""):
        self.roots, self.posts, self.fail_on, self.n = [], [], fail_on, 0

    def post_thread(self, target, text, root_id=None):
        if self.fail_on and self.fail_on in text:
            raise RuntimeError("MM 503")
        time.sleep(0.05)  # окно гонки «нет корня → создаю»
        self.n += 1
        if root_id is None:
            self.roots.append(text)
        else:
            self.posts.append(text)
        return f"p{self.n}"


def _ctx(led):
    return SimpleNamespace(ledger=led, settings={}, log=SimpleNamespace(info=lambda *a: None))


class TestNotify(unittest.TestCase):
    def test_two_threads_one_root(self):
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        mm = SlowMM()
        ts = [threading.Thread(target=N._thread_root, args=(_ctx(led), mm, "c", "ADAS-1", "")) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(len(mm.roots), 1)

    def test_partial_delivery_marks_delivered_units(self):
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        mm = SlowMM(fail_on="второй")
        items = [
            {"ref": "ADAS-1", "text": "первый: сделал", "unit": "ADAS-1", "once": "k1"},
            {"ref": "ADAS-2", "text": "второй: сделал", "unit": "ADAS-2", "once": "k2"},
        ]
        chunks = lambda head, lines: ["\n".join([head, *lines])]  # noqa: E731
        with self.assertRaises(RuntimeError):
            N.deliver(_ctx(led), "job", items, mm, "c", chunks)
        self.assertTrue(led.done("notify", "k1"))  # ушло — второй раз не уйдёт
        self.assertFalse(led.done("notify", "k2"))  # не ушло — следующий тик пришлёт


class TestGateRepoWholePath(unittest.TestCase):
    def test_similar_repo_path_is_not_this_session(self):
        tmp = tempfile.mkdtemp()
        led = Ledger(os.path.join(tmp, "l.db"))
        log = os.path.join(tmp, "orchestrator.log")
        with open(log, "w") as f:
            f.write(
                "2026-11-26 13:04:55 [info] [job:work] build-gate adas/x_tools: зелёный\n"
                "2026-11-26 13:04:56 [info] [job:work] build-gate adas/x: зелёный\n"
            )
        ctx = SimpleNamespace(
            ledger=led,
            log=SimpleNamespace(_fh=SimpleNamespace(name=log)),
            settings={"checkouts": {"adas/x": "x", "adas/x_tools": "xt"}},
        )
        led.audit("work.done", "ADAS-1", detail="правка в adas/x (ADAS-1)")
        import datetime as dt

        ev = R.events(ctx, "ADAS-1", dt.datetime(2026, 11, 26, 13, 0).timestamp(), until=R.time.time() + 60)
        gates = [e for e in ev if "build-gate" in e]
        self.assertEqual(len(gates), 1)
        self.assertIn("adas/x зелёный", gates[0])


if __name__ == "__main__":
    unittest.main()
