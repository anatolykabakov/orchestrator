"""Флеймграф SVG (FlameGraph Брендана Грегга) → веса имён и потоков, сравнение двух замеров. Модели — вместо cat SVG на
3–4 МБ (02.12 ADAS-55753: флеймграфы Тимура в Confluence).

Вложенность — по геометрии: кадр = `<title>имя (N samples, P%)</title><rect x y width>`, корень (`all`) — самый
большой кадр, уровни идут шагом по y, родитель — кадр уровнем ближе к корню, чей отрезок по x содержит отрезок кадра.
Отсюда:
- incl — вес имени без двойного счёта: сумма кадров, у которых выше по стеку нет кадра с тем же именем (02.12: сумма
  всех кадров давала MQTTAsync 23.57% на 17.11 — рекурсия/вложенные повторы считались дважды);
- self — собственное время: кадр минус его дети;
- roots — потоки (первый уровень над корнем у perf --per-thread флеймграфов: atom_app, aw_da_<0>, aw_pool_<3>…),
  с группой aw_pool_<0..7> → aw_pool_<*>.
Сравнение — в долях от корня: замеры разной длины, абсолютные сэмплы несравнимы.
"""

from __future__ import annotations

import bisect
import html
import re
from collections import defaultdict
from dataclasses import dataclass, field

_FRAME = re.compile(r"<title>(.*?) \(([\d,. ]+) (?:samples|us|ms|s|ns), [\d.,]+%\)</title>\s*<rect\b([^>]*)>", re.S)
_ATTR = re.compile(r'\b(x|y|width)="([-\d.]+)"')
_NUM_IN_BRACKETS = re.compile(r"<\d+>")
TOL = 0.11  # px: x и width в SVG округлены до 0.1


@dataclass
class Frame:
    name: str
    samples: float
    x: float
    w: float
    depth: int = 0
    parent: "Frame | None" = None
    child_samples: float = 0.0
    children: list = field(default_factory=list)


@dataclass
class Graph:
    path: str
    root: Frame
    frames: list


def parse(path: str) -> Graph:
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    raw = []
    for m in _FRAME.finditer(text):
        attrs = dict(_ATTR.findall(m.group(3)))
        if not {"x", "y", "width"} <= attrs.keys():
            continue
        raw.append(
            (
                html.unescape(m.group(1)).strip(),
                float(m.group(2).replace(",", "").replace(" ", "")),
                float(attrs["x"]),
                float(attrs["y"]),
                float(attrs["width"]),
            )
        )
    if not raw:
        raise ValueError(f"{path}: не флеймграф FlameGraph — нет <title>имя (N samples, P%)</title><rect …>")
    root_y = max(raw, key=lambda r: r[1])[3]
    ys = sorted({r[3] for r in raw}, key=lambda y: abs(y - root_y))  # уровни: от корня наружу (обычный и icicle)
    level = {y: i for i, y in enumerate(ys)}
    frames = [Frame(n, s, x, w, level[y]) for n, s, x, y, w in raw]
    by_depth: dict[int, list[Frame]] = defaultdict(list)
    for fr in frames:
        by_depth[fr.depth].append(fr)
    starts = {}
    for d, row in by_depth.items():
        row.sort(key=lambda fr: fr.x)
        starts[d] = [fr.x for fr in row]
    for fr in frames:
        if fr.depth == 0:
            continue
        row, xs = by_depth.get(fr.depth - 1, []), starts.get(fr.depth - 1, [])
        i = bisect.bisect_right(xs, fr.x + TOL) - 1
        if i >= 0 and row[i].x - TOL <= fr.x and fr.x + fr.w <= row[i].x + row[i].w + TOL:
            fr.parent = row[i]
            row[i].children.append(fr)
            row[i].child_samples += fr.samples
    root = max(by_depth[0], key=lambda fr: fr.samples)
    return Graph(path, root, frames)


def _has_same_above(fr: Frame) -> bool:
    p = fr.parent
    while p is not None:
        if p.name == fr.name:
            return True
        p = p.parent
    return False


def weights(g: Graph) -> dict[str, dict]:
    """{имя: {incl, self, frames}} в сэмплах; incl — без вложенных повторов имени."""
    out: dict[str, dict] = defaultdict(lambda: {"incl": 0.0, "self": 0.0, "frames": 0})
    for fr in g.frames:
        w = out[fr.name]
        w["frames"] += 1
        w["self"] += max(0.0, fr.samples - fr.child_samples)
        if not _has_same_above(fr):
            w["incl"] += fr.samples
    return dict(out)


def roots(g: Graph, group: bool = True) -> dict[str, float]:
    """Потоки — кадры первого уровня над корнем; group: номер в <> сводится (aw_pool_<3> → aw_pool_<*>)."""
    out: dict[str, float] = defaultdict(float)
    for fr in g.root.children:
        out[_NUM_IN_BRACKETS.sub("<*>", fr.name) if group else fr.name] += fr.samples
    return dict(out)


def _pct(v: float, g: Graph) -> float:
    return v / g.root.samples * 100


def top(path: str, grep: str = "", limit: int = 40, mode: str = "") -> str:
    g = parse(path)
    rx = re.compile(grep) if grep else None
    head = f"{path}: кадров {len(g.frames)}, в корне {g.root.samples:.0f} сэмплов"
    if mode == "roots":
        rows = sorted(((n, s) for n, s in roots(g).items() if not rx or rx.search(n)), key=lambda x: -x[1])
        out = [head + " · потоки (первый уровень над корнем), aw_pool_<N> сведены в <*>"]
        if rx:
            out.append(f"сумма по фильтру: {_pct(sum(s for _, s in rows), g):.2f}% (потоки не вложены — сумма точная)")
        return "\n".join(out + [f"{_pct(s, g):7.2f}%  {n}" for n, s in rows[:limit]])
    w = weights(g)
    rows = sorted(((n, v) for n, v in w.items() if not rx or rx.search(n)), key=lambda x: -x[1]["incl"])
    out = [head + " · incl — с вызванным, без вложенных повторов имени; self — собственное время"]
    if rx:
        out.append(
            f"по фильтру: self сумма {_pct(sum(v['self'] for _, v in rows), g):.2f}% (точная); incl складывать "
            "нельзя, если имена вызывают друг друга"
        )
    out += [
        f"incl {_pct(v['incl'], g):6.2f}%  self {_pct(v['self'], g):6.2f}%  ×{v['frames']:<4} {n}"
        for n, v in rows[:limit]
    ]
    return "\n".join(out)


def compare(path_a: str, path_b: str, grep: str = "", limit: int = 40, mode: str = "") -> str:
    a, b = parse(path_a), parse(path_b)
    rx = re.compile(grep) if grep else None
    if mode == "roots":
        wa, wb = roots(a), roots(b)
        get = lambda w, k: w.get(k, 0.0)  # noqa: E731
        what = "потоки (aw_pool_<N> сведены в <*>)"
    else:
        wa, wb = weights(a), weights(b)
        get = lambda w, k: w[k]["incl"] if k in w else 0.0  # noqa: E731
        what = "incl без вложенных повторов"
    keys = {k for k in set(wa) | set(wb) if not rx or rx.search(k)}
    rows = sorted(((k, _pct(get(wa, k), a), _pct(get(wb, k), b)) for k in keys), key=lambda x: -abs(x[2] - x[1]))
    out = [
        f"A = {path_a} (корень {a.root.samples:.0f}), B = {path_b} (корень {b.root.samples:.0f}); {what}, "
        "доли от корня, по |B−A|"
    ]
    out += [f"{pa:7.2f}% → {pb:7.2f}%  ({pb - pa:+.2f} п.п.)  {k}" for k, pa, pb in rows[:limit]]
    return "\n".join(out)
