"""CLI `orc` (план §12). Команда резолвится через реестр и зовётся agent(ctx, value).

python3 -m orchestrator.cli list
python3 -m orchestrator.cli run status
python3 -m orchestrator.cli run mr_review                  # live (деф.): боевые бэкенды, пишет
python3 -m orchestrator.cli --dry run mr_review            # dry: наружу ничего не пишем
python3 -m orchestrator.cli run gitlab_comments --mr <URL>
python3 -m orchestrator.cli tick                     # один тик Scheduler по jobs.yaml
python3 -m orchestrator.cli daemon                   # демон-планировщик (prod: systemd)
python3 -m orchestrator.cli --dry daemon             # демон, все джобы форсированы в dry
python3 -m orchestrator.cli runs | audit
python3 -m orchestrator.cli health                   # конфиг, GitLab, Jira, MM, модель, демон
python3 -m orchestrator.cli --workdir ~/repos run gitlab_comments --mr <URL>
"""

from __future__ import annotations

import argparse
import os
import sys
import time

from .bootstrap import build_environment, _read
from .core import registry
from .core.settings import parse_yaml
from .runtime import Runner, Scheduler, load_jobs

_HERE = os.path.dirname(__file__)


def _env(args):
    state = args.state or os.path.join(_HERE, "var")
    os.makedirs(state, exist_ok=True)
    gitlab = None
    mrs = getattr(args, "mr", None)
    if mrs:
        from orchestrator.services.gitlab_api.live import GitlabLive

        gitlab = GitlabLive(targets=mrs)
    return build_environment(
        state,
        quiet=args.quiet,
        live=not args.dry or getattr(args, "dry_live", False),
        gitlab=gitlab,
        verbose=getattr(args, "verbose", False),
    )


def cmd_list(args):
    _env(args)  # триггерит registry.load_all
    print("pipelines:", ", ".join(registry.list_pipelines()))
    print("agents:   ", ", ".join(registry.list_agents()))


def cmd_run(args):
    if getattr(args, "fresh", False):  # сессии задач — заново (холодный старт), см. taskctx
        os.environ["ORC_SESSION_FRESH"] = "1"
    if getattr(args, "ticket", None):  # явные тикеты для task.select (как --mr для gitlab_comments)
        os.environ["ORC_TASK__TICKETS"] = ",".join(args.ticket)
    env = _env(args)
    agent = registry.resolve(args.name)
    runner = Runner(env.ctx_factory, env.ledger)
    dry = args.dry or getattr(args, "dry_live", False)
    from .runtime.lock import job_lock

    # live-прогон берёт тот же лок пайплайна, что демон: ручной run не идёт параллельно джобе (ревью кода, H7);
    # dry наружу не пишет — без лока (вхолостую можно гонять рядом с демоном)
    lock = job_lock(os.path.join(os.path.dirname(env.ledger.path), "locks"), args.name) if not dry else None
    if lock:
        try:
            lock.__enter__()
        except RuntimeError as e:
            print(f"не запускаю: {e} — идёт прогон демона")
            return 2
    try:
        out = runner.run(agent, value=None, dry_run=dry, job=args.name)
    finally:
        if lock:
            lock.__exit__(None, None, None)
    print(f"\n== {out.name}: {out.status} (run {out.run_id}) ==")
    val = out.value
    if isinstance(val, dict) and isinstance(val.get("digest"), str):
        print(val["digest"])  # рендер уже готов — печатаем его, не dict-repr
    elif val is not None:
        print(val)


def cmd_tick(args):
    env = _env(args)
    jobs = load_jobs(parse_yaml(_read(os.path.join(_HERE, "config", "jobs.yaml"))))
    runner = Runner(env.ctx_factory, env.ledger)
    sched = Scheduler(jobs, runner, env.log)
    now = args.now if args.now is not None else time.time()
    outcomes = sched.tick(now)
    for o in outcomes:
        print(f"  {o.name:16} -> {o.status}")
    if not outcomes:
        print("  (нет due-job'ов в этот тик; интервальные ждут своего слота)")


def cmd_daemon(args):
    import faulthandler
    import signal

    # стеки всех потоков по `kill -USR1 <pid демона>` → stderr (docker logs): разбор зависаний
    # (15.11: взаимная блокировка локов сессии и репо по replay!64 — без стеков не найти, где)
    faulthandler.register(signal.SIGUSR1, all_threads=True)
    env = _env(args)
    jobs = load_jobs(parse_yaml(_read(os.path.join(_HERE, "config", "jobs.yaml"))))
    if getattr(args, "dry", False):  # деплой-проба: форсим dry по всем джобам
        for j in jobs:
            j.dry_run = True
        env.log.info("daemon: --dry — все джобы форсированы в dry (наружу не пишем)")
    runner = Runner(env.ctx_factory, env.ledger)
    # старт демона: незакрытые прогоны прошлого процесса — оборваны (убит при остановке), не «идут»
    cut = [r["job"] for r in env.ledger._q("SELECT DISTINCT job FROM runs WHERE status='running'")]
    # 27.11 (ревью): прошлый прогон джобы тоже оборван — похоже, она сама валит процесс (OOM): без быстрого старта,
    # иначе restart: always крутит её по кругу
    def _last(j):
        rows = env.ledger._q("SELECT status FROM runs WHERE job=? AND status!='running' ORDER BY started DESC LIMIT 1", (j,))
        return rows[0]["status"] if rows else ""

    twice = {j for j in cut if _last(j) == "interrupted"}
    if twice:
        env.log.warn(f"daemon: {', '.join(sorted(twice))} оборваны два раза подряд — без быстрого старта, по расписанию")
    cut = [j for j in cut if j not in twice]
    stale = env.ledger.close_interrupted()
    if stale:
        env.log.info(f"daemon: {stale} прогон(ов) прошлого процесса помечены interrupted")
    requeued = env.ledger.work_requeue()  # очередь work: незавершённое прошлым процессом — снова в очередь
    if requeued:
        env.log.info(f"daemon: очередь work — {requeued} задач(и) прошлого процесса снова queued")
    state = args.state or os.path.join(_HERE, "var")
    sched = Scheduler(
        jobs,
        runner,
        env.log,
        lock_dir=os.path.join(state, "locks"),
        max_concurrency=env.settings.get("loop.max_concurrency", 4),
        priority_jobs=env.settings.get("loop.priority_jobs", ["chat", "gitlab-chat"]),
    )
    sched.interrupted = set(cut)
    sched.run_forever(tick_interval=args.interval, stop_after=args.stop_after, max_ticks=args.max_ticks)


def cmd_health(args):
    """Здоровье: конфиг, GitLab, Jira, Mattermost, модель, свежесть демона. Код выхода 1 — что-то красное."""
    from .services.health import run_checks
    from .services.identity import settings as _settings

    settings = _settings()
    state = args.state or os.path.join(_HERE, "var")
    res = run_checks(settings, state, stale_after=args.stale)
    for name, ok, detail in res:
        print(f"  {'ok ' if ok else 'FAIL'} {name:11} {detail}")
    sys.exit(0 if all(ok for _, ok, _ in res) else 1)


def cmd_runs(args):
    env = _env(args)
    for r in env.ledger.recent_runs(args.limit):
        print(f"  {r['run_id']} {r['status']:8} job={r['job']} pipeline={r['pipeline']} dry={r['dry_run']}")


def cmd_audit(args):
    env = _env(args)
    run = getattr(args, "run", None)
    rows = env.ledger.audit_for_run(run) if run else env.ledger.recent_audit(args.limit)
    only_llm = getattr(args, "llm", False)
    for a in rows:
        if only_llm and a["action"] != "llm":
            continue
        if run:  # один прогон — печатаем деталь целиком (диалог)
            print(f"=== {a['action']} {a['target']} [{a['status']}] ===\n{a['detail']}\n")
        else:
            print(f"  {a['action']:20} {a['target']:24} {a['status']:7} {a['detail'][:200]}")


def cmd_trace(args):
    """Человекочитаемый транскрипт прогона: промпт → ходы → тулзы → рассуждения → финал."""
    import glob as _g
    import os as _os

    env = _env(args)
    tdir = _os.path.join(_os.path.dirname(env.ledger.path), "traces")
    files = [f for f in _g.glob(_os.path.join(tdir, "*.md")) if not _os.path.basename(f).startswith("dump-")]
    files.sort(key=_os.path.getmtime, reverse=True)
    if args.run:
        hit = [f for f in files if args.run in _os.path.basename(f)]
        if hit:
            print(open(hit[0], encoding="utf-8").read())
            return
        # транскрипта нет (прогон до внедрения traces) — восстанавливаем из аудита
        import sqlite3

        con = sqlite3.connect(env.ledger.path)
        con.row_factory = sqlite3.Row
        r = con.execute(
            "SELECT * FROM runs WHERE run_id LIKE ? ORDER BY started DESC LIMIT 1",
            (args.run + "%",),
        ).fetchone()
        if not r:
            print("прогон не найден:", args.run)
            return
        print(f"# Прогон {r['run_id']} job={r['job']} status={r['status']} " f"detail={r['detail'] or '—'}")
        for a in con.execute(
            "SELECT target, detail FROM audit WHERE run_id=? AND action='llm' " "ORDER BY at",
            (r["run_id"],),
        ):
            print(f"\n=== {a['target']} ===\n{a['detail']}")
        return
    if files:
        print(open(files[0], encoding="utf-8").read())
    else:
        print(f"транскриптов пока нет: {tdir}")


def main(argv=None):
    os.environ.setdefault("ORC_TURN_LOG", "1")  # учёт ходов модели (var/model_turns.jsonl) — только из cli
    p = argparse.ArgumentParser(prog="orc", description="оркестратор агента-программиста (MVP)")
    p.add_argument("--state", help="каталог состояния (деф. <pkg>/var)")
    p.add_argument(
        "--workdir",
        help="рабочая директория: chdir перед запуском (дочерние процессы — "
        "aider/git/verify — и относительные пути будут от неё)",
    )
    p.add_argument(
        "--dry",
        action="store_true",
        help="dry-прогон: вычисляем намерения, наружу ничего не пишем " "(для daemon — форсит dry по всем джобам)",
    )
    p.add_argument(
        "--dry-live",
        action="store_true",
        help="dry на боевых бэкендах: читаем GitLab/Jira, opencode и git работают по-настоящему "
        "(правка в чекауте — патчем в traces и откат), наружу ничего не пишем",
    )
    p.add_argument("--quiet", action="store_true", help="без лог-строк в stderr")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list").set_defaults(fn=cmd_list)

    r = sub.add_parser("run", help="запустить пайплайн/агент")
    r.add_argument("name")
    r.add_argument("--ticket", action="append", help="тикет для task (ADAS-NNNNN, можно несколько)")
    r.add_argument("--mr", action="append", help="URL/ref MR для боевого таргетинга (можно несколько)")
    r.add_argument(
        "--verbose",
        action="store_true",
        help="писать диалог модели (IN/OUT) в audit (status=verbose); смотреть: cli audit",
    )
    r.add_argument(
        "--fresh",
        action="store_true",
        help="не резюмить сессии задач: восстановить контекст заново (холодный старт)",
    )
    r.set_defaults(fn=cmd_run)

    t = sub.add_parser("tick", help="один тик Scheduler по jobs.yaml")
    t.add_argument("--now", type=float, default=None, help="подменить время (для теста)")
    t.set_defaults(fn=cmd_tick)

    dm = sub.add_parser("daemon", help="демон-планировщик: тикает и запускает созревшие джобы")
    dm.add_argument("--interval", type=float, default=1.0, help="сон между тиками, сек")
    dm.add_argument("--stop-after", type=float, default=None, help="остановиться через N сек")
    dm.add_argument("--max-ticks", type=int, default=None, help="остановиться после N тиков")
    dm.set_defaults(fn=cmd_daemon)

    he = sub.add_parser("health", help="проверка: конфиг, GitLab, Jira, MM, модель, свежесть демона")
    he.add_argument("--stale", type=int, default=1800, help="сек без прогонов → демон красный")
    he.set_defaults(fn=cmd_health)
    ru = sub.add_parser("runs")
    ru.add_argument("--limit", type=int, default=20)
    ru.set_defaults(fn=cmd_runs)
    au = sub.add_parser("audit")
    au.add_argument("--limit", type=int, default=20)
    au.add_argument("--run", help="run_id: печатать весь диалог прогона целиком (--verbose)")
    au.add_argument("--llm", action="store_true", help="только записи модели (action=llm)")
    au.set_defaults(fn=cmd_audit)
    tr = sub.add_parser(
        "trace",
        help="транскрипт прогона: промпт, ходы, вызовы тулз, " "рассуждения (свежий или run_id)",
    )
    tr.add_argument("run", nargs="?", help="run_id или префикс; без него — свежайший транскрипт")
    tr.set_defaults(fn=cmd_trace)

    args = p.parse_args(argv)
    if args.workdir:
        if not os.path.isdir(args.workdir):
            p.error(f"--workdir: нет директории: {args.workdir}")
        os.chdir(args.workdir)  # конфиг/var — по-прежнему от _HERE; cwd влияет на дочерние процессы
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
