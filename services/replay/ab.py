"""replay.ab — A/B: запись против live на двух стендах, фоновые задания, проверка фикса MR по бэгу."""

from __future__ import annotations
import csv
import datetime as dt
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from orchestrator.services.bags import BagError, BagStore, fmt_ms, parse_time
from orchestrator.services.replay.table import (  # noqa: F401 — аналитика таблицы прогона (replay/table)
    _pick,
    _short,
    _FUNCS,
    _FORMULA,
    _split_cols,
    _resolve_col,
    _compile,
    _formulas,
    _window,
    SPAN_GAP_S,
    _over,
    _col_stats,
    _fmt_over,
    _fmt_stats,
    _on_grid,
    _fmt_diff,
)
from orchestrator.services.replay.common import FOCUS, RUNS, STANDS, TRIGGERS, _alive, _host_path, node_flags  # noqa: F401
from orchestrator.services.replay.stand import _lock_of, _replay_ref, stand  # noqa: F401
from orchestrator.services.replay.run import run  # noqa: F401
from orchestrator.services.replay.results import column_stats, diff  # noqa: F401


# --- A/B ---------------------------------------------------------------------------------------
def _same(x: dict, y: dict) -> bool:
    if not x.get("n") or not y.get("n"):
        return x.get("n", 0) == y.get("n", 0)
    if x.get("cat") and y.get("cat"):
        return x["mode"] == y["mode"]
    return abs(x["med"] - y["med"]) <= max(0.3, 0.1 * abs(y["med"]))


def ab(
    root,
    bag: str,
    t0: str,
    t1: str,
    a: str,
    b: str,
    live: str,
    columns: str = "",
    lead_s: float = 15.0,
    rrd: bool = False,
    calib: str = "",
    over: float | None = None,
) -> str:
    mods = [m.strip() for m in live.split(",") if m.strip()]
    if not mods:
        return "❗ live: какую ноду проверяем (флаг node_run_config стенда: lmb, localization, tsr, sea, …) — она вживую, остальное из записи"
    columns = columns or ",".join(FOCUS.get(m, "") for m in mods)
    if not columns.strip(","):
        return (
            f"❗ columns: какие колонки сравнивать для {live} — колонки выхода ноды в CSV прогона "
            "(replay_read по прогону покажет заголовок); для lmb / localization есть по умолчанию"
        )
    runs = {}
    for label, sid, lv in (("запись", a, ""), ("A", a, live), ("B", b, live)):
        s = run(root, sid, bag, t0, t1, lv, lead_s=lead_s, rrd=rrd and label != "запись", calib=calib)
        rid = re.match(r"прогон (\S+):", s)
        if not rid or "❗" in s:
            # 27.11 (ревью): ❗ — признак «не дошло до итога» для bg_state (иначе ранняя ошибка шла модели как готовое)
            return f"❗ {label}: {s.removeprefix('❗ ')}"
        runs[label] = rid.group(1)
    st = {k: column_stats(v, columns, t0, t1, over) for k, v in runs.items()}
    cols = list(st["A"])
    lines = [
        f"A/B {bag} {t0}–{t1}; live: {live}; A={a}, B={b}",
        "  запись — стенд A без live-модулей: их выход из бэга",
        "",
    ]
    lines.append("| колонка | запись | A | B |")
    lines.append("|---|---|---|---|")
    gate_bad, moved = [], []
    for c in cols:
        r_, a_, b_ = st["запись"].get(c, {}), st["A"].get(c, {}), st["B"].get(c, {})
        lines.append(f"| {c} | {_fmt_stats(r_)} | {_fmt_stats(a_)} | {_fmt_stats(b_)} |")
        if r_.get("n") and not _same(a_, r_):
            gate_bad.append(c)
        if not _same(b_, a_):
            moved.append(c)
    lines.append("")
    rec_cols = [c for c in cols if st["запись"].get(c, {}).get("n")]
    if not rec_cols:
        lines.append("❗ гейт: в записи этих колонок нет — сверить A с машиной не по чему")
    elif gate_bad:
        lines.append(
            f"❗ гейт не пройден: A не повторяет запись по {', '.join(gate_bad)} — стенд воспроизводит не то, "
            "что было на машине; вывод по B ненадёжен (сверь пины A с паспортом бэга, live, окно)"
        )
    else:
        lines.append(f"✓ гейт: A повторяет запись по {', '.join(rec_cols)}")
    dormant = [
        f"{text} (A и B)"
        for mask, (idle, text) in TRIGGERS.items()
        for c in cols
        if c.removesuffix("/value").endswith(mask)
        and all(st[k].get(c, {}).get("n") and idle(st[k][c]) for k in ("A", "B"))
    ]
    if dormant:
        lines.append(
            "❗ условие не воспроизвелось: " + "; ".join(dormant) + " — совпадение B с A ничего не доказывает, "
            "нужно окно, где это происходит"
        )
    lines.append(f"B отличается от A (медианы): {', '.join(moved)}" if moved else "B не отличается от A по медианам")
    if over is not None:
        lines += _over_lines(st, cols, over)
    lines.append("")
    lines.append("Покадрово B против A:")
    lines += [f"- {c}: {_fmt_diff(d)}" for c, d in diff(runs["A"], runs["B"], columns, t0, t1).items()]
    lines.append("прогоны: " + ", ".join(f"{k}={v}" for k, v in runs.items()) + " — детали replay_stats/replay_read")
    for k in ("A", "B"):
        files = [str(_host_path(RUNS / runs[k] / f)) for f in ("out.rrd", "out.csv") if (RUNS / runs[k] / f).exists()]
        lines.append(f"  {k} для глаз: " + ", ".join(files))
    return "\n".join(lines)


def _over_lines(st: dict, cols: list[str], thr: float) -> list[str]:
    """Превышения порога по запись / A / B — критерий тикета («изгиб ≤ 0.3 м»): меньше ли их в B, чем в A."""
    out = ["", f"Превышения |x|>{thr:g} (кадров; худший):"]
    for c in cols:
        cell = {k: st[k].get(c, {}) for k in ("запись", "A", "B")}
        if not any("thr" in x for x in cell.values()):
            continue
        n = {k: x.get("n_over") for k, x in cell.items() if "thr" in x}
        a, b = n.get("A"), n.get("B")
        if a is None or b is None:
            verdict = ""
        elif b == a:
            verdict = " — B как A"
        elif b < a:
            verdict = f" — в B меньше ({a}→{b})"
        else:
            verdict = f" — ❗ в B больше ({a}→{b})"
        parts = [
            f"{k} {x['n_over']}" + (f" ({x['worst']:+.2f})" if x.get("n_over") else "")
            for k, x in cell.items()
            if "thr" in x
        ]
        out.append(f"- {c}: " + ", ".join(parts) + verdict)
        for k in ("A", "B"):
            if cell[k].get("spans"):
                out.append(f"    {k}: " + _fmt_over(cell[k], spans=4))
    return out


# --- A/B в фоне ---------------------------------------------------------------------------------
# Шесть окон A/B — 20–30 мин: синхронный вызов MCP упирается в таймаут хода модели. Задание в фоне, итог —
# replay_ab_status (файл ab-<id>.txt рядом с прогонами).
def ab_start(root, **kw) -> str:
    import sys

    RUNS.mkdir(parents=True, exist_ok=True)
    # то же задание уже идёт (рунбук велит «повтори fix_check») — не второй фон: два задания перезапускали прогон
    # «запись» с тем же id, пока первое читало его CSV (ревью 26.11)
    for f in RUNS.glob("ab-*.json"):
        try:
            same = json.loads(f.read_text()).get("kw") == json.loads(json.dumps(kw))
        except (OSError, ValueError):
            continue
        if same and _alive(RUNS / f"{f.stem}.pid"):
            return f"A/B с этими параметрами уже идёт: задание {f.stem}. Итог: replay_ab_status job={f.stem}"
    jid = "ab-" + hashlib.sha1(json.dumps(kw, sort_keys=True).encode() + str(time.time()).encode()).hexdigest()[:8]
    (RUNS / f"{jid}.json").write_text(json.dumps({"root": str(root), "kw": kw, "started": time.time()}))
    env = {**os.environ, "PYTHONPATH": os.path.expanduser("~/atom")}
    with open(RUNS / f"{jid}.log", "w") as log:
        p = subprocess.Popen(
            [sys.executable, "-c", f"from orchestrator.services.replay import tool as R; R._ab_job({jid!r})"],
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
    (RUNS / f"{jid}.pid").write_text(str(p.pid))
    w = kw.get("t0", ""), kw.get("t1", "")
    return (
        f"A/B запущен в фоне: задание {jid} ({kw.get('bag')} {w[0]}–{w[1]}, a={kw.get('a')}, b={kw.get('b')}); "
        "три прогона — минуты на окно. Итог: replay_ab_status job=" + jid
    )


def _ab_job(jid: str):
    spec = json.loads((RUNS / f"{jid}.json").read_text())
    try:
        text = ab(spec["root"], **spec["kw"])
    except Exception as e:  # noqa: BLE001 — итог задания, а не падение фона
        text = f"❗ A/B упал: {type(e).__name__}: {e}"
    (RUNS / f"{jid}.txt").write_text(text)


def ab_status(jid: str) -> str:
    out = RUNS / f"{jid}.txt"
    if out.exists():
        return out.read_text()
    meta = RUNS / f"{jid}.json"
    if not meta.exists():
        have = sorted(p.stem for p in RUNS.glob("ab-*.json"))[-10:]
        return f"задания {jid} нет; последние: {', '.join(have) or '—'}"
    spec = json.loads(meta.read_text())
    alive = _alive(RUNS / f"{jid}.pid")
    started = spec.get("started", time.time())
    runs = sorted(
        p.name for p in RUNS.glob(f"*-{spec['kw'].get('bag', '')[4:]}-*") if p.is_dir() and p.stat().st_mtime >= started
    )
    state = "идёт" if alive else "❗ фон завершился без итога (см. лог " + str(RUNS / f"{jid}.log") + ")"
    return f"{jid}: {state}, {int(time.time() - started)} с; готовых прогонов окна: {len(runs)} из 3"


# --- проверка фикса MR по бэгу ----------------------------------------------------------------
LIVE_BY_PKG = {"local_map_builder": "lmb", "turning_assistant": "ta"}  # пакет → live-модуль (если имя другое)


def _live_for(pkg: str, stand_id: str) -> str:
    """live-модуль для пакета MR: явное соответствие или флаг ноды с именем пакета в стенде; '' — не знаю.
    26.11 (ревью): для ldw/blis/tsr… подставлялся lmb — модуль под проверкой брался из записи в A и B,
    и A/B отвечал «B не отличается от A»."""
    if pkg in LIVE_BY_PKG:
        return LIVE_BY_PKG[pkg]
    try:
        flags = node_flags(json.loads((STANDS / stand_id / "config/node_run_config.json").read_text()))
    except (OSError, ValueError):
        return ""
    return pkg if pkg in flags else ""


def fix_check(
    root,
    mr: str,
    bag: str,
    t0: str,
    t1: str,
    with_pins: str = "",
    live: str = "",
    columns: str = "",
    rrd: bool = False,
    over: float | None = None,
) -> str:
    """Фикс MR модуля на окне бэга одним вызовом: A — сборка ADCU с головы master (lock@adcu), B — то же +
    пакет, опубликованный пайплайном MR (pkg@mr-N) и with_pins (зависимости фикса: «adas-spec@mr-129»).
    Стенды не готовы — запускает сборку и говорит повторить; готовы — A/B в фоне (id задания)."""
    from orchestrator.services import facts

    proj, _, iid = mr.strip().rpartition("!")
    pkgs = facts.packages()
    pkg = next((k for k, v in pkgs.items() if v == proj), "")
    if not pkg and proj and "/" not in proj:
        # короткая форма «navigation!426» / «local_map_builder!195» — имя пакета или репы (ревью 26.11: модель
        # в 3 из 4 сессий звала с коротким mr и тратила ход на ошибку)
        pkg = next((k for k, v in pkgs.items() if proj in (k, v.rsplit("/", 1)[-1])), "")
    if not pkg or not iid.isdigit():
        known = ", ".join(sorted(pkgs)[:12])
        return (f"{mr}: пакет не определить — нужен MR пакета «group/proj!N» или «пакет!N» (пакеты: {known}); "
                "номер без репы («426») не подходит")
    extra = [p.strip() for p in with_pins.split(",") if p.strip()]
    # 27.11 (ревью): версии replay и лока adcu — одни на A и B и на повторы: раньше каждый stand() брал master заново
    # (мерж в adcu за 5–20 мин сборки — новые стенды, сбой fetch — B на старом replay)
    rspec = next((p for p in extra if p.startswith("replay@")), "") or f"replay@{_replay_ref('replay@master')[1]}"
    lspec = next((p for p in extra if p.startswith("lock@adcu")), "")
    if not lspec:
        _label, path = _lock_of("lock@adcu")
        lspec = f"lock@adcu@{path.stem.rsplit('_', 1)[-1]}"
    extra = [p for p in extra if p not in (rspec, lspec)]
    sa = stand([lspec, rspec], root, bag)
    sb = stand([lspec, rspec, f"{pkg}@mr-{iid}", *extra], root, bag)
    ids = [re.search(r"стенд (s-[0-9a-f]+)", x) for x in (sa, sb)]
    ready = [" готов" in x for x in (sa, sb)]
    if not all(ready) or not all(ids):
        pinned = ",".join([rspec, lspec, *extra])
        return (f"стенды ещё не готовы — повтори replay_fix_check через несколько минут с with={pinned} (те же "
                f"версии — те же стенды):\nA: {sa}\nB: {sb}")
    lv = live or _live_for(pkg, ids[1].group(1))
    if not lv:
        return (f"{mr}: какой модуль запускать вживую для пакета {pkg}, не знаю — укажи live (ноды стенда: "
                f"{', '.join(node_flags(json.loads((STANDS / ids[1].group(1) / 'config/node_run_config.json').read_text())))})")
    return ab_start(
        root,
        bag=bag,
        t0=t0,
        t1=t1,
        a=ids[0].group(1),
        b=ids[1].group(1),
        live=lv,
        columns=columns,
        rrd=rrd,
        over=over,
    )
