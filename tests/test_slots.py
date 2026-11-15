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


if __name__ == "__main__":
    unittest.main()
