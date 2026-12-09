"""A/B двух заездов одним вызовом (план, этап 2, B3): то, что по ADAS-54813 собиралось руками за день.

1. Сборки: разница пакетов и нод (facts.config_diff по бэгам — версии из git_info на момент записи).
   Отличаются не только целевым пакетом — предупреждение: регресс одного пакета так не доказать.
2. Окна: в каждом бэге — участки активного DA на прямой при сопоставимой скорости.
3. Метрика бок о бок: качание команды, факт. руля, рыскания, a0 и передаточные (steer_metrics, по спектру).
Вывод — модели: «блокер или наблюдение», с оговорками о несопоставимых условиях.
"""

from __future__ import annotations

import re


def _windows(root, bag, v_min, v_max, n):
    from orchestrator.core.services.bags.steer import find_windows

    text = find_windows(root, bag, v_min, v_max)
    wins = re.findall(r"(\d\d:\d\d:\d\d\.\d)–(\d\d:\d\d:\d\d\.\d) \((\d+) с\), (\d+) км/ч", text)
    return [(a, b, int(v)) for a, b, _d, v in wins][:n]


def _metric_row(text: str) -> dict:
    row = {}
    for key, pat in (
        ("cmd", r"команда, °: rms в полосе ([\d.]+), частота ([\d.]+)"),
        ("swa", r"факт\. руль, °: rms в полосе ([\d.]+)"),
        ("yaw", r"рыскание, °/с: rms в полосе ([\d.]+)"),
        ("a0", r"a0 \(центр полосы, \+ влево\), мм: rms в полосе ([\d.]+)"),
        ("h", r"a0→cmd: \|H\| ([\d.]+) °/м, фаза ([+-]\d+)°"),
        ("cy", r"cmd→yaw: .*?фаза ([+-]\d+)° \(([+-]\d+) мс"),
    ):
        m = re.search(pat, text)
        if m:
            row[key] = m.groups()
    return row


def ab(
    gl, root: str, bag_a: str, bag_b: str, target: str = "", v_min: float = 45, v_max: float = 65, n: int = 3
) -> str:
    from orchestrator.core.services import facts
    from orchestrator.core.services.bags.steer import window_metrics

    out = [f"A/B: A = {bag_a}, B = {bag_b}"]
    diff = facts.config_diff(gl, bag_a, bag_b)
    out += ["", "Сборки:", diff]
    pk = re.findall(r"^  ([\w.+-]+): .+ → .+$", diff.split("ноды (A → B):")[0], re.M)
    others = [p for p in pk if p != target]
    if target and others:
        out.append(
            f"⚠ сборки отличаются не только {target}: ещё {', '.join(others[:8])}"
            + (" и др." if len(others) > 8 else "")
            + " — разницу нельзя приписать одному пакету"
        )
    elif not target and len(pk) > 1:
        out.append(
            f"⚠ отличаются {len(pk)} пакетов — для вывода о регрессе нужен целевой пакет (target) или replay на тех же входах"
        )
    out += [
        "",
        f"Окна активного DA на прямой {v_min:.0f}–{v_max:.0f} км/ч (до {n} на бэг) и метрика в полосе 0.35–0.7 Гц:",
        "| бэг | окно | v, км/ч | команда, ° (Гц) | факт. руль, ° | рыскание, °/с | a0, мм | a0→cmd |H|, фаза | cmd→yaw, мс |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for name, bag in (("A", bag_a), ("B", bag_b)):
        wins = _windows(root, bag, v_min, v_max, n)
        if not wins:
            out.append(f"| {name} | окон нет | | | | | | | |")
            continue
        for a, b, v in wins:
            r = _metric_row(window_metrics(root, bag, a, b))
            g = lambda k, i=0: r.get(k, ("—",) * 3)[i]  # noqa: E731
            out.append(
                f"| {name} | {a}–{b} | {v} | {g('cmd')} ({g('cmd', 1)}) | {g('swa')} | {g('yaw')} | {g('a0')} | "
                f"{g('h')}, {g('h', 1)}° | {g('cy', 1)} |"
            )
    out += [
        "",
        "Сопоставимость: сравнивай окна с близкой скоростью и a0 (качание разметки/дороги); разные машины, "
        "BSW и погода — оговорка в выводе. Регресс конкретного пакета доказывает replay на тех же входах (bag_replay).",
    ]
    return "\n".join(out)
