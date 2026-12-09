"""Точка входа демона: `python3 -m orchestrator.cli daemon` (deploy/entrypoint.sh).

Собирает окружение, приводит в порядок следы прошлого процесса и запускает планировщик джоб из config/jobs.yaml.
Проверка здоровья — `python3 -m orchestrator.core.services.health`.
"""

from __future__ import annotations

import argparse
import faulthandler
import os
import signal

from orchestrator.bootstrap import _read, build_environment
from orchestrator.core.settings import parse_yaml
from orchestrator.core.runtime import Runner, Scheduler, load_jobs

_HERE = os.path.dirname(__file__)
STATE = os.path.join(_HERE, "var")


def _recover(env) -> set[str]:
    """Следы прошлого процесса: незакрытые прогоны → interrupted, недоделанная работа → снова в очередь.
    → джобы, которые стоит запустить сразу (их прогон оборвался). Джобу, оборванную два раза подряд, сразу не
    запускаем: похоже, она сама роняет процесс, и рестарт крутил бы её по кругу."""
    cut = {r["job"] for r in env.ledger._q("SELECT DISTINCT job FROM runs WHERE status='running'")}

    def last_status(job):
        rows = env.ledger._q(
            "SELECT status FROM runs WHERE job=? AND status!='running' ORDER BY started DESC LIMIT 1", (job,)
        )
        return rows[0]["status"] if rows else ""

    twice = {j for j in cut if last_status(j) == "interrupted"}
    if twice:
        env.log.warn(f"daemon: {', '.join(sorted(twice))} оборваны два раза подряд — без быстрого старта")
    from orchestrator.agents.events import wake

    for job in sorted(cut):
        back = wake.restore(env.ledger, job)
        if back:
            env.log.info(f"daemon: {job} — события оборванного прогона снова в очереди: {', '.join(back)[:200]}")
    closed = env.ledger.close_interrupted()
    if closed:
        env.log.info(f"daemon: {closed} прогон(ов) прошлого процесса помечены interrupted")
    requeued = env.ledger.work_requeue(max(3, int(env.settings.get("inbox.work_attempts", 2)) + 1))
    if requeued:
        env.log.info(f"daemon: очередь work — {requeued} задач(и) прошлого процесса снова queued")
    return cut - twice


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="python3 -m orchestrator.cli", description="демон оркестратора")
    parser.add_argument("command", choices=["daemon"], help="daemon — запустить планировщик джоб")
    parser.parse_args()
    faulthandler.register(signal.SIGUSR1, all_threads=True)  # `kill -USR1 <pid>` → стеки всех потоков в лог
    os.environ.setdefault("ORC_TURN_LOG", "1")  # учёт ходов модели (var/model_turns.jsonl)
    os.makedirs(STATE, exist_ok=True)
    env = build_environment(STATE, live=True)
    jobs = load_jobs(parse_yaml(_read(os.path.join(_HERE, "config", "jobs.yaml"))))
    restart_now = _recover(env)
    sched = Scheduler(
        jobs,
        Runner(env.ctx_factory, env.ledger),
        env.log,
        max_concurrency=env.settings.get("loop.max_concurrency", 4),
        priority_jobs=env.settings.get("loop.priority_jobs", ["chat", "gitlab-chat"]),
        interrupted=restart_now,
    )
    sched.run_forever()
