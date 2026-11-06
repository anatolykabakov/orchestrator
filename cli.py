"""CLI `orc` (план §12). Команда резолвится через реестр и зовётся agent(ctx, value).

    python3 -m orchestrator_mvp.cli list
    python3 -m orchestrator_mvp.cli run status
    python3 -m orchestrator_mvp.cli run mr_review            # dry (деф.)
    python3 -m orchestrator_mvp.cli run mr_review --live     # пишет комменты (в фейк)
    python3 -m orchestrator_mvp.cli run task
    python3 -m orchestrator_mvp.cli tick                     # один тик Scheduler по jobs.yaml
    python3 -m orchestrator_mvp.cli daemon [--live]          # демон-планировщик (prod: systemd)
    python3 -m orchestrator_mvp.cli runs | audit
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
        from .services import GitlabLive
        gitlab = GitlabLive(targets=mrs)
    return build_environment(state, quiet=args.quiet,
                             live=getattr(args, "live", False), gitlab=gitlab,
                             verbose=getattr(args, "verbose", False))


def _value_for(pipeline: str, env):
    """Вход пайплайна: task берёт тикеты In Progress, остальные — None/params."""
    if pipeline == "task":
        return [t for t in env.services.jira.poll() if t["status"] == "In Progress"]
    return None


def cmd_list(args):
    _env(args)  # триггерит registry.load_all
    print("pipelines:", ", ".join(registry.list_pipelines()))
    print("agents:   ", ", ".join(registry.list_agents()))


def cmd_run(args):
    env = _env(args)
    agent = registry.resolve(args.name)
    runner = Runner(env.ctx_factory, env.ledger)
    out = runner.run(agent, value=_value_for(args.name, env),
                     dry_run=not args.write, job=args.name)
    print(f"\n== {out.name}: {out.status} (run {out.run_id}) ==")
    val = out.value
    if isinstance(val, dict) and isinstance(val.get("digest"), str):
        print(val["digest"])                 # рендер уже готов — печатаем его, не dict-repr
    elif val is not None:
        print(val)
    print(f"usage: {env.usage.calls} вызов(ов), ~{env.usage.chars} симв.")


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
    env = _env(args)
    jobs = load_jobs(parse_yaml(_read(os.path.join(_HERE, "config", "jobs.yaml"))))
    if getattr(args, "dry", False):            # деплой-проба: форсим dry по всем джобам
        for j in jobs:
            j.dry_run = True
        env.log.info("daemon: --dry — все джобы форсированы в dry (наружу не пишем)")
    runner = Runner(env.ctx_factory, env.ledger)
    state = args.state or os.path.join(_HERE, "var")
    sched = Scheduler(jobs, runner, env.log, lock_dir=os.path.join(state, "locks"))
    sched.run_forever(tick_interval=args.interval, stop_after=args.stop_after,
                      max_ticks=args.max_ticks)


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
        if run:                                    # один прогон — печатаем деталь целиком (диалог)
            print(f"=== {a['action']} {a['target']} [{a['status']}] ===\n{a['detail']}\n")
        else:
            print(f"  {a['action']:20} {a['target']:24} {a['status']:7} {a['detail'][:200]}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="orc", description="оркестратор агента-программиста (MVP)")
    p.add_argument("--state", help="каталог состояния (деф. <pkg>/var)")
    p.add_argument("--quiet", action="store_true", help="без лог-строк в stderr")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list").set_defaults(fn=cmd_list)

    r = sub.add_parser("run", help="запустить пайплайн/агент")
    r.add_argument("name")
    r.add_argument("--live", action="store_true", help="боевые бэкенды (qwen/aider/gitlab)")
    r.add_argument("--write", action="store_true", help="писать наружу (деф. dry — только намерения)")
    r.add_argument("--mr", action="append", help="URL/ref MR для боевого таргетинга (можно несколько)")
    r.add_argument("--verbose", action="store_true",
                   help="писать диалог модели (IN/OUT) в audit (status=verbose); смотреть: cli audit")
    r.set_defaults(fn=cmd_run)

    t = sub.add_parser("tick", help="один тик Scheduler по jobs.yaml")
    t.add_argument("--now", type=float, default=None, help="подменить время (для теста)")
    t.set_defaults(fn=cmd_tick)

    dm = sub.add_parser("daemon", help="демон-планировщик: тикает и запускает созревшие джобы")
    dm.add_argument("--live", action="store_true", help="боевые бэкенды (qwen/gitlab/jira)")
    dm.add_argument("--dry", action="store_true", help="форсить dry по всем джобам (деплой-проба)")
    dm.add_argument("--interval", type=float, default=1.0, help="сон между тиками, сек")
    dm.add_argument("--stop-after", type=float, default=None, help="остановиться через N сек")
    dm.add_argument("--max-ticks", type=int, default=None, help="остановиться после N тиков")
    dm.set_defaults(fn=cmd_daemon)

    ru = sub.add_parser("runs"); ru.add_argument("--limit", type=int, default=20)
    ru.set_defaults(fn=cmd_runs)
    au = sub.add_parser("audit"); au.add_argument("--limit", type=int, default=20)
    au.add_argument("--run", help="run_id: печатать весь диалог прогона целиком (--verbose)")
    au.add_argument("--llm", action="store_true", help="только записи модели (action=llm)")
    au.set_defaults(fn=cmd_audit)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
