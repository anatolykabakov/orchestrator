"""Пригоден ли бег для эксперимента (замер здоровья ноды, проверка до наката) — до тяжёлого скачивания.

23.11: node-health отобрал бы бэг BAG_2026_11_22_18_28_58 (18 мин, pt-1045) и скачал гигабайты полос, а машина
весь бэг стояла: трек по GNSS — 0 м. Две ступени, дешёвая первой:
1. каталог (без скачивания): распакован, не короче `bag_fit.min_s`, сборка не грязная, не ноутбук (реплей);
2. движение по GNSS (скачивается только GNSSInfo, ~1 МБ): длина трека ≥ `bag_fit.min_track_m`, доля секунд в
   движении ≥ `bag_fit.min_moving`. Позиция — ECEF в единицах 0,1 мм (проверено: модуль ≈ 6362 км).
Итог по бэгу кэшируется в ledger (`bag_fit.<бэг>`) — разные джобы не качают и не считают заново.
"""

from __future__ import annotations

import json
import math

GNSS = "/engineering/adcu/debug/ZMQ/GNSSInfo"
DEFAULTS = {"min_s": 300, "min_track_m": 500, "min_moving": 0.3, "skip_vehicles": ["laptop"]}


def _cfg(settings) -> dict:
    return {**DEFAULTS, **((settings.get("bag_fit") or {}) if settings is not None else {})}


def catalog_check(row: dict, settings=None, need_commit: bool = True, min_s: int | None = None) -> str:
    """Строка каталога бег-навигатора → '' (годен) или причина отказа. min_s — свой порог длины (иначе bag_fit.min_s)."""
    c = _cfg(settings)
    if min_s is not None:
        c = {**c, "min_s": min_s}
    if row.get("to_unpack_status") not in (None, "Done"):
        return f"не распакован ({row.get('to_unpack_status')})"
    dur = int(row.get("duration") or 0)
    if dur < int(c["min_s"]):
        return f"короткий: {dur} с < {c['min_s']} с"
    if row.get("adas_dirty"):
        return "сборка с незакоммиченными правками (adas_dirty)"
    veh = str(row.get("vehicle") or "").lower()
    if any(v in veh for v in c["skip_vehicles"]):
        return f"не машина ({row.get('vehicle')}) — реплей"
    if need_commit and not row.get("adas_root_commit"):
        return "коммит прошивки неизвестен"
    return ""


def motion(points: list[tuple[int, float, float, float]]) -> dict:
    """[(мс, x, y, z) в метрах] → {track_m, moving, seconds, max_v}: шаг ~1 с, «в движении» — быстрее 1 м/с."""
    dist, moving, n, max_v, last = 0.0, 0, 0, 0.0, None
    for p in points:
        if last is None or p[0] - last[0] >= 1000:
            if last is not None:
                d = math.dist(p[1:], last[1:])
                v = d / ((p[0] - last[0]) / 1000)
                if v < 80:  # скачок фикса — не движение
                    dist += d
                    moving += v > 1.0
                    max_v = max(max_v, v)
                n += 1
            last = p
    secs = (points[-1][0] - points[0][0]) / 1000 if len(points) > 1 else 0
    return {
        "track_m": round(dist),
        "moving": round(moving / n, 2) if n else 0.0,
        "seconds": round(secs),
        "max_v": round(max_v, 1),
    }


def motion_check(ledger, root: str, bag: str, settings=None) -> tuple[str, dict]:
    """Движение по GNSS → ('' | причина, метрики). Кэш в ledger; GNSS-топика нет / не скачался — причина."""
    key = f"bag_fit.{bag}"
    got = ledger.get_state(key, "") if ledger is not None else ""
    if got:
        d = json.loads(got)
        return d.get("why", ""), d.get("m", {})
    from orchestrator.core.services.bags.read import frames
    from orchestrator.core.services.bags import BagError, BagStore

    c = _cfg(settings)
    try:
        BagStore(root).fetch(bag, [GNSS], window=None, max_bytes=64 << 20)
        pts = []
        for ms, f in frames(root, bag, GNSS):
            x, y, z = f.get("position_x"), f.get("position_y"), f.get("position_z")
            if all(isinstance(v, (int, float)) for v in (x, y, z)) and (x or y or z):
                pts.append((ms, x * 1e-4, y * 1e-4, z * 1e-4))
    except Exception as e:  # noqa: BLE001 — не скачалось/не прочиталось: годность не знаем, кэш не пишем
        why = f"GNSS не прочитан ({type(e).__name__}: {str(e)[:80]})"
        if isinstance(e, BagError) and "нет" in str(e):
            # топика GNSS в беге нет — это свойство бега, не сбой: кэшируем (26.11 ревью: такие беги перебирались
            # каждые 6 ч по 21 разу на ноду и занимали лимит per_run). m={"no_gnss": True} — «причина посчитана»
            if ledger is not None:
                ledger.set_state(key, json.dumps({"why": why, "m": {"no_gnss": True}}, ensure_ascii=False))
            return why, {"no_gnss": True}
        return why, {}
    m = motion(pts) if pts else {"track_m": 0, "moving": 0.0, "seconds": 0, "max_v": 0.0}
    why = ""
    if not pts:
        why = "в GNSSInfo нет позиций"
    elif m["track_m"] < int(c["min_track_m"]):
        why = f"машина почти не ехала: трек {m['track_m']} м < {c['min_track_m']} м (стоит или нет фикса GNSS)"
    elif m["moving"] < float(c["min_moving"]):
        why = f"в движении {int(m['moving'] * 100)}% времени < {int(float(c['min_moving']) * 100)}%"
    if ledger is not None:
        ledger.set_state(key, json.dumps({"why": why, "m": m}, ensure_ascii=False))
    return why, m
