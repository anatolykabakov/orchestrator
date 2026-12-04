"""Параллельные джобы: потоки Scheduler, слоты модели с приоритетом чата, останов, леджер/репо-лок из потоков."""

import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from orchestrator.core import Ledger, registry, slots
from orchestrator.runtime import loop as L

registry.load_all("orchestrator.agents")  # pipeline джоб резолвится; Runner — заглушка


class _Log:
    def __init__(self):
        self.lines = []

    def info(self, m):
        self.lines.append(m)

    warn = error = info


def _out(name, status="ok"):
    return type("O", (), {"name": name, "status": status})()


class GateRunner:
    """Runner-заглушка: джоба из `block` висит, пока не отпустят её Event."""

    def __init__(self, block=()):
        self.gates = {n: threading.Event() for n in block}
        self.started = {}
        self.calls = []
        self._mu = threading.Lock()

    def run(self, agent, value=None, dry_run=False, job=""):
        with self._mu:
            self.calls.append(job)
            self.started.setdefault(job, threading.Event()).set()
        if job in self.gates:
            self.gates[job].wait(10)
        return _out(job)

    def wait_started(self, job, t=5):
        for _ in range(int(t * 100)):
            with self._mu:
                ev = self.started.get(job)
            if ev:
                return ev.wait(t)
            time.sleep(0.01)
        return False


def _jobs(*names, every="1m"):
    return [L.Job(name=n, pipeline="netcheck", trigger_spec={"interval": every}) for n in names]


def _wait_idle(sched, t=5):
    for _ in range(int(t * 100)):
        if not sched.running():
            return True
        time.sleep(0.01)
    return False


class TestParallelScheduler(unittest.TestCase):
    def test_blocking_job_does_not_block_other(self):
        r = GateRunner(block=["slow"])
        sched = L.Scheduler(_jobs("slow", "fast"), r, _Log())
        started, _ = sched.launch(0.0)
        self.assertEqual(sorted(started), ["fast", "slow"])
        self.assertTrue(r.wait_started("fast"))
        # fast завершился, пока slow ещё висит
        for _ in range(500):
            if sched.running() == ["slow"]:
                break
            time.sleep(0.01)
        self.assertEqual(sched.running(), ["slow"])
        r.gates["slow"].set()
        outs = sched.wait()
        self.assertEqual(sorted(o.name for o in outs), ["fast", "slow"])

    def test_running_job_not_redispatched(self):
        r = GateRunner(block=["slow"])
        sched = L.Scheduler(_jobs("slow", every="1s"), r, _Log())
        sched.launch(0.0)
        self.assertTrue(r.wait_started("slow"))
        for now in (1.0, 2.0, 3.0):  # слоты подходят, а прошлый прогон ещё идёт
            started, _ = sched.launch(now)
            self.assertEqual(started, [])
        r.gates["slow"].set()
        sched.wait()
        self.assertEqual(r.calls, ["slow"])
        # отработал — следующий слот снова стартует
        started, _ = sched.launch(4.0)
        self.assertEqual(started, ["slow"])
        sched.wait()

    def test_background_cap_but_chat_exempt(self):
        r = GateRunner(block=["a", "b", "chat"])
        sched = L.Scheduler(_jobs("a", "b", "chat"), r, _Log(), max_concurrency=1, priority_jobs=["chat"])
        started, _ = sched.launch(0.0)
        self.assertEqual(sorted(started), ["a", "chat"])  # b ждёт места, чат — вне лимита
        r.gates["a"].set()
        self.assertTrue(_wait_until(lambda: "a" not in sched.running()))
        started, _ = sched.launch(0.5)  # b остался due — стартует, как только место есть
        self.assertEqual(started, ["b"])
        r.gates["b"].set()
        r.gates["chat"].set()
        sched.wait()

    def test_stop_waits_running_and_starts_nothing_new(self):
        r = GateRunner(block=["slow"])
        log = _Log()
        sched = L.Scheduler(_jobs("slow"), r, log)
        ticks = []

        def sleep(_s):
            ticks.append(1)
            if len(ticks) == 1:
                sched._stop = True  # сигнал между тиками, slow ещё идёт
                # добавим джобу, которая была бы due на следующем тике
                sched.jobs.append(_jobs("late")[0])
                threading.Timer(0.2, r.gates["slow"].set).start()

        sched.run_forever(clock=lambda: 0.0, sleep=sleep, tick_interval=0)
        self.assertEqual(r.calls, ["slow"])  # late не начат
        self.assertEqual(sched.running(), [])  # slow доделан до возврата run_forever
        self.assertTrue(any("slow=ok" in ln for ln in log.lines))

    def test_chat_keeps_running_while_stop_waits_background(self):
        # 20.11: перезапуск ждал gitlab-comments 40 мин — «@qwen» всё это время без ответа
        r = GateRunner(block=["slow"])
        sched = L.Scheduler(_jobs("slow"), r, _Log())
        ticks = []

        def sleep(_s):
            ticks.append(1)
            if len(ticks) == 1:
                sched._stop = True
                sched.jobs += _jobs("chat", "late")  # due на следующем тике
            if r.wait_started("chat", 0.01):
                r.gates["slow"].set()

        sched.run_forever(clock=lambda: 0.0, sleep=sleep, tick_interval=0)
        self.assertIn("chat", r.calls)  # чат-джоба стартовала во время останова
        self.assertNotIn("late", r.calls)  # фоновая — нет
        self.assertEqual(sched.running(), [])

    def test_chat_thread_has_model_priority(self):
        seen = {}

        class R:
            def run(self, agent, value=None, dry_run=False, job=""):
                seen[job] = slots.is_priority()
                return _out(job)

        sched = L.Scheduler(_jobs("chat", "fix"), R(), _Log(), priority_jobs=["chat"])
        sched.launch(0.0)
        sched.wait()
        self.assertEqual(seen, {"chat": True, "fix": False})


def _wait_until(cond, t=5):
    for _ in range(int(t * 100)):
        if cond():
            return True
        time.sleep(0.01)
    return False


class TestModelSlots(unittest.TestCase):
    def test_never_exceeds_n(self):
        ms = slots.ModelSlots(2)
        cur, peak, mu = [0], [0], threading.Lock()

        def turn():
            with ms.turn(high=False):
                with mu:
                    cur[0] += 1
                    peak[0] = max(peak[0], cur[0])
                time.sleep(0.02)
                with mu:
                    cur[0] -= 1

        ts = [threading.Thread(target=turn) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(5)
        self.assertEqual(peak[0], 2)

    def test_nested_turn_same_thread_does_not_deadlock(self):
        ms = slots.ModelSlots(1)
        with ms.turn(high=False):
            with ms.turn(high=False):  # ask → run
                pass
        with ms.turn(high=False):  # слот свободен
            pass

    def test_slot_held_by_another_process_is_waited_for(self):
        """Аудит 28.11: ручной cli в том же контейнере — отдельный процесс; слоты общие через файлы slot-локов."""
        import subprocess
        import sys
        import time as _t

        lock = os.path.join(slots._lockdir(), "model-slot-0.lock")
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                f"import fcntl,time; f=open({lock!r},'w'); fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(1.5)",
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(holder.stdout.readline().strip(), "held")
        ms = slots.ModelSlots(1)
        t0 = _t.monotonic()
        with ms.turn(high=True):
            waited = _t.monotonic() - t0
        holder.wait()
        self.assertGreater(waited, 0.8)  # ждал, пока другой процесс не отпустит слот

    def test_chat_served_before_waiting_background(self):
        ms = slots.ModelSlots(1)
        order, mu = [], threading.Lock()
        ms.acquire(high=False)  # слот занят текущим фоновым ходом

        def turn(tag, high):
            with ms.turn(high=high):
                with mu:
                    order.append(tag)

        bg = threading.Thread(target=turn, args=("bg", False))
        bg.start()
        time.sleep(0.05)  # фоновый встал в ожидание раньше чата
        chat = threading.Thread(target=turn, args=("chat", True))
        chat.start()
        self.assertTrue(_wait_until(lambda: ms._high_wait == 1))
        ms.release()
        bg.join(5)
        chat.join(5)
        self.assertEqual(order, ["chat", "bg"])

    def test_opencode_run_goes_through_global_slot(self):
        from orchestrator.services.engines.opencode import OpencodeService

        cur, peak, mu = [0], [0], threading.Lock()

        def fake_run(*a, **k):
            with mu:
                cur[0] += 1
                peak[0] = max(peak[0], cur[0])
            time.sleep(0.03)
            with mu:
                cur[0] -= 1
            return mock.Mock(stdout="", stderr="", returncode=0)

        old = slots.MODEL.size
        slots.configure(1)
        try:
            svc = OpencodeService()
            with mock.patch("orchestrator.services.engines.opencode.subprocess.run", fake_run):
                ts = [threading.Thread(target=svc.ask, args=("q",)) for _ in range(4)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join(5)
        finally:
            slots.configure(old)
        self.assertEqual(peak[0], 1)


class TestSharedStateThreads(unittest.TestCase):
    def test_ledger_from_many_threads(self):
        # файловая — меньше итераций: каждая запись = fsync
        for path, n in ((":memory:", 50), (os.path.join(tempfile.mkdtemp(prefix="orc_led_"), "l.sqlite3"), 5)):
            led = Ledger(path)
            errors = []

            def work(i):
                try:
                    for k in range(n):
                        led.start_run(f"r{i}-{k}", "j", "p", "manual", True)
                        led.mark("k", f"{i}-{k}")
                        led.audit("a", f"{i}", "ok", "d", run_id=f"r{i}-{k}")
                        led.set_state(f"s{i}", str(k))
                        self.assertTrue(led.done("k", f"{i}-{k}"))
                        led.finish_run(f"r{i}-{k}", "ok")
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            ts = [threading.Thread(target=work, args=(i,)) for i in range(6)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(30)
            self.assertEqual(errors, [])
            self.assertEqual(len(led.recent_runs(limit=1000)), 6 * n)
            self.assertEqual(len(led.recent_audit(limit=1000)), 6 * n)
            self.assertEqual(led.get_state("s3"), str(n - 1))
            led.close()

    def test_repo_lock_serializes_threads_and_is_reentrant(self):
        from orchestrator.services import RepoBusy, repo_lock

        d = tempfile.mkdtemp(prefix="orc_locks_")
        inside, peak, mu = [0], [0], threading.Lock()

        def work():
            with repo_lock(d, "g/repo"):
                with repo_lock(d, "g/repo"):  # вложенный вход того же потока — без дедлока
                    with mu:
                        inside[0] += 1
                        peak[0] = max(peak[0], inside[0])
                    time.sleep(0.03)
                    with mu:
                        inside[0] -= 1

        ts = [threading.Thread(target=work) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(5)
        self.assertEqual(peak[0], 1)

        # занята другим потоком → wait=False сразу RepoBusy
        held, release = threading.Event(), threading.Event()

        def holder():
            with repo_lock(d, "g/repo"):
                held.set()
                release.wait(5)

        h = threading.Thread(target=holder)
        h.start()
        self.assertTrue(held.wait(5))
        with self.assertRaises(RepoBusy):
            with repo_lock(d, "g/repo", wait=False):
                pass
        release.set()
        h.join(5)
        with repo_lock(d, "g/repo", wait=False):  # отпустили — берётся
            pass


if __name__ == "__main__":
    unittest.main()


class TestBackgroundCap(unittest.TestCase):
    def test_second_slot_only_for_priority(self):
        import threading
        import time as _t

        ms = slots.ModelSlots(2, background=1)
        ms.acquire(high=False)  # тяжёлый фоновый ход держит слот
        got = []

        def bg():
            ms.acquire(high=False)
            got.append("bg")
            ms.release()

        th = threading.Thread(target=bg)
        th.start()
        _t.sleep(0.2)
        self.assertEqual(got, [])  # второй фоновый ждёт, хотя слот свободен
        ms.acquire(high=True)  # чат проходит сразу
        got.append("chat")
        ms.release()
        self.assertEqual(got, ["chat"])
        ms.release()  # первый фоновый закончил — второй пошёл
        th.join(2)
        self.assertEqual(got, ["chat", "bg"])
