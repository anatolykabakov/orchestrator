"""core/slots: лок цепочки ходов одной сессии (архитектура c)."""

import unittest


class TestSessionChain(unittest.TestCase):
    """Архитектура c: цепочка ходов одной сессии не перемежается ходами другой джобы."""

    def test_same_session_serialized_other_sessions_free(self):
        import threading
        import time

        from orchestrator.core.slots import session_chain

        order = []

        def chain(name, key, hold):
            with session_chain(key):
                order.append(f"{name}+")
                time.sleep(hold)
                order.append(f"{name}-")

        a = threading.Thread(target=chain, args=("A", "opencode.session.ADAS-1", 0.2))
        a.start()
        time.sleep(0.05)
        b = threading.Thread(target=chain, args=("B", "opencode.session.ADAS-1", 0))  # та же сессия — ждёт A
        c = threading.Thread(target=chain, args=("C", "opencode.session.ADAS-2", 0))  # другая — сразу
        b.start()
        c.start()
        for t in (a, b, c):
            t.join()
        self.assertLess(order.index("C+"), order.index("A-"))
        self.assertGreater(order.index("B+"), order.index("A-"))

    def test_reentrant_and_nested_other_session(self):
        from orchestrator.core.slots import session_chain

        with session_chain("k1"):
            with session_chain("k1"):  # тот же поток, та же сессия — не дедлок
                with session_chain("k2"):  # вложенная цепочка другой сессии — не ждёт
                    pass

    def test_cross_process_waits(self):
        """Ручной cli run в той же сессии ждёт цепочку демона (flock в lock_dir)."""
        import subprocess
        import sys
        import tempfile
        import time

        from orchestrator.core.slots import session_chain

        d = tempfile.mkdtemp()
        code = (
            "import sys, time; sys.path.insert(0, sys.argv[2]);"
            "from orchestrator.core.slots import session_chain\n"
            "with session_chain('opencode.session.ADAS-7', sys.argv[1]):\n"
            "    print('held', flush=True); time.sleep(0.6)"
        )
        import os

        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        p = subprocess.Popen([sys.executable, "-c", code, d, root], stdout=subprocess.PIPE, text=True)
        self.assertEqual(p.stdout.readline().strip(), "held")
        t0 = time.time()
        with session_chain("opencode.session.ADAS-7", d):
            waited = time.time() - t0
        p.wait()
        self.assertGreater(waited, 0.3)
        t0 = time.time()
        with session_chain("opencode.session.ADAS-8", d):  # другая сессия — без ожидания
            self.assertLess(time.time() - t0, 0.2)


if __name__ == "__main__":
    unittest.main()
