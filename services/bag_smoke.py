"""Смоук бэга заезда одной таблицей (план, этап 2, B2): сборка, DA (сколько рулил, выходы из активного),
скорость, дыры записи, телеметрия, ноды не в норме. Только наблюдения с цифрами — без «работает/сломано».

Раньше первый разбор заезда делался руками (≈ час) или ходом модели по `@qwen проанализируй беги`.
"""

from __future__ import annotations

from collections import Counter

P = "/engineering/adcu/debug/ZMQ/"
DA_ACTIVE = 12  # DA_ACTIVE_CONTROL (DaDebug.da_status)


def _fmt(root: str, bag: str) -> str:
    import json
    from pathlib import Path

    try:
        return str(json.loads((Path(root) / bag / "params.json").read_text()).get("format_version", "?"))
    except (OSError, ValueError):
        return "?"


def smoke(root: str, bag: str, adcu_repo: str = "") -> str:
    from . import bagread
    from .bags import BagStore, build_info

    store = BagStore(root)
    out = []
    try:
        info = build_info(store, bag, adcu_repo)
        keep = [ln for ln in info.splitlines() if ln.startswith(("СБОРКА", "режим DA", "пакеты", bag))]
        out += keep[:4]
    except Exception as e:  # noqa: BLE001
        out.append(f"паспорт не собрался: {type(e).__name__}: {e}")
    have = {t["topic"] for t in store.topics(bag)}
    need = [P + "navigation/DaDebug", P + "navigation_api/ChassisCommand"]
    store.fetch(bag, [t for t in need if t in have])

    try:
        bagread._bag(root, bag)
    except Exception as e:  # noqa: BLE001 — новый формат записи (params format_version 2) старый player_api не открывает
        out.append(f"кадры не читаются: {type(e).__name__}: {e} (формат params "
                   f"v{_fmt(root, bag)}) — нужен свежий player_api")
        return f"Смоук {bag}:\n" + "\n".join(f"- {x}" for x in out)
    if P + "navigation/DaDebug" in have:
        st, speed, ts = [], [], []
        for ms, f in bagread.frames(root, bag, "navigation/DaDebug"):
            try:
                st.append(int(float(f.get("da_status", -1))))
                speed.append(float(f.get("vehicle_speed_kmh") or 0))
                ts.append(ms)
            except (TypeError, ValueError):
                continue
        if ts:
            dur = (ts[-1] - ts[0]) / 1000 or 1
            active = sum(1 for s in st if s == DA_ACTIVE) / len(st)
            enters = sum(1 for a, b in zip(st, st[1:]) if b == DA_ACTIVE and a != DA_ACTIVE)
            exits = sum(1 for a, b in zip(st, st[1:]) if a == DA_ACTIVE and b != DA_ACTIVE)
            moving = [v for v in speed if v > 5]
            top = ", ".join(f"{k}: {v * 100 // len(st)}%" for k, v in Counter(st).most_common(4))
            out.append(f"DA: активен (status {DA_ACTIVE}) {active * 100:.0f}% записи ({dur / 60:.1f} мин); включений {enters}, "
                       f"выходов из активного {exits}; статусы: {top}")
            if moving:
                out.append(f"скорость: в движении {len(moving) * 100 // len(speed)}% времени, средняя {sum(moving) / len(moving):.0f} км/ч, "
                           f"максимум {max(speed):.0f} км/ч")
    else:
        out.append("DA: топика navigation/DaDebug нет — DA в заезде не работал или не писался")

    if P + "navigation_api/ChassisCommand" in have:
        t = [ms for ms, _f in bagread.frames(root, bag, "navigation_api/ChassisCommand")]
        if len(t) > 2:
            gaps = [b - a for a, b in zip(t, t[1:]) if b - a > 60]
            mins = (t[-1] - t[0]) / 60000 or 1
            out.append(f"запись ChassisCommand: дыр >60 мс {len(gaps)} ({len(gaps) / mins:.1f}/мин), худшая "
                       f"{max(gaps) if gaps else 0} мс")
    tel = [n for n in ("LinuxStats", "PerfStats", "node_health/NodeHealth") if any(h.endswith(n) for h in have)]
    out.append(f"телеметрия: {', '.join(tel) or 'нет'}" + ("" if len(tel) == 3 else
               f" (нет: {', '.join(n for n in ('LinuxStats', 'PerfStats', 'node_health/NodeHealth') if n not in tel)})"))
    if any(h.endswith("node_health/NodeHealth") for h in have):
        try:
            store.fetch(bag, [next(h for h in have if h.endswith("node_health/NodeHealth"))])
            nh = bagread.nodehealth(root, bag)
            lines = nh.splitlines()
            i = next((k for k, ln in enumerate(lines) if ln.startswith("не в норме")), None)
            bad = [ln.strip() for ln in lines[i + 1:] if ln.startswith("  ")][:10] if i is not None else []
            out.append("NodeHealth не в норме: " + ("; ".join(bad) if bad else "нет"))
        except Exception as e:  # noqa: BLE001
            out.append(f"NodeHealth не прочитан: {type(e).__name__}")
    return f"Смоук {bag}:\n" + "\n".join(f"- {x}" for x in out)
