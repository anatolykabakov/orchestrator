"""Разработка критериев функций (запуск в контейнере, из /workspace/atom):

  python3 -m orchestrator.agents.care.node_health.dev catalog <бэг> [фильтр]   — сигналы бега: топик, значения enum
  python3 -m orchestrator.agents.care.node_health.dev series <бэг> <сигнал>…   — ряды: доли значений, переходы
  python3 -m orchestrator.agents.care.node_health.dev run <функция> <бэг>…     — прогон вхолостую: метрики, вердикты,
                                                                               окна нарушений со значениями сигналов
Ничего не пишет (ledger, чат).
"""

from __future__ import annotations

import sys
import time


def _ctx():
    from types import SimpleNamespace

    from orchestrator.bootstrap import build_environment

    env = build_environment("/workspace/atom/orchestrator/var", quiet=True, live=True)
    return SimpleNamespace(
        ledger=env.ledger,
        dry_run=True,
        services=env.services,
        settings=env.settings,
        log=SimpleNamespace(info=print, warn=print),
    )


def catalog(bag: str, flt: str = "") -> None:
    from orchestrator.services.bags.signals import Signals

    sg = Signals(bag)
    for n, (t, _f, _d) in sorted(sg.catalog().items()):
        if flt.lower() in (n + t).lower():
            vals = sg.values(n)
            print(f"{n}\t{t.replace('/engineering/adcu/debug/ZMQ/', 'zmq:')}\t{' '.join(vals)[:300]}")


def series(bag: str, names: list[str]) -> None:
    from orchestrator.services.bags.signals import Signals

    sg = Signals(bag)
    rows, missing = sg.load(names)
    if missing:
        print("нет в беге:", missing)
    for n, r in rows.items():
        if not r:
            print(n, "пусто")
            continue
        dur: dict = {}
        tr = []
        for (a, v), (b, _w) in zip(r, r[1:] + [r[-1]]):
            dur[str(v)] = dur.get(str(v), 0) + (b - a)
        for (a, v), (b, w) in zip(r, r[1:]):
            if w != v:
                tr.append((b, v, w))
        tot = sum(dur.values()) or 1
        t0 = r[0][0]
        print(
            f"== {n}: {len(r)} кадров, {(r[-1][0] - t0) / 1000:.0f} с; доли: "
            + ", ".join(f"{k} {v / tot:.1%}" for k, v in sorted(dur.items(), key=lambda x: -x[1])[:8])
        )
        print(f"   переходов {len(tr)}: " + " · ".join(f"+{(b - t0) / 1000:.1f}с {v}→{w}" for b, v, w in tr[:25]))


def run(fn: str, bags: list[str]) -> None:
    from orchestrator.agents.care.node_health import NODES, core

    nd = NODES[fn]
    ctx = _ctx()
    for bag in bags:
        t = time.time()
        r = core.one(ctx, {"bag": bag, "node": fn, "versions": ["dev"], "sha": ""})
        if r.get("skipped"):
            print(bag, "пропуск:", r["skipped"])
            continue
        print(f"== {bag} ({time.time() - t:.0f} с)")
        print(nd.info_line(r))
        for q in r["reqs"]:
            print(f"  {q['verdict']:10} {q['id']} «{q['title'][:60]}»")
            for c in q["checks"]:
                if c[1] != "ok":
                    print(f"      {c[1]}: {c[0]} = {c[2]}")
        for rid, snaps in (r.get("evidence") or {}).items():
            for s in snaps[:3]:
                print(
                    f"   окно {rid}: +{(s['t0'] - r['t_start']) / 1000:.1f}…+{(s['t1'] - r['t_start']) / 1000:.1f} с "
                    f"{core._clock(s['t0'])} UTC {s.get('signals')}"
                )


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[0] == "catalog":
        catalog(a[1], a[2] if len(a) > 2 else "")
    elif a[0] == "series":
        series(a[1], a[2:])
    elif a[0] == "run":
        run(a[1], a[2:])
