"""replay.results — результаты прогона: чтение run.json/CSV (с кэшем), колонки и формулы, статистика, сравнение A/B."""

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
from orchestrator.services.replay.common import RUNS, _zone_s  # noqa: F401
from orchestrator.services.replay.run import _abs0, _bag_days  # noqa: F401


# --- чтение CSV --------------------------------------------------------------------------------
_LOADED: dict = {}  # rid → (отпечаток файлов, meta, header, rows): A/B читал каждый CSV 5 раз (60 МБ — 1,1 с и 550 МБ)


def _load(rid: str):
    """Прогон → (meta, header, rows). Повторное чтение того же прогона (stats ×3 и diff ×2 в A/B) — из памяти по
    отпечатку run.json/out.csv; отдаются копии (формулы дописывают колонки в header и строки)."""
    out = RUNS / rid
    try:
        sig = tuple((out / f).stat().st_mtime_ns for f in ("run.json", "out.csv"))
    except OSError:
        sig = None
    hit = _LOADED.get(rid)
    if sig and hit and hit[0] == sig:
        return dict(hit[1]), list(hit[2]), [r[:] for r in hit[3]]
    meta, header, rows = _load_files(rid)
    if sig:
        _LOADED.clear() if len(_LOADED) >= 4 else None
        _LOADED[rid] = (sig, meta, header, rows)
        return dict(meta), list(header), [r[:] for r in rows]
    return meta, header, rows


def _load_files(rid: str):
    out = RUNS / rid
    if not (out / "run.json").exists():
        have = sorted(p.name for p in RUNS.glob("*") if (p / "run.json").exists())[-10:]
        raise BagError(f"прогона {rid} нет; последние: {', '.join(have) or '—'}")
    meta = json.loads((out / "run.json").read_text())
    if meta.get("abs0") is None and (out / "replay.log").exists():
        # прогон до 26.11 с бэгом около полуночи UTC: старт не нашёлся (_bag_days) — досчитываем из его лога;
        # zone в run.json пишется с fb3a98e — у старых берём из бэга
        zone = meta.get("zone")
        if zone is None and meta.get("bag"):
            try:
                from orchestrator.services.bags.read import env_root

                zone = _zone_s(BagStore(env_root()), meta["bag"])
            except Exception:  # noqa: BLE001 — бэга нет локально: досчитать не из чего
                zone = None
        if zone is not None:
            log = (out / "replay.log").read_text(errors="replace")
            lo, hi = meta["t0"] - meta.get("lead", 0) - 120, meta["t1"] + 120
            meta["abs0"] = _abs0(log, _bag_days(lo, hi, zone), zone, (lo, hi))
    with open(out / "out.csv") as f:
        rows = list(csv.reader(f))
    return meta, rows[0] if rows else [], rows[1:]


def _cols(rid: str, columns: str):
    """Прогон + колонки запроса (маски и формулы) → (meta, header, rows, индексы)."""
    meta, header, rows = _load(rid)
    masks, specs = [], []
    for c in _split_cols(columns):
        m = _FORMULA.match(c)
        if m:
            specs.append((m[1], float(m[2] or 0.0), m[3]))
        else:
            masks.append(c)
    names = _formulas(header, rows, specs) if specs else []
    idx = _pick(header, ",".join(masks)) if masks else []
    return meta, header, rows, idx + [header.index(n, len(header) - len(names)) for n in names]


def read(rid: str, columns: str, t0: str = "", t1: str = "", every: int = 1, limit: int = 40) -> str:
    meta, header, rows, idx = _cols(rid, columns)
    if not idx:
        return f"колонок по «{columns}» нет; примеры: " + ", ".join(_short(c) for c in header[1:40:3])
    out, n = [], 0
    for t, r in _window(meta, rows, t0, t1):
        vals = [(header[i], r[i]) for i in idx if i < len(r) and r[i] != ""]
        if not vals:
            continue
        n += 1
        if (n - 1) % max(1, every):
            continue
        out.append(fmt_ms(int(t * 1000)) + "  " + "  ".join(f"{_short(c)}={v}" for c, v in vals))
        if len(out) >= limit:
            out.append(f"… ещё есть (every / сузь окно)")
            break
    return "\n".join(out) or "в окне значений нет"


def column_stats(rid: str, columns: str, t0: str = "", t1: str = "", over: float | None = None) -> dict:
    meta, header, rows, idx = _cols(rid, columns)
    vals = {header[i]: [] for i in idx}
    for t, r in _window(meta, rows, t0, t1):
        for i in idx:
            if i < len(r) and r[i] != "":
                vals[header[i]].append((t, r[i]))
    return {_short(c): _col_stats(v, over) for c, v in vals.items()}


def stats(rid: str, columns: str, t0: str = "", t1: str = "", over: float | None = None) -> str:
    res = column_stats(rid, columns, t0, t1, over)
    if not res:
        return f"колонок по «{columns}» нет"
    lines = []
    for c, st in res.items():
        lines.append(f"{c}: {_fmt_stats(st, spans=5)}")
        if st.get("changes") and len(st["changes"]) > 1:
            lines.append("    смены: " + " ".join(st["changes"][:12]) + (" …" if len(st["changes"]) > 12 else ""))
    return "\n".join(lines)


def _series(rid: str, columns: str, t0: str = "", t1: str = "") -> dict:
    """Колонки прогона → {имя: [(t_abs, value)]} в окне."""
    meta, header, rows, idx = _cols(rid, columns)
    out = {_short(header[i]): [] for i in idx}
    for t, r in _window(meta, rows, t0, t1):
        for i in idx:
            if i < len(r) and r[i] != "":
                try:
                    out[_short(header[i])].append((t, float(r[i])))
                except ValueError:
                    pass
    return out


def diff(run_a: str, run_b: str, columns: str, t0: str = "", t1: str = "", step: float = 0.05) -> dict:
    """Покадрово A против B на общей сетке (шаг step c): непрерывные — corr, rms и max |B−A|; статусы и id —
    доля совпавших кадров и первое расхождение."""
    a, b = _series(run_a, columns, t0, t1), _series(run_b, columns, t0, t1)
    res = {}
    for c in a:
        sa, sb = a[c], b.get(c, [])
        if not sa or not sb:
            res[c] = {"n": 0}
            continue
        lo, hi = max(sa[0][0], sb[0][0]), min(sa[-1][0], sb[-1][0])
        grid = [lo + k * step for k in range(int((hi - lo) / step) + 1)]
        pa, pb = _on_grid(sa, grid), _on_grid(sb, grid)
        pairs = [(g, x, y) for g, x, y in zip(grid, pa, pb) if x is not None and y is not None]
        if not pairs:
            res[c] = {"n": 0}
            continue
        xs, ys = [x for _, x, _ in pairs], [y for _, _, y in pairs]
        cat = len(set(xs) | set(ys)) <= 12 and all(v == int(v) for v in xs + ys)
        d = {"n": len(pairs), "cat": cat}
        if cat:
            same = sum(1 for x, y in zip(xs, ys) if x == y)
            first = next((g for g, x, y in pairs if x != y), None)
            d.update(same=same / len(pairs), first=first)
        else:
            dif = [y - x for x, y in zip(xs, ys)]
            mx, my = statistics.fmean(xs), statistics.fmean(ys)
            sx = sum((x - mx) ** 2 for x in xs) ** 0.5
            sy = sum((y - my) ** 2 for y in ys) ** 0.5
            cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
            k = max(range(len(dif)), key=lambda i: abs(dif[i]))
            d.update(
                corr=cov / (sx * sy) if sx and sy else (1.0 if not any(dif) else 0.0),
                rms=(sum(v * v for v in dif) / len(dif)) ** 0.5,
                max=abs(dif[k]),
                at=pairs[k][0],
                scale=max(abs(v) for v in xs) or 1.0,
            )
        res[c] = d
    return res


def diff_text(run_a: str, run_b: str, columns: str, t0: str = "", t1: str = "") -> str:
    return "\n".join(f"{c}: {_fmt_diff(d)}" for c, d in diff(run_a, run_b, columns, t0, t1).items()) or "колонок нет"
