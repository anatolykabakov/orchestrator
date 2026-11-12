"""Scheduler (план §3): что/когда. Решает, какие job'ы due, и делегирует Runner'у.

Loop НЕ агент: агент — чистый (ctx,value)->value,
а планирование/lock/dry/бюджет — здесь. tick(now) отделён от исполнения → тестируемо.
"""

from __future__ import annotations

import signal
import time
from dataclasses import dataclass, field

from ..core import registry
from .lock import job_lock
from .triggers import AfterTrigger, build_trigger


@dataclass
class Job:
    name: str
    pipeline: str
    trigger_spec: object
    dry_run: bool = True
    params: dict = field(default_factory=dict)
    _next: float | None = None

    def __post_init__(self):
        self.trigger = build_trigger(self.trigger_spec)


def load_jobs(cfg: dict) -> list[Job]:
    """Из разобранного jobs.yaml: {defaults:{...}, jobs:{name:{...}}}."""
    defaults = cfg.get("defaults", {}) or {}
    jobs = []
    for name, spec in (cfg.get("jobs", {}) or {}).items():
        jobs.append(
            Job(
                name=name,
                pipeline=spec.get("pipeline", name),
                trigger_spec=spec.get("trigger", "manual"),
                dry_run=spec.get("dry_run", defaults.get("dry_run", True)),
                params=spec.get("params", {}) or {},
            )
        )
    return jobs


class Scheduler:
    def __init__(self, jobs: list[Job], runner, log, lock_dir: str | None = None):
        self.jobs = jobs
        self.runner = runner
        self.log = log
        self.lock_dir = lock_dir

    def _plan(self, now: float):
        for j in self.jobs:
            if j._next is None:
                j._next = j.trigger.next_after(now)

    def due(self, now: float) -> list[Job]:
        self._plan(now)
        return [j for j in self.jobs if j._next is not None and j._next <= now]

    def tick(self, now: float) -> list:
        """Исполнить все due-job'ы; вернуть список RunOutcome. Событийно дёрнуть after-цепочки."""
        outcomes = []
        for j in self.due(now):
            if getattr(self, "_stop", False):
                # пришёл сигнал останова — новые джобы тика не начинаем (иначе stop ждёт весь тик:
                # ревью + fix-comments + fix-pipeline со сборкой — и упирается в час docker stop)
                self.log.info(f"loop: останов — {j.name} не начинаю")
                break
            outcomes.append(self._dispatch(j, now))
            # перепланировать СТРОГО после текущего момента (не зациклиться на слоте)
            j._next = j.trigger.next_after(now + 1e-6)
        # after-цепочки: job'ы, слушающие финиш отработавших
        finished = {o.name for o in outcomes if o.status == "ok"}
        for j in self.jobs:
            if getattr(self, "_stop", False):
                break
            if isinstance(j.trigger, AfterTrigger) and j.trigger.job in finished:
                outcomes.append(self._dispatch(j, now))
        return outcomes

    def _dispatch(self, job: Job, now: float):
        agent = registry.resolve(job.pipeline)
        self.log.info(f"tick: job={job.name} pipeline={job.pipeline} dry={job.dry_run}")
        run = lambda: self.runner.run(agent, value=job.params, dry_run=job.dry_run, job=job.name)
        if self.lock_dir:
            try:
                with job_lock(self.lock_dir, job.name):  # scheduled и `orc run` не пересекаются
                    return run()
            except RuntimeError as e:  # лок занят — пропускаем тик джобы
                self.log.warn(str(e))
                return None
        return run()

    def run_forever(
        self,
        clock=time.time,
        sleep=time.sleep,
        tick_interval: float = 1.0,
        stop_after: float | None = None,
        max_ticks: int | None = None,
    ):
        """Демон: тикает, спит между тиками, чистый останов по SIGTERM/SIGINT.
        stop_after/max_ticks — границы для теста/демо (в проде оба None)."""
        self._stop = False

        def _handle(_sig, _frm):
            self._stop = True
            self.log.info("loop: получен сигнал — чистый останов")

        for s in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(s, _handle)
            except (ValueError, OSError):
                pass

        start = clock()
        ticks = 0
        self.log.info(f"loop: старт, {len(self.jobs)} джоб(ы), tick={tick_interval}s")
        while not self._stop:
            outs = self.tick(clock())
            ticks += 1
            if outs:
                self.log.info("loop tick: " + ", ".join(f"{o.name}={o.status}" for o in outs))
            if max_ticks is not None and ticks >= max_ticks:
                break
            if stop_after is not None and (clock() - start) >= stop_after:
                break
            sleep(tick_interval)
        self.log.info(f"loop: остановлен после {ticks} тиков")
