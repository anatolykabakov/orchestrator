"""Перф-трейсы прошивки (perf_stats: на прогон perf.stat.<proc>, perf.rec.fp.<proc>, app_info/{kallsyms,git_info.json})
→ сводка: версия, счётчики perf stat по прогонам и медиана, топ функций perf report (если perf есть).

03.12: Тимур выложил в тред 11 прогонов прошивки с дедупликацией MQTT — модель не могла ни распаковать, ни прочитать
(perf.data — бинарный, perf в контейнере нет, символов atom_app в архиве нет — ядро разворачивается по kallsyms).
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import statistics
import subprocess

_LINE = re.compile(r"^\s*([\d.,]+)\s+(?:msec\s+)?([\w:-]+)")
_ELAPSED = re.compile(r"([\d.]+)\s+seconds time elapsed")


def parse_stat(text: str) -> dict:
    """perf stat → метрики: cpus (загрузка в ядрах), ghz, ipc, cache_miss_pct, ctxsw_s, migr_s, elapsed_s."""
    ev: dict[str, float] = {}
    for ln in text.splitlines():
        m = _LINE.match(ln)
        if m:
            ev.setdefault(m.group(2), float(m.group(1).replace(",", "")))
    el = _ELAPSED.search(text)
    elapsed = float(el.group(1)) if el else 0.0
    out = {"elapsed_s": elapsed}
    clock_ms, cycles = ev.get("task-clock", 0.0), ev.get("cycles", 0.0)
    if clock_ms and elapsed:
        out["cpus"] = clock_ms / 1000 / elapsed
    if clock_ms and cycles:
        out["ghz"] = cycles / (clock_ms * 1e6)
    if cycles and ev.get("instructions"):
        out["ipc"] = ev["instructions"] / cycles
    if ev.get("cache-references") and "cache-misses" in ev:
        out["cache_miss_pct"] = 100 * ev["cache-misses"] / ev["cache-references"]
    if elapsed:
        for k, name in (("ctxsw_s", "context-switches"), ("migr_s", "cpu-migrations")):
            if name in ev:
                out[k] = ev[name] / elapsed
    return out


def _runs(root: str) -> list[tuple[str, str]]:
    """(метка прогона, папка с perf.stat.*): метка — номер прогона в пути (…/3/perf_traces/…), иначе отличающаяся
    часть пути. Одинаковый perf.stat — один прогон (в архиве Тимура и perf_traces.tar, и он же распакованный)."""
    seen, dirs = set(), []
    for d, _, fs in sorted(os.walk(root)):
        stat = next((f for f in sorted(fs) if f.startswith("perf.stat")), "")
        if stat:
            with open(os.path.join(d, stat), "rb") as f:
                body = f.read()
            if body not in seen:
                seen.add(body)
                dirs.append(d)
    parts = [os.path.relpath(d, root).split(os.sep) for d in dirs]
    if len(parts) > 1:
        pre = len(os.path.commonprefix(parts))
        suf = len(os.path.commonprefix([p[::-1] for p in parts]))
        parts = [p[pre : len(p) - suf] or p for p in parts]
    labels = []
    for p in parts:
        nums = [t for t in p if t.isdigit()]
        labels.append("/".join(nums) if nums else "/".join(p) if len(parts) > 1 else ".")
    return sorted(zip(labels, dirs), key=lambda x: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", x[0])])


def _version(root: str) -> str:
    """Версия прошивки из app_info/git_info.json (первый найденный; разные по прогонам — пометка)."""
    seen = []
    for d, _, fs in os.walk(root):
        if "git_info.json" in fs:
            try:
                with open(os.path.join(d, "git_info.json"), encoding="utf-8") as f:
                    info = json.load(f)
            except (OSError, ValueError):
                continue
            r = info.get("root") or {}
            subs = info.get("submodules") or {}
            addon = (subs.get("DEPEND_ATOM_ADDON") or {}).get("commit", "")[:8]
            line = (
                f"adcu_soc_sw {r.get('commit', '')[:8]} «{r.get('message', '')}» ({r.get('author', '')}, "
                f"{r.get('date', '')[:16]}{', DIRTY' if r.get('dirty') else ''})"
                + (f"; atom_addon {addon}" if addon else "")
            )
            if line not in seen:
                seen.append(line)
    if not seen:
        return "версия: app_info/git_info.json не найден"
    return "версия: " + seen[0] + (f" (+ ещё {len(seen) - 1} других версий по прогонам)" if len(seen) > 1 else "")


_COLS = (
    ("cpus", "ядер", 2),
    ("ghz", "ГГц", 2),
    ("ipc", "IPC", 3),
    ("cache_miss_pct", "промах кеша %", 2),
    ("ctxsw_s", "перекл/с", 0),
    ("migr_s", "миграц/с", 0),
    ("elapsed_s", "сек", 1),
)


def _fmt(v, nd) -> str:
    return "—" if v is None else f"{v:.{nd}f}"


def perf_bin() -> str:
    return shutil.which("perf") or next(iter(sorted(glob.glob("/usr/lib/linux-tools/*/perf"))), "")


def report(rec: str, kallsyms: str = "", limit: int = 30, symfs: str = "") -> str:
    """Топ функций perf report (self, dso+sym). Нет perf — пояснение; user-space без символов — пометка."""
    perf = perf_bin()
    if not perf:
        return "perf report: perf в контейнере нет — только счётчики perf stat"
    cmd = [
        perf,
        "report",
        "-i",
        rec,
        "--stdio",
        "--no-children",
        "--sort",
        "dso,sym",
        "-g",
        "none",
        "--percent-limit",
        "0.3",
    ]
    if kallsyms:
        cmd += ["--kallsyms", kallsyms]
    if symfs:
        cmd += ["--symfs", symfs]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    rows = [ln.rstrip() for ln in r.stdout.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not rows:
        return f"perf report: пусто (rc={r.returncode}) {r.stderr[-300:]}"
    unknown = sum(1 for ln in rows if re.search(r"\[\.\]\s+0x[0-9a-f]+", ln))
    note = (
        f"\n  ({unknown} строк user-space — адресами: символов atom_app/библиотек нет; нужен бинарник с отладочной "
        "информацией той же сборки → symfs)"
        if unknown
        else ""
    )
    return f"perf report {os.path.basename(rec)} (self %, топ {limit}):\n" + "\n".join(rows[:limit]) + note


def summary(root: str, rec_run: str = "", limit: int = 30, symfs: str = "") -> str:
    """Сводка по папке распакованных трейсов. rec_run — метка прогона для perf report (пусто — первый)."""
    runs = _runs(root)
    if not runs:
        return f"{root}: perf.stat.* не найден"
    rows = []
    for label, d in runs:
        stat = next(f for f in sorted(os.listdir(d)) if f.startswith("perf.stat"))
        with open(os.path.join(d, stat), encoding="utf-8", errors="replace") as f:
            rows.append((label, parse_stat(f.read())))
    head = "прогон | " + " | ".join(t for _, t, _ in _COLS)
    lines = [_version(root), f"прогонов: {len(rows)} (perf stat процесса)", head]
    for label, m in rows:
        lines.append(f"{label} | " + " | ".join(_fmt(m.get(k), nd) for k, _, nd in _COLS))
    med = {k: statistics.median([m[k] for _, m in rows if k in m]) for k, _, _ in _COLS if any(k in m for _, m in rows)}
    lines.append("медиана | " + " | ".join(_fmt(med.get(k), nd) for k, _, nd in _COLS))
    label, d = next(((lb, dd) for lb, dd in runs if lb == rec_run), runs[0])
    rec = next((os.path.join(d, f) for f in sorted(os.listdir(d)) if f.startswith("perf.rec")), "")
    if rec:
        ks = os.path.join(d, "app_info", "kallsyms")
        lines += ["", f"[прогон {label}] " + report(rec, ks if os.path.exists(ks) else "", limit, symfs)]
    return "\n".join(lines)
