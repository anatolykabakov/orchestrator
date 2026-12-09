"""Профиль функции ADAS (TSR, TLR, SEA, BLIS, DMS, ACC/DA, …) — из конфига config/node_health/fn_<имя>.json.

Требования — SRS в репо adas/sys/architecture/reqs; критерий каждого — данные конфига по сигналам бега
(core/services/bags/signals: имя сигнала = имя поля MQTT vehicle_api.proto / CAN ADCU). Виды проверок:

- never:   {"kind": "never", "cond": P, "for_ms": N}            — P не держится дольше N мс;
- implies: {"kind": "implies", "if": P, "then": Q, "after_ms": N} — когда P держится ≥ N мс, должно быть Q;
- no_transition: {"kind": "no_transition", "sig": S, "from": [...], "to": [...]} — прямой смены S из from в to нет;
- scope:   P (необязательно)                                     — когда требование применимо (вне — не считаем).

Предикат P: {"sig": имя, "op": "==|!=|in|not_in|>|>=|<|<=", "value": …} | {"all": [P…]} | {"any": [P…]} | {"not": P}.
Метрики проверки <req>#<n>: violations (окон нарушения), viol_ms, support_ms — сколько мс проверка реально
проверяла (never: условие известно; implies: if держится и then известно; no_transition: значение известно).
Значение сигнала старше 2 с — неизвестно (момент не считается); сигналы, которые MQTT шлёт только по изменению
(vehicle/…/hardware/*: ремень, передача, педали, ESC/ABS…), держат последнее значение до следующего кадра;
свои — "hold_signals": [...] в конфиге.

Вердикт требования — общий evaluate ядра: нарушено, если violations > 0 при support_ms ≥ min_support_ms.
"""

from __future__ import annotations

from orchestrator import paths

import glob
import json
import os

from orchestrator.agents.node_health.core import GAP_MS, Node

CFG_DIR = os.path.join(paths.ROOT, "config", "node_health")
STALE_MS = 2000
MIN_SUPPORT_MS = 5000


# --- предикаты ---------------------------------------------------------------------------------------------------
def signals_of(p) -> set[str]:
    if not isinstance(p, dict):
        return set()
    if "sig" in p:
        return {p["sig"]}
    out = set()
    for k in ("all", "any"):
        for q in p.get(k) or []:
            out |= signals_of(q)
    if "not" in p:
        out |= signals_of(p["not"])
    return out


def check_signals(c: dict) -> set[str]:
    out = {c["sig"]} if c.get("sig") else set()
    for k in ("cond", "if", "then", "scope"):
        out |= signals_of(c.get(k))
    return out


def holds(p, at) -> bool | None:
    """P на момент: at(сигнал) → значение | None. None — неизвестно (сигнала нет / устарел)."""
    if p is None:
        return True
    if "sig" in p:
        v = at(p["sig"])
        if v is None:
            return None
        op, x = p.get("op", "=="), p.get("value")
        try:
            if op == "==":
                return v == x
            if op == "!=":
                return v != x
            if op == "in":
                return v in x
            if op == "not_in":
                return v not in x
            if op == ">":
                return v > x
            if op == ">=":
                return v >= x
            if op == "<":
                return v < x
            if op == "<=":
                return v <= x
        except TypeError:
            return None
        raise ValueError(f"op {op}")
    if "all" in p:
        rs = [holds(q, at) for q in p["all"]]
        return False if False in rs else None if None in rs else True
    if "any" in p:
        rs = [holds(q, at) for q in p["any"]]
        return True if True in rs else None if None in rs else False
    if "not" in p:
        r = holds(p["not"], at)
        return None if r is None else not r
    raise ValueError(f"предикат {p}")


# --- проверка по ряду моментов -------------------------------------------------------------------------------------
def run_check(c: dict, ts: list[int], at_t) -> dict:
    """Один критерий по моментам ts (объединение кадров сигналов) → {violations, viol_ms, support_ms, windows}.
    at_t(t) → функция at(сигнал) на момент t."""
    kind = c.get("kind")
    scope = c.get("scope")
    windows, support, viol_ms = [], 0, 0
    run_start = None  # начало удержания P (never: cond; implies: if)
    last_v = None  # no_transition: прошлое значение сигнала
    bad_start = bad_last = None
    prev = None
    for t in ts:
        dt = (t - prev) if prev is not None else 0
        gap = prev is not None and dt > max(GAP_MS, int(c.get("gap_ms") or STALE_MS))
        prev = t
        at = at_t(t)
        sc = holds(scope, at)
        if gap or not sc:  # разрыв данных / вне применимости — удержания рвутся
            if bad_start is not None:
                windows.append([bad_start, bad_last, 0])
                bad_start = None
            run_start, last_v = None, None
            continue
        # опора — только моменты, где проверка что-то проверяла (24.11: проверка на «вечно неизвестном» сигнале
        # или с ни разу не выполненным if давала «ok» с полной опорой)
        if kind == "never":
            p = holds(c["cond"], at)
            if p is not None and dt:
                support += dt
            if p:
                run_start = t if run_start is None else run_start
                bad = t - run_start >= int(c.get("for_ms") or 0)
            else:
                run_start, bad = None, False
        elif kind == "implies":
            p = holds(c["if"], at)
            if p:
                run_start = t if run_start is None else run_start
                ready = t - run_start >= int(c.get("after_ms") or 0)
                q = holds(c["then"], at) if ready else True
                if ready and q is not None and dt:
                    support += dt
                bad = q is False
            else:
                run_start, bad = None, False
        elif kind == "no_transition":
            # прямой переход сигнала из from в to запрещён (SEA: Failure→Off→Standby вместо Failure→Standby)
            v = at(c["sig"])
            pv = last_v
            last_v = v if v is not None else last_v
            if v is not None and pv is not None and dt:
                support += dt
            bad = v is not None and pv is not None and v != pv and pv in c["from"] and v in c["to"]
            if bad:
                windows.append([t, t, 0])
            continue
        else:
            raise ValueError(f"kind {kind}")
        if bad:
            if bad_start is None:
                bad_start = t
            elif dt:
                viol_ms += dt
            bad_last = t
        elif bad_start is not None:
            windows.append([bad_start, bad_last, 0])
            bad_start = None
    if bad_start is not None:
        windows.append([bad_start, bad_last, 0])
    windows.sort(key=lambda w: (w[0] - w[1], w[0]))
    return {"violations": len(windows), "viol_ms": viol_ms, "support_ms": support, "windows": windows}


# --- профиль -------------------------------------------------------------------------------------------------------
class FunctionNode(Node):
    """Функция из конфига: requirements — из конфига (id, title, ссылка на SRS), критерии — его проверки."""

    needs_motion = False  # SEA, TSR на стоянке — тоже поведение функции
    frame_ms = 250  # MQTT машины ~4 Гц

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.name = cfg["name"]
        self.title = cfg.get("title") or self.name.upper()
        self.enabled = bool(cfg.get("enabled"))
        self.snapshot_metrics = None

    def _checks(self):
        for rid, r in (self.cfg.get("requirements") or {}).items():
            for i, c in enumerate(r.get("checks") or [], 1):
                yield rid, f"{rid}#{i}", c

    def signal_names(self) -> list[str]:
        out = set()
        for _rid, _cid, c in self._checks():
            out |= check_signals(c)
        out |= set(self.cfg.get("info_signals") or [])
        return sorted(out)

    def load(self, ctx, bag: str, motion: dict):
        from orchestrator.core.services.bags.signals import Series, Signals

        sg = Signals(bag)
        names = self.signal_names()
        from orchestrator.core.services.bags import BagError

        try:
            rows, missing = sg.load(names)
        except BagError as e:  # в беге нет топиков функции — бег измерен (пропуск навсегда)
            return f"сигналы не прочитаны ({str(e)[:80]})"
        # сеть/таймаут BagStore — исключение наружу: бег не помечаем и возьмём снова (26.11 ревью: 502 навигатора
        # бегов помечал бег измеренным навсегда)
        core = self.cfg.get("core_signals") or []
        if core and all(n in missing or not rows.get(n) for n in core):
            return f"нет сигналов функции ({', '.join(core)})"
        hold = set(self.cfg.get("hold_signals") or [])
        where = {n: sg.where(n) for n in names}

        def stale(n):  # по изменению (hardware/* MQTT, hold_signals) — держим до следующего кадра
            w = where.get(n)
            return 10**13 if n in hold or (w and "/hardware/" in w[0]) else STALE_MS

        return {"series": {n: Series(r, stale(n)) for n, r in rows.items() if r}, "missing": missing, "where": where}

    def measure(self, data) -> dict:
        ser = data["series"]

        def at_t(t):
            return lambda n: ser[n].at(t) if n in ser else None

        m, windows = {}, {}
        t_start = min((s.t[0] for s in ser.values() if len(s)), default=0)
        for _rid, cid, c in self._checks():
            sigs = check_signals(c)
            if any(n not in ser for n in sigs):
                continue  # нет сигнала в беге — метрик нет → «по записи не считается»
            ts = sorted({t for n in sigs for t in ser[n].t})
            r = run_check(c, ts, at_t)
            m[f"{cid}.violations"] = r["violations"]
            m[f"{cid}.viol_ms"] = r["viol_ms"]
            m[f"{cid}.support_ms"] = r["support_ms"]
            windows[f"{cid}.violations"] = r["windows"]
        info = {}
        for n in self.cfg.get("info_signals") or []:
            if n in ser:
                vals = {}
                s = ser[n]
                for a, b, v in zip(s.t, s.t[1:] + [s.t[-1]], s.v):
                    vals[str(v)] = vals.get(str(v), 0) + (b - a)
                tot = sum(vals.values()) or 1
                info[n] = {k: round(v / tot, 3) for k, v in sorted(vals.items(), key=lambda x: -x[1])[:6]}
        return {"metrics": m, "windows": windows, "t_start": t_start, "info": info, "missing": data["missing"]}

    def requirements(self, ctx) -> list[dict]:
        out = []
        for rid, r in (self.cfg.get("requirements") or {}).items():
            checks = []
            for i, c in enumerate(r.get("checks") or [], 1):
                cid = f"{rid}#{i}"
                checks.append(
                    {
                        "metric": f"{cid}.violations",
                        "op": "<=",
                        "value": 0,
                        "support": [f"{cid}.support_ms", int(c.get("min_support_ms") or MIN_SUPPORT_MS)],
                    }
                )
            out.append(
                {
                    "id": rid,
                    "title": r.get("title", ""),
                    "status": r.get("status", ""),
                    "check": "dataset",
                    "criterion": {"checks": checks},
                    "deviation": r.get("deviation") or {},
                }
            )
        return out

    def overlay(self, ctx) -> dict:
        return {}

    def describe(self, metric: str) -> str:
        cid = metric.rsplit(".", 1)[0]
        for _rid, c_id, c in self._checks():
            if c_id == cid:
                return c.get("desc", "")
        return ""

    def snapshot(self, data, window: list) -> dict:
        ser = data["series"]
        t = window[0]
        return {
            "t0": window[0],
            "t1": window[1],
            "suspect": False,
            "signals": {n: (s.at(t) if len(s) else None) for n, s in ser.items()},
        }

    def info_line(self, r: dict) -> str:
        parts = []
        for n, dist in (r.get("info") or {}).items():
            parts.append(f"{n}: " + ", ".join(f"{k} {int(v * 100)}%" for k, v in dist.items()))
        miss = r.get("missing") or []
        if miss:
            parts.append(f"нет в беге: {', '.join(miss[:6])}")
        return "\n".join(parts)


def load_functions() -> list[FunctionNode]:
    out = []
    for p in sorted(glob.glob(os.path.join(CFG_DIR, "fn_*.json"))):
        try:
            with open(p, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            continue
        if cfg.get("name"):
            out.append(FunctionNode(cfg))
    return out


for _fn in load_functions():
    from orchestrator.agents.node_health.core import NODES

    NODES[_fn.name] = _fn
