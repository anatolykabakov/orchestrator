"""Replay руками — тот же код, что у инструментов модели (orcbags replay_*): стенды, прогон окна бэга, A/B.

    python -m orchestrator.core.services.replay stands
    python -m orchestrator.core.services.replay stand local_map_builder@mr-195 adas-spec/1.26.10@atom/stable
    python -m orchestrator.core.services.replay run s-78a93c33d1 BAG_2026_09_06_21_13_45 21:20:19 21:20:43 --live lmb
    python -m orchestrator.core.services.replay read <run-id> sim/lmb/host_left_c0 --t0 21:20:30 --t1 21:20:32
    python -m orchestrator.core.services.replay stats <run-id> sim/lmb/host_left_c0
    python -m orchestrator.core.services.replay diff <run-a> <run-b> sim/lmb/host_left_c0
    python -m orchestrator.core.services.replay ab BAG_... 21:20:19 21:20:43 --a <стенд A> --b <стенд B> --live lmb
    python -m orchestrator.core.services.replay ab-status <job-id>
    python -m orchestrator.core.services.replay fix-check adas/…/local_map_builder!195 BAG_... 21:20:19 21:20:43 --live lmb
    python -m orchestrator.core.services.replay prune --days 7 --dry

Стенд = adas/replay + пины модулей (кэш по хешу пинов); сборка стенда долгая — команда возвращает id и пишет,
когда повторить. Бэги — ORC_BAGS_ROOT (по умолчанию ~/atom/bags).
"""

from __future__ import annotations

import argparse
import json
import sys

from orchestrator.core.services.bags.read import env_root


def _out(res) -> None:
    print(res if isinstance(res, str) else json.dumps(res, ensure_ascii=False, indent=1))


def main(argv=None) -> int:
    from orchestrator.core.services.replay import tool as R

    p = argparse.ArgumentParser(
        prog="python -m orchestrator.core.services.replay",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--root", default=env_root(), help="каталог бэгов (ORC_BAGS_ROOT)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("stands", help="собранные стенды")
    s = sub.add_parser("stand", help="собрать/найти стенд по пинам")
    s.add_argument("pins", nargs="+", help="модуль@ref или пакет/версия@канал")
    s.add_argument("--bag", default="", help="бэг — пины adcu по сборке бэга")

    s = sub.add_parser("run", help="прогон окна бэга на стенде")
    for name in ("stand", "bag", "t0", "t1"):
        s.add_argument(name)
    s.add_argument("--live", default="", help="ноды вживую (lmb, localization, …)")
    s.add_argument("--lead", type=float, default=15.0)
    s.add_argument("--tail", type=float, default=2.0)
    s.add_argument("--rrd", action="store_true", help="ещё запись rerun для человека")
    s.add_argument("--calib", default="")

    for name, helptext in (("read", "колонки прогона"), ("stats", "статистика колонок")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("run_id")
        s.add_argument("columns")
        s.add_argument("--t0", default="")
        s.add_argument("--t1", default="")
        if name == "read":
            s.add_argument("--every", type=int, default=1)
            s.add_argument("--limit", type=int, default=40)
        else:
            s.add_argument("--over", type=float, default=None)

    s = sub.add_parser("diff", help="разница колонок двух прогонов")
    s.add_argument("run_a")
    s.add_argument("run_b")
    s.add_argument("columns")
    s.add_argument("--t0", default="")
    s.add_argument("--t1", default="")
    s.add_argument("--step", type=float, default=0.05)

    s = sub.add_parser("ab", help="A/B двух стендов на окне (с гейтом A = запись)")
    for name in ("bag", "t0", "t1"):
        s.add_argument(name)
    s.add_argument("--a", required=True, help="стенд A")
    s.add_argument("--b", required=True, help="стенд B")
    s.add_argument("--live", required=True)
    s.add_argument("--columns", default="")
    s.add_argument("--lead", type=float, default=15.0)
    s.add_argument("--over", type=float, default=None)

    s = sub.add_parser("ab-status", help="статус фонового A/B")
    s.add_argument("job_id")

    s = sub.add_parser("fix-check", help="фикс MR модуля на окне: master vs master+MR")
    for name in ("mr", "bag", "t0", "t1"):
        s.add_argument(name)
    s.add_argument("--with", dest="with_pins", default="", help="доп. пины B")
    s.add_argument("--live", default="")
    s.add_argument("--columns", default="")
    s.add_argument("--over", type=float, default=None)

    s = sub.add_parser("prune", help="удалить старые стенды/прогоны")
    s.add_argument("--days", type=float, default=7.0)
    s.add_argument("--dry", action="store_true")

    a = p.parse_args(argv)
    c = a.cmd
    if c == "stands":
        _out(R.stands())
    elif c == "stand":
        _out(R.stand(a.pins, a.root, a.bag))
    elif c == "run":
        _out(R.run(a.root, a.stand, a.bag, a.t0, a.t1, a.live, a.lead, a.tail, rrd=a.rrd, calib=a.calib))
    elif c == "read":
        _out(R.read(a.run_id, a.columns, a.t0, a.t1, a.every, a.limit))
    elif c == "stats":
        _out(R.stats(a.run_id, a.columns, a.t0, a.t1, a.over))
    elif c == "diff":
        _out(R.diff(a.run_a, a.run_b, a.columns, a.t0, a.t1, a.step))
    elif c == "ab":
        _out(R.ab(a.root, a.bag, a.t0, a.t1, a.a, a.b, a.live, a.columns, a.lead, over=a.over))
    elif c == "ab-status":
        _out(R.ab_status(a.job_id))
    elif c == "fix-check":
        _out(R.fix_check(a.root, a.mr, a.bag, a.t0, a.t1, a.with_pins, a.live, a.columns, over=a.over))
    elif c == "prune":
        _out(R.prune(a.days, a.dry))
    return 0


if __name__ == "__main__":
    sys.exit(main())
