"""Планировщик демона: раз в секунду смотрит, каким джобам из config/jobs.yaml пора, и запускает каждую в своём
потоке `job:<имя>` через Runner.

- Джоба ещё идёт — её следующий слот пропускается (прогоны не копятся).
- Фоновых джоб одновременно не больше max_concurrency; приоритетные (чат) — вне лимита и ходы модели берут вне
  очереди (core/slots).
- Корп-сеть лежит (netcheck.state) — интервальным джобам с GitLab/Jira тик пропускается, кроме NET_FREE.
- Джобы, оборванные рестартом (interrupted), при старте запускаются сразу, не дожидаясь своего слота.
- Джоба идёт дольше HUNG_S — одно предупреждение в лог и канал notify.channel.
- SIGTERM/SIGINT: новых фоновых не начинаем, начатые доделываем; чат тем временем работает.
"""

from __future__ import annotations

import signal
import threading
import time
from dataclasses import dataclass, field

from orchestrator.core import registry, slots
from orchestrator.core.runtime.triggers import build_trigger


@dataclass
class Job:
    name: str
    pipeline: str
    trigger_spec: object
    trigger: object = field(init=False)
    next_at: float | None = None

    def __post_init__(self):
        self.trigger = build_trigger(self.trigger_spec)

    def schedule_after(self, now: float) -> None:
        self.next_at = self.trigger.next_after(now + 1e-6)  # строго после now — не зациклиться на слоте


def load_jobs(cfg: dict) -> list[Job]:
    """Из разобранного jobs.yaml: {jobs: {имя: {pipeline, trigger}}}; pipeline по умолчанию — имя джобы."""
    return [
        Job(name=name, pipeline=spec.get("pipeline", name), trigger_spec=spec.get("trigger"))
        for name, spec in (cfg.get("jobs", {}) or {}).items()
    ]


class Scheduler:
    HUNG_S = 4 * 3600  # дольше — похоже на зависание
    NET_FREE = {"netcheck", "chat", "events"}  # работают и без корп-сети

    def __init__(self, jobs, runner, log, *, max_concurrency=4, priority_jobs=("chat", "gitlab-chat"), interrupted=()):
        self.jobs = jobs
        self.runner = runner
        self.log = log
        self.max_concurrency = max(1, int(max_concurrency or 1))
        self.priority_jobs = set(priority_jobs or ())
        self._stop = False
        self._mu = threading.Lock()
        self._running: dict[str, threading.Thread] = {}  # имя джобы → её поток
        self._started_at: dict[str, float] = {}  # имя джобы → когда запущена
        self._finished: list = []  # RunOutcome завершившихся потоков
        self._hung_warned: set = set()
        self._net_noted: set = set()
        self._interrupted = set(interrupted)  # оборваны рестартом — первый слот сразу
        self._stop_noted = False

    def _first_slot(self, job: Job, now: float) -> float:
        if job.name in self._interrupted:
            self._interrupted.discard(job.name)
            self.log.info(f"loop: {job.name} — прервана прошлым процессом, запускаю сразу")
            return now
        return job.trigger.next_after(now)

    # --- один тик ------------------------------------------------------------------------------
    def launch(self, now: float) -> tuple[list[str], list]:
        """Запустить джобы, которым пора, не дожидаясь их. → (запущенные, итоги завершившихся с прошлого тика)."""
        outcomes = self._collect()
        self._check_hung(now)
        started = []
        for j in self.jobs:
            if j.next_at is None:
                j.next_at = self._first_slot(j, now)
            if j.next_at > now:
                continue
            if self._stop and j.name not in self.priority_jobs:
                continue
            if j.name in self.running():
                j.schedule_after(now)  # прошлый прогон ещё идёт — слот пропускаем
                continue
            if self._start(j, now):
                started.append(j.name)
                j.schedule_after(now)
            # иначе лимит фоновых занят — джоба остаётся due и стартует, когда место освободится
        return started, outcomes

    def running(self) -> list[str]:
        with self._mu:
            return list(self._running)

    def background_running(self) -> set[str]:
        """Идущие фоновые джобы — все идущие, кроме приоритетных (чат)."""
        return set(self.running()) - self.priority_jobs

    def _collect(self) -> list:
        with self._mu:
            done, self._finished = self._finished, []
        return done

    def _start(self, job: Job, now: float) -> bool:
        """Поток джобы. False — не запущена (уже идёт или лимит фоновых)."""
        high = job.name in self.priority_jobs
        with self._mu:
            background = set(self._running) - self.priority_jobs  # под замком: running() взял бы его повторно
            if job.name in self._running or (not high and len(background) >= self.max_concurrency):
                return False

            def body():
                out = None
                try:
                    with slots.priority(high):
                        out = self._dispatch(job)
                except Exception as e:  # noqa: BLE001 — Runner ловит ошибки джобы сам; это сбой обвязки
                    self.log.error(f"loop: {job.name} упал вне Runner: {type(e).__name__}: {e}")
                finally:
                    with self._mu:
                        if out is not None:
                            self._finished.append(out)
                        del self._running[job.name]

            t = threading.Thread(target=body, name=f"job:{job.name}")
            self._running[job.name] = t
            self._started_at[job.name] = now
            t.start()  # под замком: wait() не увидит не стартовавший поток
        return True

    def _dispatch(self, job: Job):
        """Прогон пайплайна джобы; None — тик пропущен (корп-сеть лежит)."""
        if self._net_down(job):
            if job.name not in self._net_noted:
                self._net_noted.add(job.name)
                self.log.info(f"loop: {job.name} — корп-сеть недоступна (netcheck), пропускаю тики до восстановления")
            return None
        self._net_noted.discard(job.name)
        self.log.info(f"tick: job={job.name} pipeline={job.pipeline}")
        return self.runner.run(registry.resolve(job.pipeline), dry_run=False, job=job.name)

    def _net_down(self, job: Job) -> bool:
        if job.name in self.NET_FREE or job.pipeline in self.NET_FREE:
            return False
        if type(job.trigger).__name__ != "IntervalTrigger":
            return False
        try:
            return self.runner.ledger.get_json("netcheck.state", {}).get("ok") is False
        except (ValueError, TypeError, AttributeError):
            return False

    def _check_hung(self, now: float) -> None:
        """Джоба идёт дольше HUNG_S — одна строка в лог и канал (иначе зависшие молча занимают слоты фоновых)."""
        for name in self.running():
            t0 = self._started_at.get(name)
            if t0 is None or now - t0 < self.HUNG_S or (name, t0) in self._hung_warned:
                continue
            self._hung_warned.add((name, t0))
            text = f"❗ джоба {name} идёт {round((now - t0) / 3600, 1)} ч — похоже, зависла (перезапуск: deploy/restart.sh --now)"
            self.log.warn(f"loop: {text}")
            try:
                ctx = self.runner.ctx_factory("hung", False)
                target = ctx.settings.get("notify.channel")
                if target:
                    ctx.services.mattermost.post(target, text)
            except Exception as e:  # noqa: BLE001 — предупреждение вторично
                self.log.warn(f"loop: предупреждение о зависании не доставлено ({type(e).__name__})")

    # --- демон ---------------------------------------------------------------------------------
    def run_forever(self, clock=time.time, sleep=time.sleep, tick_interval: float = 1.0) -> None:
        """Тикает до SIGTERM/SIGINT, затем доделывает начатые фоновые джобы (чат работает) и выходит."""

        def on_signal(_sig, _frm):
            self._stop = True
            self.log.info("loop: получен сигнал — чистый останов")

        for s in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(s, on_signal)
            except (ValueError, OSError):  # не главный поток (тесты)
                pass

        self.log.info(
            f"loop: старт, {len(self.jobs)} джоб(ы), tick={tick_interval}s, "
            f"фоновых одновременно ≤{self.max_concurrency}, слотов модели {slots.MODEL.size}"
        )
        while not self._stop or self.background_running():
            if self._stop and not self._stop_noted:
                self._stop_noted = True
                busy = ", ".join(sorted(self.background_running()))
                self.log.info(f"loop: останов — доделываю {busy}; чат работает")
            _started, outs = self.launch(clock())
            self._log_outcomes(outs)
            sleep(tick_interval)
        self._log_outcomes(self.wait())
        self.log.info("loop: остановлен")

    def wait(self, poll: float = 60.0) -> list:
        """Дождаться всех запущенных потоков; раз в poll — в лог, какие ещё идут."""
        while True:
            with self._mu:
                alive = list(self._running.values())
            if not alive:
                return self._collect()
            self.log.info("loop: жду завершения " + ", ".join(t.name for t in alive))
            alive[0].join(poll)

    def _log_outcomes(self, outs) -> None:
        if outs:
            self.log.info("loop: " + ", ".join(f"{o.name}={o.status}" for o in outs))
