"""Scheduler (план §3): что/когда. Решает, какие job'ы due, и делегирует Runner'у.

Loop НЕ агент: агент — чистый (ctx,value)->value,
а планирование/lock/dry/бюджет — здесь. tick(now) отделён от исполнения → тестируемо.

Демон (run_forever → launch) исполняет джобы параллельно, каждую в своём потоке `job:<имя>`:
долгая джоба (fix-pipeline ждёт сборку час) не держит чат и остальные. Джоба ещё идёт —
повторно не стартует (слот пропущен). Фоновых одновременно не больше max_concurrency
(`loop.max_concurrency`); чат-джобы (`loop.priority_jobs`) в лимит не входят и ходы модели берут
вне очереди (core/slots). Ходов модели одновременно — `loop.model_slots`, сколько бы джоб ни шло.
`tick` — синхронный однократный прогон (cli tick, тесты).
"""

from __future__ import annotations

import json
import signal
import os
import threading
import time
from dataclasses import dataclass, field

from ..core import registry, slots
from .lock import job_lock
from .triggers import AfterTrigger, DailyTrigger, ManualTrigger, build_trigger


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
    interrupted: set = set()  # джобы, прерванные прошлым процессом (cli daemon)
    def __init__(
        self,
        jobs: list[Job],
        runner,
        log,
        lock_dir: str | None = None,
        max_concurrency: int = 4,
        priority_jobs=("chat", "gitlab-chat"),
    ):
        self.jobs = jobs
        self.runner = runner
        self.log = log
        self.lock_dir = lock_dir
        self.max_concurrency = max(1, int(max_concurrency or 1))
        self.priority_jobs = set(priority_jobs or ())
        self._stop = False
        self._mu = threading.Lock()
        self._running: dict[str, threading.Thread] = {}  # имя джобы → её живой поток
        self._finished: list = []  # RunOutcome завершившихся потоков (забирает launch)

    CATCH_UP_S = 6 * 3600  # пропущенный daily догоняем, если слот был не раньше 6 ч назад

    def _plan(self, now: float):
        first = not getattr(self, "_planned", False)
        self._planned = True
        for j in self.jobs:
            if j._next is None:
                j._next = j.trigger.next_after(now)
                if first and self._missed(j, now):
                    j._next = now
                    self.log.info(f"loop: {j.name} — слот пропущен (демон был остановлен), догоняю")
                elif first and j.name in self.interrupted and not isinstance(j.trigger, ManualTrigger):
                    # 26.11 (ревью сессий): рестарт обрывал долгие джобы (node-health/backlog — по 75 мин) и они ждали
                    # следующего слота (до суток); прерванная прошлым процессом — сразу
                    j._next = now
                    self.log.info(f"loop: {j.name} — прервана прошлым процессом, запускаю сразу")

    def _missed(self, j, now: float) -> bool:
        """O3: daily-слот прошёл, пока демон стоял, — прогона джобы после слота в ledger нет."""
        if not isinstance(j.trigger, DailyTrigger):
            return False
        led = getattr(self.runner, "ledger", None)
        if led is None:
            return False
        slot = j.trigger.last_slot(now)
        if now - slot > self.CATCH_UP_S:
            return False
        rows = led._q("SELECT MAX(started) AS t FROM runs WHERE job=?", (j.name,))
        last = rows[0]["t"] if rows else None
        return last is None or float(last) < slot

    def paused(self) -> bool:
        """Пауза без остановки контейнера: файл PAUSE рядом с ledger (`touch var/PAUSE` / `rm var/PAUSE`).
        Новые джобы не начинаются, начатые доводятся до конца; после снятия — догоняют пропущенные слоты."""
        led = getattr(self.runner, "ledger", None)
        path = os.path.join(os.path.dirname(getattr(led, "path", "") or ""), "PAUSE") if led is not None else ""
        on = bool(path) and os.path.exists(path)
        if on != getattr(self, "_was_paused", False):
            self._was_paused = on
            self.log.info("loop: ПАУЗА (var/PAUSE) — новые джобы не начинаю" if on else "loop: пауза снята")
        return on

    def due(self, now: float) -> list[Job]:
        self._plan(now)
        if self.paused():
            return []
        return [j for j in self.jobs if j._next is not None and j._next <= now]

    def tick(self, now: float) -> list:
        """Исполнить все due-job'ы; вернуть список RunOutcome. Событийно дёрнуть after-цепочки."""
        outcomes = []
        for j in self.due(now):
            if self._stop:
                # пришёл сигнал останова — новые джобы тика не начинаем (иначе stop ждёт весь тик:
                # ревью + gitlab-comments + fix-pipeline со сборкой — и упирается в час docker stop)
                self.log.info(f"loop: останов — {j.name} не начинаю")
                break
            out = self._dispatch(j, now)
            if out is not None:  # None — тик пропущен (лок занят, корп-сеть лежит)
                outcomes.append(out)
            # перепланировать СТРОГО после текущего момента (не зациклиться на слоте)
            j._next = j.trigger.next_after(now + 1e-6)
        # after-цепочки: job'ы, слушающие финиш отработавших
        finished = {o.name for o in outcomes if o.status in ("ok", "partial")}
        for j in self.jobs:
            if self._stop:
                break
            if isinstance(j.trigger, AfterTrigger) and j.trigger.job in finished:
                out = self._dispatch(j, now)
                if out is not None:
                    outcomes.append(out)
        return outcomes

    # --- параллельный режим (демон) --------------------------------------------------------
    def running(self) -> list[str]:
        with self._mu:  # запись снимает сам поток в конце (до старта is_alive ещё False)
            return list(self._running)

    def _collect(self) -> list:
        """Забрать итоги завершившихся потоков."""
        with self._mu:
            done, self._finished = self._finished, []
        return done

    def _start(self, job: Job, now: float) -> bool:
        """Запустить джобу в своём потоке. False — не запущена (ещё идёт / лимит фоновых)."""
        high = job.name in self.priority_jobs
        with self._mu:
            alive = set(self._running)
            if job.name in alive:
                return False
            if not high and len(alive - self.priority_jobs) >= self.max_concurrency:
                return False

            def body():
                out = None
                try:
                    with slots.priority(high):  # ходы модели чат-джобы — вне очереди
                        out = self._dispatch(job, now)
                except Exception as e:  # noqa: BLE001 — Runner ловит сам; это сбой обвязки
                    self.log.error(f"loop: {job.name} упал вне Runner: {type(e).__name__}: {e}")
                finally:
                    with self._mu:
                        if out is not None:
                            self._finished.append(out)
                        if self._running.get(job.name) is threading.current_thread():
                            del self._running[job.name]

            t = threading.Thread(target=body, name=f"job:{job.name}")
            self._running[job.name] = t
            self.__dict__.setdefault("_t0", {})[job.name] = now
            t.start()  # под замком: wait() не увидит не стартовавший поток
        return True

    DAILY_RETRY_S, DAILY_RETRIES, DAILY_NET_RETRIES = 1800, 3, 16

    def _retry_daily(self, outcomes: list, now: float) -> None:
        """Ежедневная джоба упала — повтор через 30 мин (до 3 раз за день): 20–23.11 дайджест 4 дня подряд падал
        (переполнение, таймаут Jira в сетевом окне) и ждал следующего утра (ревью сессий 26.11)."""
        tries = self.__dict__.setdefault("_daily_tries", {})
        for o in outcomes:
            j = next((x for x in self.jobs if x.name == o.name or x.pipeline == o.name), None)
            if j is None or not isinstance(j.trigger, DailyTrigger) or o.status != "error":
                continue
            day = time.strftime("%Y-%m-%d", time.localtime(now))
            if self._corp_down():
                # 27.11 (ревью): NetBird лежит ~09–13 — все 3 повтора попадали в то же окно, день без дайджеста.
                # Пока сеть лежит — повтор не в счёт (до DAILY_NET_RETRIES за день, 8 ч)
                k = (j.name, day, "net")
                if tries.get(k, 0) < self.DAILY_NET_RETRIES:
                    tries[k] = tries.get(k, 0) + 1
                    j._next = now + self.DAILY_RETRY_S
                    self.log.info(f"loop: {j.name} упал при лежащей корп-сети — повтор через {self.DAILY_RETRY_S // 60} мин")
                    continue
            n = tries.get((j.name, day), 0)
            if n < self.DAILY_RETRIES:
                tries[(j.name, day)] = n + 1
                j._next = now + self.DAILY_RETRY_S
                self.log.info(f"loop: {j.name} упал — повтор через {self.DAILY_RETRY_S // 60} мин ({n + 1}/{self.DAILY_RETRIES})")

    HUNG_S = 4 * 3600  # task.run — до 2–3 ч; дольше — похоже на зависание (flock без таймаута, сеть)

    def _check_hung(self, now: float) -> None:
        """27.11 (ревью): дедлайна у джобы нет — 4 зависших фоновых останавливали всю фоновую работу молча (chat пишет
        в лог каждую минуту — сторож «лог молчит» не срабатывал, selfcheck не стартовал). Раз на прогон — строка в канал."""
        t0s, warned = self.__dict__.get("_t0", {}), self.__dict__.setdefault("_hung_warned", set())
        for name in self.running():
            t0 = t0s.get(name)
            if t0 is None or now - t0 < self.HUNG_S or (name, t0) in warned:
                continue
            warned.add((name, t0))
            text = f"❗ джоба {name} идёт {round((now - t0) / 3600, 1)} ч — похоже, зависла (перезапуск: deploy/restart.sh --now)"
            self.log.warn(f"loop: {text}")
            try:
                ctx = self.runner.ctx_factory("hung", False)
                mm, target = getattr(ctx.services, "mattermost", None), ctx.settings.get("notify.channel")
                if mm and target:
                    mm.post(target, text)
            except Exception as e:  # noqa: BLE001 — предупреждение вторично
                self.log.warn(f"loop: предупреждение о зависании не доставлено ({type(e).__name__})")

    def launch(self, now: float) -> tuple[list[str], list]:
        """Тик демона: due-джобы — по потокам, не дожидаясь. → (запущенные, итоги завершившихся
        с прошлого тика). После сигнала останова запускает только чат-джобы (priority_jobs): пока доделывается
        фоновая (gitlab-comments со сборкой — до часа), чат отвечает (20.11: «@qwen» висел 30 мин)."""
        outcomes = self._collect()
        self._retry_daily(outcomes, now)
        self._check_hung(now)
        started = []
        for j in self.due(now):
            if self._stop and j.name not in self.priority_jobs:
                continue
            if j.name in self.running():
                # прошлый прогон ещё идёт — этот слот пропускаем (не копим очередь прогонов)
                j._next = j.trigger.next_after(now + 1e-6)
                continue
            if self._start(j, now):
                started.append(j.name)
                j._next = j.trigger.next_after(now + 1e-6)
            # иначе лимит фоновых занят — джоба остаётся due и стартует, когда место освободится
        # after-цепочки: по успешному финишу слушаемой джобы
        finished = {o.name for o in outcomes if o.status in ("ok", "partial")}
        for j in self.jobs:
            if self._stop:
                break
            if isinstance(j.trigger, AfterTrigger) and j.trigger.job in finished and self._start(j, now):
                started.append(j.name)
        return started, outcomes

    def wait(self, poll: float = 60.0) -> list:
        """Дождаться всех запущенных потоков (останов); раз в poll — какие ещё идут."""
        while True:
            with self._mu:
                alive = list(self._running.values())
            if not alive:
                return self._collect()
            self.log.info("loop: жду завершения " + ", ".join(t.name for t in alive))
            alive[0].join(poll)

    # без корп-сети работают: проверка сети, самопроверка, чат (MM — свой сбой), ежедневные отчёты (их тик не повторится)
    NET_FREE = {"netcheck", "selfcheck", "chat", "events"}

    def _net_down(self, job: Job) -> bool:
        """Корп-сеть лежит (netcheck.state) — интервальной джобе с GitLab/Jira тик пропускаем: 19–26.11 NetBird падал
        каждый день ~09–13, и ~290 прогонов за неделю ушли в `urlopen timed out` (ревью сессий, п.60)."""
        ledger = getattr(self.runner, "ledger", None)
        if ledger is None or job.pipeline in self.NET_FREE or job.name in self.NET_FREE:
            return False
        if type(job.trigger).__name__ != "IntervalTrigger":
            return False
        return self._corp_down()

    def _corp_down(self) -> bool:
        """netcheck сказал: корп-сеть лежит (GitLab/Jira недоступны)."""
        ledger = getattr(self.runner, "ledger", None)
        try:
            st = json.loads(ledger.get_state("netcheck.state", "") or "{}") if ledger is not None else {}
        except (ValueError, TypeError):
            return False
        return st.get("ok") is False

    def _dispatch(self, job: Job, now: float):
        if self._net_down(job):
            if not getattr(self, "_net_noted", {}).get(job.name):
                self.log.info(f"loop: {job.name} — корп-сеть недоступна (netcheck), пропускаю тики до восстановления")
                self.__dict__.setdefault("_net_noted", {})[job.name] = True
            return None
        getattr(self, "_net_noted", {}).pop(job.name, None)
        agent = registry.resolve(job.pipeline)
        self.log.info(f"tick: job={job.name} pipeline={job.pipeline} dry={job.dry_run}")
        run = lambda: self.runner.run(agent, value=job.params, dry_run=job.dry_run, job=job.name)
        if self.lock_dir:
            try:
                # по имени ПАЙПЛАЙНА: `orc run fix_pipeline` и джоба fix-pipeline лочат одно (ревью кода, H7); джобы
                # одного пайплайна с разными params — разные локи (ревью 26.11: task-watch-mine ждал task-watch-aw)
                key = job.pipeline
                if job.params:
                    import hashlib

                    key += "-" + hashlib.sha1(json.dumps(job.params, sort_keys=True).encode()).hexdigest()[:8]
                with job_lock(self.lock_dir, key):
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
        self.log.info(
            f"loop: старт, {len(self.jobs)} джоб(ы), tick={tick_interval}s, "
            f"фоновых одновременно ≤{self.max_concurrency}, слотов модели {slots.MODEL.size}"
        )
        while not self._stop:
            _started, outs = self.launch(clock())
            ticks += 1
            if outs:
                self.log.info("loop: " + ", ".join(f"{o.name}={o.status}" for o in outs))
            if max_ticks is not None and ticks >= max_ticks:
                break
            if stop_after is not None and (clock() - start) >= stop_after:
                break
            sleep(tick_interval)
        # останов: новых фоновых не начинаем, начатые доделываем (поток — не прерываем посреди push);
        # чат-джобы тем временем тикают как обычно
        if self._stop and set(self.running()) - self.priority_jobs:
            busy = ", ".join(sorted(set(self.running()) - self.priority_jobs))
            self.log.info(f"loop: останов — доделываю {busy}; чат работает")
            while set(self.running()) - self.priority_jobs:
                _started, outs = self.launch(clock())
                if outs:
                    self.log.info("loop: " + ", ".join(f"{o.name}={o.status}" for o in outs))
                sleep(tick_interval)
        outs = self.wait()
        if outs:
            self.log.info("loop: " + ", ".join(f"{o.name}={o.status}" for o in outs))
        self.log.info(f"loop: остановлен после {ticks} тиков")
