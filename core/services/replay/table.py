"""Таблица прогона replay (CSV): маски колонок, формулы над колонками (`имя[~допуск]=выражение`), окно по времени,
статистика и превышения порога, сравнение A/B на общей сетке. Чистые функции без стендов и файлов прогонов —
их читает replay/tool (_load) и отдаёт сюда строки."""

from __future__ import annotations

import fnmatch
import re
import statistics

from orchestrator.core.services.bags import BagError, fmt_ms, parse_time


def _pick(header: list[str], masks: str) -> list[int]:
    idx = []
    for mask in [m.strip() for m in masks.split(",") if m.strip()]:
        lit = mask.replace("[", "[[]")  # objects[0].distance — буквально, не класс символов fnmatch
        pat = lit if "*" in mask or "?" in mask else f"*{lit}*"
        for i, c in enumerate(header):
            if (
                i
                and i not in idx
                and (
                    fnmatch.fnmatch(c, pat)
                    or fnmatch.fnmatch(c, f"*{pat}")
                    or fnmatch.fnmatch(c.removesuffix("/value"), f"*{pat}")
                )
            ):
                idx.append(i)
    return idx


def _short(c: str) -> str:
    return c.removeprefix("sim/").removesuffix("/value")


# --- формулы над колонками ------------------------------------------------------------------------
# columns: маски через запятую и/или формулы «имя=выражение» («имя~0.2=…» — допуск по времени, с). Критерий тикета
# часто не колонка, а выражение над ними: изгиб полосы (y@20 − y@10), запас дистанции (cipv_distance − v·1.8), …
# Значения берутся из одного кадра (то же время в CSV): проба, которой в кадре нет, — пусто, а не протянутое
# прошлое значение (ADAS-51624: «ровная» короткая полоса была протянутым y@20 из кадра, где полоса была длиннее).
# Колонки разных топиков в один кадр не попадают — для них допуск: последнее значение не старше «~с».
_FUNCS = {"abs": abs, "min": min, "max": max}


_FORMULA = re.compile(r"^\s*([A-Za-z_]\w*)\s*(?:~\s*([0-9.]+))?\s*=(.+)$", re.S)


def _split_cols(columns: str) -> list[str]:
    """По запятым верхнего уровня: «a,b=min(x,y)» → ['a', 'b=min(x,y)']."""
    out, cur, depth = [], "", 0
    for ch in columns:
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return [c.strip() for c in out if c.strip()]


def _resolve_col(ident: str, header: list[str]) -> int:
    """Имя в формуле → колонка: последний сегмент пути (host_left_y_at_20) или хвост пути через «__»
    (DaDebug__cipv_distance_m). Неоднозначно или нет — ошибка с кандидатами, а не угадывание."""
    tail = ident.replace("__", "/")
    hits = [i for i, c in enumerate(header) if i and (_short(c) == tail or _short(c).endswith("/" + tail))]
    if not hits:  # поля tap — с точками и @ (host_lane.left.line@20): в имени формулы они — «_» (left_line_20)
        flat = [re.sub(r"\W", "_", _short(c)) for c in header]
        hits = [i for i, f in enumerate(flat) if i and (f == ident or f.endswith("_" + ident))]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise BagError(f"формула: колонки «{ident}» нет (имя — последний сегмент пути, например host_left_y_at_20)")
    names = ", ".join(re.sub(r"\W", "_", _short(header[i])) for i in hits[:6])
    raise BagError(f"формула: «{ident}» неоднозначно ({names}) — возьми хвост длиннее, например одно из этих имён")


def _compile(expr: str, header: list[str]):
    """Выражение → (код, {имя: колонка}); разрешены числа, имена колонок, + − * / **, abs/min/max."""
    import ast

    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except SyntaxError as e:
        raise BagError(f"формула «{expr.strip()}»: синтаксис — {e.msg}") from None
    from orchestrator.core.services.bags.read import safe_compile

    e = expr.strip()
    ok = (
        ast.Expression,
        ast.BinOp,
        ast.UnaryOp,
        ast.Constant,
        ast.Name,
        ast.Load,
        ast.Call,
        ast.Add,
        ast.Sub,
        ast.Mult,
        ast.Div,
        ast.Pow,
        ast.USub,
        ast.UAdd,
    )
    refs = {}
    code = safe_compile(
        tree,
        ok,
        set(_FUNCS),
        lambda i: refs.__setitem__(i, _resolve_col(i, header)),
        lambda t: f"формула «{e}»: {t} нельзя (числа, колонки, + - * / **, abs/min/max)",
        f"формула «{e}»: из функций только abs/min/max",
        "<formula>",
    )
    if any(
        isinstance(n, ast.Constant) and (isinstance(n.value, bool) or not isinstance(n.value, (int, float)))
        for n in ast.walk(tree)
    ):
        raise BagError(f"формула «{e}»: только числа")
    return code, refs


def _formulas(header: list[str], rows: list[list[str]], specs: list[tuple[str, float, str]]) -> list[str]:
    """Формулы → новые колонки (в конце header; значение — в строке кадра, где сошлись все входы)."""
    width = len(header)
    for n, (name, hold, expr) in enumerate(specs):
        code, refs = _compile(expr, header)
        last: dict[str, tuple[float, float]] = {}
        result: dict[str, tuple[int, float]] = {}  # время кадра → (строка, значение): одно значение на кадр
        for k, r in enumerate(rows):
            try:
                t = float(r[0])
            except (ValueError, IndexError):
                continue
            hit = False
            for ident, i in refs.items():
                if i < len(r) and r[i] != "":
                    try:
                        last[ident] = (t, float(r[i]))
                        hit = True
                    except ValueError:
                        pass
            if not hit or any(ident not in last or abs(t - last[ident][0]) > hold + 1e-9 for ident in refs):
                continue
            env = {ident: v for ident, (_, v) in last.items()}
            try:
                result[r[0]] = (k, float(eval(code, {"__builtins__": {}, **_FUNCS}, env)))  # noqa: S307 — ast проверен
            except (ZeroDivisionError, OverflowError, ValueError, TypeError):
                pass
        col = width + n
        for k, v in result.values():
            r = rows[k]
            r += [""] * (col - len(r)) + [f"{v:.6g}"]
    names = [name for name, _, _ in specs]
    header += names
    return names


def _window(meta, rows, t0, t1):
    base = meta["abs0"] or 0.0
    start = meta.get("start_ms")  # «+N» — секунды от старта бэга (в run.json с 26.11)
    lo = parse_time(t0, meta["bag"], start) / 1000 if t0 else meta["t0"]
    hi = parse_time(t1, meta["bag"], start) / 1000 if t1 else meta["t1"]
    for r in rows:
        try:
            t = base + float(r[0])
        except (ValueError, IndexError):
            continue
        if lo <= t <= hi:
            yield t, r


SPAN_GAP_S = 0.5  # превышения ближе этого — один интервал


def _over(pts: list[tuple[float, float]], thr: float) -> dict:
    """Кадры с |x| > thr: сколько, доля, худший и когда, интервалы (соседние превышения ближе SPAN_GAP_S)."""
    bad = [(t, x) for t, x in pts if abs(x) > thr]
    st = {"thr": thr, "n_over": len(bad), "share_over": len(bad) / len(pts) if pts else 0.0, "spans": []}
    if not bad:
        return st
    t_w, x_w = max(bad, key=lambda p: abs(p[1]))
    st.update(worst=x_w, worst_at=t_w)
    for t, _ in bad:
        if st["spans"] and t - st["spans"][-1][1] <= SPAN_GAP_S:
            st["spans"][-1][1] = t
            st["spans"][-1][2] += 1
        else:
            st["spans"].append([t, t, 1])
    return st


def _col_stats(values: list[tuple[float, str]], over: float | None = None) -> dict:
    pts = []
    for t, v in values:
        try:
            pts.append((t, float(v)))
        except ValueError:
            pass
    nums = [x for _, x in pts]
    if not nums:
        return {"n": 0}
    distinct = sorted(set(nums))
    st = {"n": len(nums), "med": statistics.median(nums), "min": distinct[0], "max": distinct[-1]}
    if over is not None:
        st.update(_over(pts, over))
    if len(distinct) <= 12 and all(x == int(x) for x in distinct):
        counts = {x: nums.count(x) for x in distinct}
        mode = max(counts, key=counts.get)
        st.update(
            cat=True,
            mode=mode,
            share=counts[mode] / len(nums),
            values=", ".join(f"{x:g}×{counts[x]}" for x in distinct),
        )
        changes, prev = [], None
        for t, v in values:
            if v != prev:
                changes.append(f"{fmt_ms(int(t * 1000))}→{float(v):g}")
                prev = v
        st["changes"] = changes
    return st


def _fmt_over(st: dict, spans: int = 0) -> str:
    """«|x|>0.3: 157 кадров (5%), худший -0.57 в 21:20:33.714[; интервалы …]» — пусто без порога."""
    if "thr" not in st:
        return ""
    s = f"|x|>{st['thr']:g}: {st['n_over']} кадров ({st['share_over']:.0%})"
    if st["n_over"]:
        s += f", худший {st['worst']:+.2f} в {fmt_ms(int(st['worst_at'] * 1000))}"
    if spans and st["spans"]:
        sp = sorted(st["spans"], key=lambda x: -x[2])[:spans]
        s += "; интервалы " + ", ".join(
            f"{fmt_ms(int(a * 1000))}–{fmt_ms(int(b * 1000))} ({k})" for a, b, k in sorted(sp)
        )
        if len(st["spans"]) > spans:
            s += f" и ещё {len(st['spans']) - spans}"
    return s


def _fmt_stats(st: dict, spans: int = 0) -> str:
    if not st.get("n"):
        return "—"
    over = _fmt_over(st, spans)
    if st.get("cat"):  # целочисленная/категориальная колонка — и превышения порога тоже (ревью 26.11: молча терялись)
        return f"{st['mode']:g} ({st['share']:.0%}); {st['values']}" + (f"; {over}" if over else "")
    return f"{st['med']:.2f} [{st['min']:.2f}…{st['max']:.2f}] n={st['n']}" + (f"; {over}" if over else "")


def _on_grid(series: list, grid: list) -> list:
    """Последнее значение не старше 0.2 с к каждому моменту сетки, иначе None."""
    out, j = [], 0
    for g in grid:
        while j + 1 < len(series) and series[j + 1][0] <= g:
            j += 1
        out.append(series[j][1] if series and series[j][0] <= g and g - series[j][0] <= 0.2 else None)
    return out


def _fmt_diff(d: dict) -> str:
    if not d.get("n"):
        return "нет данных в одном из прогонов"
    if d["cat"]:
        s = f"совпало {d['same']:.1%} кадров"
        return s + (f", первое расхождение {fmt_ms(int(d['first'] * 1000))}" if d.get("first") else "")
    return (
        f"corr {d['corr']:.4f}, rms {d['rms']:.3g}, max |B−A| {d['max']:.3g} в {fmt_ms(int(d['at'] * 1000))} "
        f"(шкала A ≤ {d['scale']:.3g})"
    )
