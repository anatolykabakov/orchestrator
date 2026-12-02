"""Флеймграф SVG (FlameGraph Брендана Грегга: `<title>имя (N samples, P%)</title>` на каждый кадр) → топ по имени и
сравнение двух замеров. Модели — вместо cat SVG на 3–4 МБ (02.12 ADAS-55753: флеймграфы Тимура в Confluence).

Счёт — по кадрам: сумма сэмплов всех кадров с этим именем (включительно: кадр содержит своих детей). Имя на нескольких
стеках складывается; рекурсия считается дважды — для пулов потоков и нод это редкость, но цифра — «вес имени», не
точное время CPU. Сравнение — в долях от корня (`all`): замеры разной длины, абсолютные сэмплы несравнимы.
"""

from __future__ import annotations

import html
import re
from collections import defaultdict

_TITLE = re.compile(r"<title>(.*?) \(([\d,. ]+) (samples|us|ms|s|ns), ([\d.,]+)%\)</title>", re.S)


def parse(path: str) -> tuple[dict[str, float], int, float]:
    """→ ({имя: сумма сэмплов по кадрам}, кадров, сэмплов в корне). Корень — самый большой кадр (обычно `all`)."""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    names: dict[str, float] = defaultdict(float)
    frames, root = 0, 0.0
    for m in _TITLE.finditer(text):
        name = html.unescape(m.group(1)).strip()
        n = float(m.group(2).replace(",", "").replace(" ", ""))
        names[name] += n
        frames += 1
        root = max(root, n)
    if not frames:
        raise ValueError(f"{path}: не флеймграф FlameGraph — нет <title>имя (N samples, P%)</title>")
    return dict(names), frames, root


def top(path: str, grep: str = "", limit: int = 40) -> str:
    names, frames, root = parse(path)
    rx = re.compile(grep) if grep else None
    rows = sorted(((n, s) for n, s in names.items() if not rx or rx.search(n)), key=lambda x: -x[1])
    out = [f"{path}: кадров {frames}, в корне {root:.0f} сэмплов" + (f"; фильтр /{grep}/ — имён {len(rows)}" if rx else "")]
    if rx:
        out.append(f"сумма по фильтру: {sum(s for _, s in rows) / root * 100:.2f}% (кадры вложены — сумма может быть больше доли)")
    out += [f"{s / root * 100:7.2f}%  {s:>10.0f}  {n}" for n, s in rows[:limit]]
    return "\n".join(out)


def compare(path_a: str, path_b: str, grep: str = "", limit: int = 40) -> str:
    a, _fa, ra = parse(path_a)
    b, _fb, rb = parse(path_b)
    rx = re.compile(grep) if grep else None
    keys = {k for k in set(a) | set(b) if not rx or rx.search(k)}
    rows = sorted(
        ((k, a.get(k, 0) / ra * 100, b.get(k, 0) / rb * 100) for k in keys), key=lambda x: -abs(x[2] - x[1])
    )
    out = [f"A = {path_a} (корень {ra:.0f}), B = {path_b} (корень {rb:.0f}); доли от корня, по |B−A|"]
    out += [f"{pa:7.2f}% → {pb:7.2f}%  ({pb - pa:+.2f} п.п.)  {k}" for k, pa, pb in rows[:limit]]
    return "\n".join(out)
