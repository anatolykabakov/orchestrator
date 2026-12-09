"""Графики по бэгам (MCP orcbags.bag_plot): PNG в var/plots + цифры текстом. Ответ в чат прикладывает картинку
(блок действий {"attach": путь}).

04.12 (тред motion-planning !322, ADAS-55797): «насколько гладкая линия времени от нового источника» — интервалы
между сообщениями по mono_ts_us против timestamp по 5 бэгам; текстом (bag_stats period) глазами не сравнить.

kind:
- period — интервалы между соседними сообщениями по каждому полю времени (мс) во времени записи + гистограмма;
- diff — расхождение двух полей времени (второе минус первое, мс) во времени: дрейф и скачки одних часов
  относительно других;
- series — значения полей во времени.
Бэги — подряд на одной оси времени, каждый своим цветом.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import time
from pathlib import Path

from orchestrator import paths
from orchestrator.core.services.bags import read as R

KINDS = ("period", "diff", "series")
MAX_POINTS = 200_000  # на ряд одного бэга: больше — прореживаем равномерно (картинка та же, рендер быстрый)


def plots_dir() -> Path:
    d = Path(os.environ.get("ORC_PLOTS_DIR") or Path(paths.ROOT) / "var" / "plots")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _collect(root, bag, topic, fields, t0, t1) -> tuple[list[int], dict[str, list[float]], dict[str, list[int]]]:
    """Время записи кадров и значения полей (точные имена после масок), у каждого поля — свои моменты."""
    times: list[int] = []
    vals: dict[str, list[float]] = {}
    at: dict[str, list[int]] = {}
    for ms, flat in R.frames(root, bag, topic, t0, t1):
        times.append(ms)
        for k, v in R._select(flat, fields).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                vals.setdefault(k, []).append(float(v))
                at.setdefault(k, []).append(ms)
    return times, vals, at


def _thin(x, y):
    step = max(1, len(x) // MAX_POINTS)
    return x[::step], y[::step]


def plot(root, bags, topic, fields, kind="period", t0=None, t1=None, nominal_ms=None, title="") -> tuple[str, str]:
    """→ (путь PNG, цифры текстом). Ошибка входа — BagError с подсказкой."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    import numpy as np

    if kind not in KINDS:
        raise R.BagError(f"kind — одно из {', '.join(KINDS)}")
    if not bags or not fields:
        raise R.BagError("нужны bags (через запятую) и fields (поля через запятую)")
    if kind == "diff" and len(fields) != 2:
        raise R.BagError("kind=diff — ровно два поля времени: fields=«старое,новое» (график новое − старое)")
    data = []
    for bag in bags:
        times, vals, at = _collect(root, bag, topic, fields, t0, t1)
        if not times:
            raise R.BagError(f"{bag}: кадров {topic} в окне нет")
        missing = [f for f in fields if not any(R._select({k: 0}, [f]) for k in vals)]
        if missing:
            shape = R._shape(next(iter(R.frames(root, bag, topic, t0, t1)))[1])
            raise R.BagError(f"{bag}: полей {', '.join(missing)} нет (или не числа) — поля топика: {shape[:2000]}")
        data.append((bag, vals, at))
    keys = list(dict.fromkeys(k for _b, vals, _a in data for k in vals))
    colors = plt.rcParams["axes.prop_cycle"].by_key()["color"]
    text: list[str] = []
    when = lambda ms: [dt.datetime.fromtimestamp(m / 1000) for m in ms]  # noqa: E731

    if kind == "period":
        fig, axes = plt.subplots(
            len(keys), 2, figsize=(14, 3.2 * len(keys)), squeeze=False, gridspec_kw={"width_ratios": [3, 1]}
        )
        for row, k in enumerate(keys):
            ax, hx = axes[row]
            all_d = []
            for i, (bag, vals, at) in enumerate(data):
                if k not in vals or len(vals[k]) < 3:
                    continue
                us = np.asarray(vals[k]) * R._unit_us(vals[k], k)
                d = np.diff(us) / 1000.0
                x, y = _thin(when(at[k][1:]), d)
                ax.plot(x, y, ".", ms=1.5, color=colors[i % len(colors)], label=bag, rasterized=True)
                all_d.append(d)
                text.append(f"{bag} {k}: {R.period_stats(vals[k], nominal_ms, k)}")
            if not all_d:
                continue
            d = np.concatenate(all_d)
            nom = float(nominal_ms) if nominal_ms else float(np.median(d[d >= 0]))
            top = max(float(np.percentile(d, 99.9)) * 1.3, nom * 3)
            over = int((d > top).sum())
            ax.set_ylim(min(0.0, float(d.min())), top)
            ax.axhline(nom, color="grey", lw=0.8, ls="--")
            ax.set_ylabel(f"{k}\nинтервал, мс")
            if over:
                ax.set_title(f"выше {top:.1f} мс (за краем): {over}", fontsize=8, loc="right")
            hx.hist(np.clip(d, None, top), bins=80, color="grey")
            hx.set_yscale("log")
            hx.set_xlabel("мс")
        axes[0][0].legend(fontsize=7, markerscale=6, loc="upper left")
        main = [a[0] for a in axes]
    elif kind == "diff":
        a_key, b_key = (next(k for k in keys if R._select({k: 0}, [f])) for f in fields)
        fig, ax = plt.subplots(1, 1, figsize=(14, 4))
        for i, (bag, vals, at) in enumerate(data):
            if a_key not in vals or b_key not in vals:
                continue
            n = min(len(vals[a_key]), len(vals[b_key]))
            a_us = np.asarray(vals[a_key][:n]) * R._unit_us(vals[a_key], a_key)
            b_us = np.asarray(vals[b_key][:n]) * R._unit_us(vals[b_key], b_key)
            diff = (b_us - a_us) / 1000.0
            diff = diff - diff[0]  # от начала бэга: важен ход, а не эпоха часов
            x, y = _thin(when(at[a_key][:n]), diff)
            ax.plot(x, y, "-", lw=0.8, color=colors[i % len(colors)], label=bag, rasterized=True)
            jumps = np.abs(np.diff(diff))
            text.append(
                f"{bag}: {b_key} − {a_key} от начала бэга: {diff.min():.2f}…{diff.max():.2f} мс, "
                f"итог {diff[-1]:+.2f} мс за {(at[a_key][n - 1] - at[a_key][0]) / 60000:.1f} мин, "
                f"наибольший скачок между соседними {jumps.max() if len(jumps) else 0:.2f} мс"
            )
        ax.set_ylabel(f"{b_key} − {a_key}, мс\n(от начала бэга)")
        ax.legend(fontsize=7, loc="upper left")
        main = [ax]
    else:
        fig, axes = plt.subplots(len(keys), 1, figsize=(14, 2.8 * len(keys)), squeeze=False, sharex=True)
        for row, k in enumerate(keys):
            ax = axes[row][0]
            for i, (bag, vals, at) in enumerate(data):
                if k in vals:
                    x, y = _thin(when(at[k]), vals[k])
                    ax.plot(x, y, "-", lw=0.8, color=colors[i % len(colors)], label=bag, rasterized=True)
                    v = np.asarray(vals[k])
                    text.append(f"{bag} {k}: min={v.min():g} max={v.max():g} mean={v.mean():g} n={len(v)}")
            ax.set_ylabel(k)
        axes[0][0].legend(fontsize=7, loc="upper left")
        main = [a[0] for a in axes]
    for ax in main:
        loc = mdates.AutoDateLocator()  # окно в минуты — с секундами (04.12: «12:46 12:46 12:46» по оси)
        ax.xaxis.set_major_locator(loc)
        ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(loc))
        ax.grid(alpha=0.3)
    fig.suptitle(title or f"{topic} — {kind}", fontsize=10)
    fig.tight_layout()
    slug = re.sub(r"[^a-z0-9]+", "-", f"{kind}-{topic_tail(topic)}".lower()).strip("-")[:40]
    path = plots_dir() / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}.png"
    fig.savefig(path, dpi=110)
    plt.close(fig)
    return str(path), "\n".join(text)


def topic_tail(topic: str) -> str:
    return topic.rstrip("/").rsplit("/", 1)[-1]
