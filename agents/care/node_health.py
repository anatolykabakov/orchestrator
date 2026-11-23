"""Здоровье ноды по требованиям на заездах наката (первый шаг цикла «требования → кейсы → баги», 21.11).

Разбор заезда (ride_review) смотрит одну правку задачи. Здесь — нода целиком: на каждом свежем бэге сборки наката
код (без модели) считает метрики требований модуля по записи — выход ноды против её сырого входа в том же бэге —
и находит окна-нарушения. Итог по версии наката — тред «📈 Здоровье LMB · накат …» в канале оркестратора: корень —
сводка по требованиям с динамикой к прошлой версии, ответы — по бэгам с окнами-нарушениями. Пока только отчёт:
без кейсов, тикетов и работы (следующий шаг — после оценки точности метрик).

LMB: требования — docs/testing/requirements/lmb_requirements.json (origin/master клона демона), пороги parity —
PARITY_SPEC (req_check.py / run_dataset.py), декодер записи — docs/neuroslope/tools/compare_raw_vs_lmb.py. Метрики
считаются по всему бэгу (по записи нет категорий сцен и внутреннего состояния трекера: dead_reckon_frac,
lost_events, hold_overruns — «по записи не считается»).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import statistics

from ...core import ForEach, Produce, registry

LMB_PROJECT = "adas/software/calibration-and-mapping/local_map_builder"
TOPICS = ["objects/VisionLaneMarkList", "LocalMapBuilder/VisionLaneMarkList"]
CURVE_K = 0.005
WIDE_M = 4.6
FRAME_MS = 40  # J3 ~25 Гц
PARITY = {  # запасной вариант, если PARITY_SPEC из репо не прочитался (req_check.py, 21.11)
    "out_frac_any": (">=", 0.90, "frames", 1),
    "k_ratio_med": ("range", (0.80, 1.25), "curve_frames", 10),
    "sign_agree": (">=", 0.90, "curve_frames", 10),
    "shift_gt1_frac": ("<=", 0.0, "frames_pair", 10),
    "jitter_ratio": ("<=", 1.5, "frames_pair", 10),
    "span_ratio_med": ("range", (0.80, 1.20), "frames_pair", 10),
    "wide_frac": ("rel_raw", 0.02, "frames", 10),
}


# --- источники из клона LMB ----------------------------------------------------------------------------------
def _clone(ctx) -> str:
    from ...services.repo import checkout_path

    return checkout_path(ctx.settings, LMB_PROJECT)


def _tools(clone: str):
    d = os.path.join(clone, "docs", "neuroslope", "tools")
    if d not in sys.path:
        sys.path.insert(0, d)
    import compare_raw_vs_lmb as crl  # noqa: PLC0415 — модуль LMB, путь — клон демона

    return crl


def requirements(clone: str) -> list[dict]:
    """Требования LMB с origin/master клона (рабочее дерево может быть на ветке задачи)."""
    r = subprocess.run(
        ["git", "-C", clone, "show", "origin/master:docs/testing/requirements/lmb_requirements.json"],
        capture_output=True,
        text=True,
    )
    try:
        return json.loads(r.stdout).get("requirements") or []
    except ValueError:
        return []


# --- метрики по записи ---------------------------------------------------------------------------------------
LANE_MIN_M, LANE_MAX_M = 2.5, 4.6  # ширина полосы, при которой пара host-линий J3 правдоподобна


def _pair_ok(crl, lanes) -> bool:
    h = lanes.get("host") or []
    return len(h) >= 2 and crl.valid(h[0]) and crl.valid(h[1])


def _pair_plausible(crl, lanes) -> bool:
    """Пара host-линий J3, от которой есть что вести: обе валидны и ширина полосы 2,5–4,6 м. 23.11 BAG_…11_39_56:
    «пара» шириной 6–8,7 м (+174,8 с) и 1,2 м (+584,1 с) — LMB верно её не взял, а замер считал нарушением."""
    if not _pair_ok(crl, lanes):
        return False
    w = abs(lanes["host"][0]["curve"]["a0"] - lanes["host"][1]["curve"]["a0"])
    return LANE_MIN_M <= w <= LANE_MAX_M


def _any_ok(crl, lanes) -> bool:
    return any(crl.valid(x) for x in (lanes.get("host") or [])[:2])


def _median(xs):
    return statistics.median(xs)


def _p90(xs):
    ys = sorted(xs)
    return ys[min(len(ys) - 1, int(0.9 * (len(ys) - 1) + 0.5))]


def _sign(x):
    return (x > 0) - (x < 0)


TRANSITION_MS = 400  # после скачка центра J3 — LMB переназначает за 2–3 такта (~120 мс), с запасом
GAP_MS = 250  # LMB берёт ~2/3 кадров J3 (такт 50 мс): дальше — кадров на входе не было, окно рвётся


def _episodes(ts: list[int], bad: list[bool], min_ms: int) -> list[tuple[int, int]]:
    """Подряд идущие плохие кадры дольше min_ms → [(t0, t1)]. Разрыв во времени больше GAP_MS рвёт окно:
    23.11 BAG_2026_11_22_11_39_56 — ts только кадры «пара на входе», на участке без разметки их нет, и два одиночных
    кадра молчания (+24,5 с и +144,6 с) склеились в «окно 120 с»."""
    out, start, last = [], None, None
    for t, b in zip(ts, bad):
        if b and start is not None and t - last > GAP_MS:
            if last - start + FRAME_MS >= min_ms:
                out.append((start, last))
            start = None
        if b:
            start = t if start is None else start
            last = t
        elif start is not None:
            if last - start + FRAME_MS >= min_ms:
                out.append((start, last))
            start = None
    if start is not None and last - start + FRAME_MS >= min_ms:
        out.append((start, last))
    return out


def _windows(ts: list[int], bad: list[bool]) -> list[list[int]]:
    """Все интервалы плохих кадров (разрыв > GAP_MS рвёт) → [[t0, t1, кадров]], самые длинные первыми."""
    out, start, last, n = [], None, None, 0
    for t, b in zip(ts, bad):
        if b and start is not None and t - last > GAP_MS:
            out.append([start, last, n])
            start = None
        if b:
            start, n = (t, 0) if start is None else (start, n)
            last, n = t, n + 1
        elif start is not None:
            out.append([start, last, n])
            start = None
    if start is not None:
        out.append([start, last, n])
    return sorted(out, key=lambda w: (w[0] - w[1], w[0]))


def measure(crl, raw: dict, lmb: dict) -> dict:
    """Записанный выход LMB против сырого J3 того же кадра → метрики требований и окна-нарушения."""
    # только кадры J3, которые LMB обработал: таймер узла 50 мс против 25 Гц камеры — ~1/3 кадров LMB не берёт
    # вовсе (TIME.REQ.003, проверяется по исходнику), это не «молчание» на этих кадрах
    ts = sorted(set(raw) & set(lmb))
    if not ts:
        return {}
    plaus = {t for t in ts if _pair_plausible(crl, raw[t])}
    # захват: пара J3 только что стала правдоподобной (после перестроения / пропуска) — LMB берёт её за 2–5 тактов;
    # 23.11 BAG_…09_35_23 +482,6 с: пара появилась на +482,57, LMB выдал на +482,77 — это не «молчание»
    acq, start, prev = set(), None, None
    for t in ts:
        if t in plaus:
            if prev is None or prev not in plaus or t - prev > GAP_MS:
                start = t
            if t - start <= TRANSITION_MS:
                acq.add(t)
        prev = t
    pair = [t for t in ts if t in plaus and t not in acq]
    anyv = [t for t in ts if _any_ok(crl, raw[t])]
    has = {t for t in ts if _any_ok(crl, lmb[t])}  # слоты позиционные: пустой слот — нули, не граница

    def frac(a, b):
        return round(len(a) / len(b), 3) if b else None

    rows = []
    for t in pair:
        ll = lmb.get(t)
        if not ll or not _pair_ok(crl, ll):
            continue
        rh, lh = raw[t]["host"], ll["host"]
        k_raw = 0.5 * (crl.kappa_chord(rh[0]["curve"]) + crl.kappa_chord(rh[1]["curve"]))
        k_lmb = 0.5 * (crl.kappa_chord(lh[0]["curve"]) + crl.kappa_chord(lh[1]["curve"]))
        reach = min(h["curve"]["length"] for h in rh[:2] + lh[:2])
        rows.append(
            {
                "t": t,
                "k_raw": k_raw,
                "k_lmb": k_lmb,
                "c0": crl.center(lh, 0.0) - crl.center(rh, 0.0),
                "c15": (crl.center(lh, 15.0) - crl.center(rh, 15.0)) if reach >= 15.0 else None,
                "c0_raw": crl.center(rh, 0.0),
                "c0_lmb": crl.center(lh, 0.0),
                "span": statistics.fmean(h["curve"]["length"] for h in lh[:2])
                / max(1e-6, statistics.fmean(h["curve"]["length"] for h in rh[:2])),
                "w_raw": abs(rh[0]["curve"]["a0"] - rh[1]["curve"]["a0"]),
                "w_lmb": abs(lh[0]["curve"]["a0"] - lh[1]["curve"]["a0"]),
            }
        )
    # переходы J3 (перестроение, переназначение host, сбой линии): центр J3 прыгнул > 1 м между соседними кадрами —
    # LMB законно отстаёт на такт-два или держит прежнюю полосу; 23.11: +776,4 с (перестроение, LMB на 120 мс позже)
    jumps = [b["t"] for a, b in zip(rows, rows[1:]) if abs(b["c0_raw"] - a["c0_raw"]) > 1.0 and b["t"] - a["t"] <= GAP_MS]
    for r in rows:
        r["transition"] = any(0 <= r["t"] - j <= TRANSITION_MS for j in jumps)
    curve = [r for r in rows if abs(r["k_raw"]) > CURVE_K]
    c15 = [abs(r["c15"]) for r in rows if r["c15"] is not None]
    d_raw = [abs(b["c0_raw"] - a["c0_raw"]) for a, b in zip(rows, rows[1:])]
    d_lmb = [abs(b["c0_lmb"] - a["c0_lmb"]) for a, b in zip(rows, rows[1:])]
    m = {
        "frames_raw": len(raw),
        "frames": len(ts),
        "frames_pair": len(rows),
        "curve_frames": len(curve),
        "out_frac_any": frac([t for t in anyv if t in has], anyv),
        "out_frac_pair": frac([t for t in pair if t in has], pair),
        "silence_on_curve_pair": frac(
            [t for t in pair if t not in has and abs(0.5 * sum(crl.kappa_chord(h["curve"]) for h in raw[t]["host"][:2])) > CURVE_K],
            [t for t in pair if abs(0.5 * sum(crl.kappa_chord(h["curve"]) for h in raw[t]["host"][:2])) > CURVE_K],
        ),
        "k_ratio_med": round(_median([abs(r["k_raw"]) / max(1e-9, abs(r["k_lmb"])) for r in curve]), 3)
        if curve
        else None,
        "sign_agree": frac([r for r in curve if _sign(r["k_raw"]) == _sign(r["k_lmb"])], curve),
        "shift_gt1_frac": frac([r for r in rows if abs(r["c0"]) > 1.0 and not r["transition"]], rows),
        "shift_max_m": round(max((abs(r["c0"]) for r in rows if not r["transition"]), default=0.0), 2) if rows else None,
        "c15_err_med": round(_median(c15), 3) if c15 else None,
        "c15_err_p90": round(_p90(c15), 3) if c15 else None,
        "span_ratio_med": round(_median([r["span"] for r in rows]), 3) if rows else None,
        "wide_frac": frac([r for r in rows if r["w_lmb"] > WIDE_M], rows),
        "wide_frac_raw": frac([r for r in rows if r["w_raw"] > WIDE_M], rows),
        "jitter_ratio": round(_median(d_lmb) / max(1e-6, _median(d_raw)), 3) if len(d_raw) > 1 else None,
    }
    by_t = {r["t"]: r for r in rows}
    eps = []
    for t0, t1 in _episodes(pair, [t not in has for t in pair], 1000):
        eps.append({"kind": "молчит при паре на входе", "req": "ADAS.LMB.AVAIL.REQ.002", "t0": t0, "t1": t1})
    for t0, t1 in _episodes(pair, [t in by_t and abs(by_t[t]["c0"]) > 1.0 and not by_t[t]["transition"] for t in pair], 500):
        mx = max(abs(by_t[t]["c0"]) for t in pair if t0 <= t <= t1 and t in by_t)
        eps.append({"kind": f"центр полосы смещён до {mx:.1f} м", "req": "ADAS.LMB.AVAIL.REQ.004", "t0": t0, "t1": t1})
    cts = [r["t"] for r in curve]
    for t0, t1 in _episodes(cts, [_sign(r["k_raw"]) != _sign(r["k_lmb"]) for r in curve], 500):
        eps.append({"kind": "кривизна обратного знака", "req": "ADAS.LMB.GEO.REQ.001", "t0": t0, "t1": t1})
    eps.sort(key=lambda e: e["t0"] - e["t1"])  # самые длинные — первыми
    # 23.11: интервалы — по каждой метрике (отчёт показывает их под каждым нарушенным требованием)
    curve_pair = [t for t in pair if abs(0.5 * sum(crl.kappa_chord(h["curve"]) for h in raw[t]["host"][:2])) > CURVE_K]
    windows = {
        "out_frac_any": _windows(anyv, [t not in has for t in anyv]),
        "out_frac_pair": _windows(pair, [t not in has for t in pair]),
        "silence_on_curve_pair": _windows(curve_pair, [t not in has for t in curve_pair]),
        "shift_gt1_frac": _windows([r["t"] for r in rows], [abs(r["c0"]) > 1.0 and not r["transition"] for r in rows]),
        "span_ratio_med": _windows([r["t"] for r in rows], [not 0.8 <= r["span"] <= 1.2 for r in rows]),
        "sign_agree": _windows(cts, [_sign(r["k_raw"]) != _sign(r["k_lmb"]) for r in curve]),
        "k_ratio_med": _windows(
            cts, [not 0.8 <= abs(r["k_raw"]) / max(1e-9, abs(r["k_lmb"])) <= 1.25 for r in curve]
        ),
        "wide_frac": _windows([r["t"] for r in rows], [r["w_lmb"] > WIDE_M for r in rows]),
    }
    return {"metrics": m, "episodes": eps[:20], "windows": windows, "t_start": ts[0]}


def evaluate(reqs: list[dict], m: dict, parity: dict) -> list[dict]:
    """Требование (только dataset) → pass / fail / мало данных / не считается по записи."""
    out = []
    for r in reqs:
        if r.get("check") != "dataset" or not isinstance(r.get("criterion"), dict):
            continue
        res = []
        for c in r["criterion"].get("checks") or []:
            name, op = c.get("metric"), c.get("op")
            if op == "parity":
                spec = parity.get(name)
                if not spec:
                    res.append((name, "нет порога", None))
                    continue
                op, limit, sup_key, sup_min = spec
            else:
                limit = c.get("value")
                sup_key, sup_min = (c.get("support") or ["frames", 1])[:2]
            v = m.get(name)
            if v is None and name not in m:
                res.append((name, "по записи не считается", None))
                continue
            if v is None or (m.get(sup_key) or 0) < sup_min:
                res.append((name, "мало данных", v))
                continue
            if op == ">=":
                ok = v >= limit
            elif op == "<=":
                ok = v <= limit
            elif op == "range":
                ok = limit[0] <= v <= limit[1]
            elif op == "rel_raw":
                ok = v <= (m.get(f"{name}_raw") or 0) + limit
            else:
                res.append((name, f"op {op}", v))
                continue
            norm = {">=": f"≥ {limit}", "<=": f"≤ {limit}", "range": f"{limit[0]}…{limit[1]}" if op == "range" else "",
                    "rel_raw": f"≤ J3 + {limit}"}.get(op, "")
            res.append((name, "ok" if ok else "нарушено", v, norm))
        states = {c[1] for c in res}
        verdict = "нарушено" if "нарушено" in states else "ok" if "ok" in states else "нет данных"
        dev = r.get("deviation") or {}
        if verdict == "нарушено" and dev.get("ticket"):
            # 23.11: GEO.REQ.002 — горизонт режется константой, ADAS-50723 (свип отклонён): не новость, а принятое
            verdict = "известно"
        out.append({"id": r["id"], "title": r.get("title", ""), "verdict": verdict, "checks": res,
                    "deviation": f"{dev.get('ticket', '')}: {dev.get('what', '')}".strip(": ") if dev else ""})
    return out


# --- джоба ---------------------------------------------------------------------------------------------------
@registry.agent("node_health.select")
def select(ctx, _p):
    """Свежие бэги наката (каталог за node_health.days), ещё не измеренные; версии — по коммиту прошивки."""
    import datetime as dt

    from ...services.bags import DEFAULT_API, catalog
    from .ride_review import ride_versions

    today = dt.date.today()
    rows = catalog(DEFAULT_API, today - dt.timedelta(days=int(ctx.settings.get("node_health.days", 2))), today, limit=500)
    from ...services import bag_fitness

    # 23.11: на выходных катали сборки не из наката (pt-1045, 4 сборки) — замера не было ни одного; все бэги
    # (node_health.all_bags) — не из наката группируются по сборке «сборка <sha>». Годность по каталогу (длина,
    # распакован, не ноутбук) — services/bag_fitness; движение по GNSS — в one(), до скачивания полос.
    all_bags = bool(ctx.settings.get("node_health.all_bags", True))
    out, by_sha = [], {}
    for r in rows:
        bag = r.get("bag_name")
        if not bag or ctx.ledger.done("node_health_bag", bag) or bag_fitness.catalog_check(r, ctx.settings):
            continue
        veh = str(r.get("vehicle") or "")
        sha = str(r.get("adas_root_commit") or "")
        if sha not in by_sha:
            try:
                by_sha[sha] = ride_versions(ctx, bag, sha)
            except Exception as e:  # noqa: BLE001 — GitLab не ответил: наката не знаем, бэг — в следующий прогон
                ctx.log.info(f"node_health: сборка {sha[:9]} — ветки наката не прочитаны ({type(e).__name__})")
                by_sha[sha] = None
        vers = by_sha[sha]
        if vers is None:
            continue
        if not vers and all_bags:
            vers = [f"{BUILD}{sha[:9]}"]
        if vers:
            out.append({"bag": bag, "versions": vers, "vehicle": veh, "sha": sha})
    out = out[: int(ctx.settings.get("node_health.per_run", 8))]  # прогон раз в 6 ч — бэгов за раз больше (1–2 мин на бэг)
    ctx.log.info(f"node_health: бэгов наката к замеру {len(out)}")
    return out


BUILD = "сборка "  # метка бэгов не из наката (группа по коммиту прошивки)


def _lmb_version(ctx, sha: str) -> str:
    """Версия LMB в сборке прошивки (conan.lock коммита adcu); '' — не узнать."""
    if not sha:
        return ""
    try:
        from ...services import facts

        return facts.pins(ctx.services.gitlab, sha).get("local_map_builder", "")
    except Exception:  # noqa: BLE001 — версия для отчёта необязательна
        return ""


def _span_s(frames: dict, secs: float) -> float | None:
    """Сколько секунд бега покрывают кадры {timestamp: …} (единицы штампа — мкс или мс, по масштабу)."""
    ts = sorted(t for t in frames if isinstance(t, (int, float)))
    if len(ts) < 2 or not secs:
        return None
    d = ts[-1] - ts[0]
    return d / 1e6 if d > 1e4 * secs else d / 1e3 if d > 10 * secs else float(d)


@registry.agent("node_health.one")
def one(ctx, item):
    from ...services.bagread import env_root
    from ...services.bags import BagStore

    from ...services import bag_fitness

    why, mov = bag_fitness.motion_check(ctx.ledger, env_root(), item["bag"], ctx.settings)
    if why:  # стоял / нет GNSS — полосы (гигабайты) не качаем
        ctx.log.info(f"node_health {item['bag']}: не годен — {why}")
        if not ctx.dry_run and mov:  # причина посчитана (не сбой скачивания) — больше не берём
            ctx.ledger.mark("node_health_bag", item["bag"])
        return {**item, "skipped": why}
    clone = _clone(ctx)
    crl = _tools(clone)
    store = BagStore(env_root())
    s = store.fetch(item["bag"], TOPICS, window=None, max_bytes=4096 << 20)
    path = s["path"]
    raw, lmb = crl.decode_lane_topic(path, crl.RAW_TOPIC), crl.decode_lane_topic(path, crl.LMB_TOPIC)
    if not lmb:
        if not ctx.dry_run:
            ctx.ledger.mark("node_health_bag", item["bag"])
        return {**item, "skipped": "LMB в бэге нет"}
    # после скачивания: J3 должен покрывать бег — рваная запись даёт ложные «нарушения»
    span = _span_s(raw, mov.get("seconds") or 0)
    if span is not None and mov.get("seconds") and span < 0.8 * mov["seconds"]:
        if not ctx.dry_run:
            ctx.ledger.mark("node_health_bag", item["bag"])
        return {**item, "skipped": f"J3 покрывает {span:.0f} с из {mov['seconds']} с"}
    res = measure(crl, raw, lmb)
    res["motion"] = mov
    try:
        parity = dict(getattr(__import__("req_check"), "PARITY_SPEC", PARITY))
    except Exception:  # noqa: BLE001
        parity = PARITY
    res["reqs"] = evaluate(requirements(clone), res.get("metrics") or {}, parity)
    res["evidence"] = evidence(crl, raw, lmb, res)
    res.update(bag=item["bag"], versions=item["versions"], vehicle=item.get("vehicle", ""), at=time.time(),
               sha=item.get("sha", ""), lmb_version=_lmb_version(ctx, item.get("sha", "")))
    if not ctx.dry_run:
        ctx.ledger.set_state(f"node_health.lmb.{item['bag']}", json.dumps(res, ensure_ascii=False))
        ctx.ledger.mark("node_health_bag", item["bag"])
    return res


def _snapshot(crl, raw: dict, lmb: dict, w: list) -> dict:
    """Кадры вокруг окна нарушения: ширина пары J3 и скачок её центра (±500 мс), флаг перестроения, доля кадров с
    выходом LMB. suspect — похоже на переход/сбой J3, а не на дефект LMB (бэклог: проверка по данным)."""
    t0, t1 = w[0], w[1]
    ts = [t for t in sorted(raw) if t0 - 500 <= t <= t1 + 500]
    widths, centers, lcs = [], [], set()
    for t in ts:
        h = raw[t].get("host") or []
        lcs.add(raw[t].get("lane_change_status"))
        if _pair_ok(crl, raw[t]):
            widths.append(abs(h[0]["curve"]["a0"] - h[1]["curve"]["a0"]))
            centers.append(crl.center(h, 0.0))
    jump = max((abs(b - a) for a, b in zip(centers, centers[1:])), default=0.0)
    inside = [t for t in ts if t0 <= t <= t1 and t in lmb]
    out_frac = round(sum(1 for t in inside if _any_ok(crl, lmb[t])) / len(inside), 2) if inside else None
    implausible = any(not LANE_MIN_M <= x <= LANE_MAX_M for x in widths)
    return {
        "t0": t0, "t1": t1,
        "width_min": round(min(widths), 2) if widths else None,
        "width_max": round(max(widths), 2) if widths else None,
        "j3_jump_m": round(jump, 2),
        "lane_change": sorted(x for x in lcs if x),
        "lmb_out_frac": out_frac,
        "suspect": bool(implausible or jump > 1.0 or any(lcs - {0, None})),
    }


def evidence(crl, raw: dict, lmb: dict, res: dict, top: int = 3) -> dict:
    """{id требования: [снимки кадров по самым длинным окнам его нарушенных метрик]}."""
    out = {}
    for q in res.get("reqs") or []:
        if q["verdict"] not in ("нарушено", "известно"):
            continue
        snaps = []
        for c in q["checks"]:
            if c[1] == "нарушено":
                snaps += [_snapshot(crl, raw, lmb, w) for w in (res.get("windows") or {}).get(c[0], [])[:top]]
        out[q["id"]] = snaps
    return out


def _fmt_t(ms: int, t0: int) -> str:
    return f"+{(ms - t0) / 1000:.0f} с"


def _clock(ms: int) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc).strftime("%H:%M:%S")


def _win_line(ws: list, t0: int, top: int = 5) -> str:
    if not ws:
        return "интервалов нет (метрика по всему бегу)"
    total = sum((w[1] - w[0]) / 1000 + FRAME_MS / 1000 for w in ws)
    parts = [
        f"+{(w[0] - t0) / 1000:.1f}…+{(w[1] - t0) / 1000:.1f} с ({(w[1] - w[0]) / 1000 + FRAME_MS / 1000:.1f} с, {_clock(w[0])} UTC)"
        for w in ws[:top]
    ]
    more = f" · ещё {len(ws) - top}" if len(ws) > top else ""
    return f"интервалов {len(ws)}, всего {total:.1f} с: " + " · ".join(parts) + more


def _bag_detail(r: dict) -> str:
    """Отчёт по бегу: кто, когда, что катали — затем каждое нарушенное требование: метрика против нормы и интервалы
    бега, где нарушается (23.11: «окна-нарушения» общим списком не давали понять, что к какому требованию)."""
    m = r.get("metrics") or {}
    t0 = r.get("t_start") or 0
    mov = r.get("motion") or {}
    head = [f"**{r['bag']}**"]
    if r.get("vehicle"):
        head.append(r["vehicle"])
    if t0:
        head.append(f"{_clock(t0)} UTC")
    if mov.get("seconds"):
        head.append(f"{mov['seconds'] / 60:.0f} мин, трек {mov.get('track_m', 0) / 1000:.1f} км")
    what = []
    for v in r.get("versions") or []:
        what.append(v if v.startswith(BUILD) else f"накат {v}")
    if r.get("sha"):
        what.append(f"сборка {r['sha'][:8]}")
    if r.get("lmb_version"):
        what.append(f"LMB {r['lmb_version']}")
    lines = [" · ".join(head) + (f"\n{' · '.join(what)}" if what else "")]
    lines.append(
        f"J3: кадров {m.get('frames')}, с парой host-линий {m.get('frames_pair')}, на поворотах {m.get('curve_frames')}"
    )
    wins = r.get("windows") or {}
    bad = [q for q in r.get("reqs") or [] if q["verdict"] == "нарушено"]
    known = [q for q in r.get("reqs") or [] if q["verdict"] == "известно"]
    if not bad:
        lines.append("🟢 новых нарушений нет")
    for q in bad:
        lines.append(f"🔴 **{q['id']}** «{q['title']}»")
        for c in q["checks"]:
            name, st, v = c[0], c[1], c[2]
            if st != "нарушено":
                continue
            norm = c[3] if len(c) > 3 and c[3] else ""
            lines.append(f"  {name} = {v}" + (f" (норма {norm})" if norm else ""))
            lines.append(f"  {_win_line(wins.get(name) or [], t0)}")
    for q in known:
        lines.append(f"⚪ **{q['id']}** «{q['title']}» — известное отклонение ({q.get('deviation') or 'тикет в реестре'})")
    return "\n".join(lines)


def _summary(version: str, runs: list[dict], prev: dict) -> tuple[str, dict]:
    """Корень треда — заголовок версии; agg (по требованиям: в скольких бэгах нарушено) — база динамики версий."""
    agg: dict[str, dict] = {}
    for r in runs:
        for q in r.get("reqs") or []:
            a = agg.setdefault(q["id"], {"title": q["title"], "bad": 0, "n": 0})
            if q["verdict"] in ("ok", "нарушено"):
                a["n"] += 1
                a["bad"] += q["verdict"] == "нарушено"
    what = version if version.startswith(BUILD) else f"накат {version}"
    # 23.11: корень треда — одна строка-заголовок; подробности по требованиям — в ответах по бегам
    return f"📈 **Здоровье LMB · {what}** — бэгов {len(runs)} (по записи, весь бэг, только отчёт)", agg


@registry.agent("node_health.report")
def report(ctx, results):
    """Новые замеры → тред версии наката в канале оркестратора: корень — сводка (правится), ответ — по бэгу."""
    new = [r for r in results or [] if r and r.get("reqs") is not None]
    ctx.log.info(f"node_health: измерено {len(new)}")
    mm, target = getattr(ctx.services, "mattermost", None), ctx.settings.get("notify.channel")
    if not new or ctx.dry_run or not target or not hasattr(mm, "post_thread"):
        return {"measured": len(new)}
    all_runs = []
    for _k, v in ctx.ledger.states("node_health.lmb.").items():
        try:
            all_runs.append(json.loads(v))
        except ValueError:
            continue
    for version in sorted({v for r in new for v in r["versions"]}):
        runs = [r for r in all_runs if version in (r.get("versions") or [])]
        last = ctx.ledger.get_state("node_health.lmb_last_version", "")
        if version.startswith(BUILD):  # сборка не из наката — без динамики к версии наката
            prev_v = ""
        elif version != last:  # новая версия наката: прошлая — база для динамики
            prev_v = last
            ctx.ledger.set_state("node_health.lmb_prev_version", last)
            ctx.ledger.set_state("node_health.lmb_last_version", version)
        else:
            prev_v = ctx.ledger.get_state("node_health.lmb_prev_version", "")
        prev = json.loads(ctx.ledger.get_state(f"node_health.agg.{prev_v}", "") or "{}") if prev_v else {}
        text, agg = _summary(version, runs, prev)
        root = ctx.ledger.get_state(f"node_health.thread.{version}", "")
        if root and hasattr(mm, "update_post"):
            mm.update_post(root, text)
        else:
            root = mm.post_thread(target, text)
            ctx.ledger.set_state(f"node_health.thread.{version}", root)
        for r in new:
            if version in r["versions"]:
                mm.post_thread(target, _bag_detail(r), root)
        ctx.ledger.set_state(f"node_health.agg.{version}", json.dumps(agg, ensure_ascii=False))
    return {"measured": len(new)}


node_health = registry.pipeline(
    "node_health", [Produce(lambda ctx: None), select, ForEach(one, on_error="collect"), report]
)
