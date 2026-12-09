"""Профиль LMB (local map builder): выход ноды против её сырого входа J3 в том же бэге.

Требования — docs/testing/requirements/lmb_requirements.json (origin/master клона демона), пороги parity —
PARITY_SPEC (req_check.py / run_dataset.py), декодер записи — docs/neuroslope/tools (compare_raw_vs_lmb.py,
decode_localmap.py). Критерии оркестратора — config/node_health/lmb.json: требования, которые реестр проверяет
только по коду (TIME/SEM/OBS), но поведение видно в записи — темп, задержка, признак новизны, статусы и типы
сторон, удержание без наблюдений (пилот 23.11 на трёх бегах наката).

Метрики:
- геометрия и наличие (с 21.11): по кадрам, которые LMB обработал, против пары host-линий J3 того же кадра;
- кадровые (23.11): по полям выхода (frame_num, lane_change_status, track_status, life_time, type/color) и
  времени публикации сообщения (sample time записи) — темп, лаг, новизна, статусы сторон.
"""

from __future__ import annotations

from orchestrator import paths

import glob
import json
import os
import statistics
import sys

from orchestrator.agents.node_health.core import GAP_MS, Node, _episodes, _span_s, _windows, node
from orchestrator.core.services.vcs.repo import git as run_git

LMB_PROJECT = "adas/software/calibration-and-mapping/local_map_builder"
TOPICS = ["objects/VisionLaneMarkList", "LocalMapBuilder/VisionLaneMarkList"]
CURVE_K = 0.005
WIDE_M = 4.6
FRAME_MS = 40  # J3 ~25–30 Гц
PARITY = {  # запасной вариант, если PARITY_SPEC из репо не прочитался (req_check.py, 21.11)
    "out_frac_any": (">=", 0.90, "frames", 1),
    "k_ratio_med": ("range", (0.80, 1.25), "curve_frames", 10),
    "sign_agree": (">=", 0.90, "curve_frames", 10),
    "shift_gt1_frac": ("<=", 0.0, "frames_pair", 10),
    "jitter_ratio": ("<=", 1.5, "frames_pair", 10),
    "span_ratio_med": ("range", (0.80, 1.20), "frames_pair", 10),
    "wide_frac": ("rel_raw", 0.02, "frames", 10),
}
LANE_MIN_M, LANE_MAX_M = 2.5, 4.6  # ширина полосы, при которой пара host-линий J3 правдоподобна
TRANSITION_MS = 400  # после скачка центра J3 — LMB переназначает за 2–3 такта (~120 мс), с запасом
# enum из adas-spec messages/suppliers/horizon/j3/objects.proto
LTS_MEASURED, LTS_PREDICTED = 2, 3
LT_VIRTUAL = {0, 9, 11}  # LT_NONE, LT_LANE_VIRTUAL_MARKING, LT_CURB_VIRTUAL_MARKING — не «тип разметки»
MATCH_A0_M = 0.5  # линия LMB и линия J3 — одна и та же, если боковое смещение у бампера ближе
CONFIG_DEFAULTS = {"max_prediction_interval_ms": 500, "marking_memory_ms": 1000}


# --- источники из клона LMB ----------------------------------------------------------------------------------
def _clone(ctx) -> str:
    from orchestrator.core.services.vcs.repo import checkout_path

    return checkout_path(ctx.settings, LMB_PROJECT)


_MTIME: dict[str, float] = {}


def _fresh(name: str):
    """Модуль из инструментов LMB; файл в клоне обновился (новый master) — перезагрузить: иначе декодер и PARITY_SPEC
    жили до рестарта демона, хотя требования читались свежими (ревью 26.11)."""
    import importlib

    mod = importlib.import_module(name)
    path = getattr(mod, "__file__", "") or ""
    mt = os.path.getmtime(path) if path and os.path.exists(path) else 0.0
    if name in _MTIME and mt and mt != _MTIME[name]:
        mod = importlib.reload(mod)
    _MTIME[name] = mt
    return mod


def _tools(clone: str):
    d = os.path.join(clone, "docs", "neuroslope", "tools")
    if d not in sys.path:
        sys.path.insert(0, d)
    return _fresh("compare_raw_vs_lmb")  # модуль LMB, путь — клон демона


def _git_show(clone: str, path: str) -> str:
    r = run_git(clone, "show", f"origin/master:{path}")
    return r.stdout if r.returncode == 0 else ""


def requirements(clone: str) -> list[dict]:
    """Требования LMB с origin/master клона (рабочее дерево может быть на ветке задачи)."""
    try:
        return json.loads(_git_show(clone, "docs/testing/requirements/lmb_requirements.json")).get("requirements") or []
    except ValueError:
        return []


def config_params(clone: str) -> dict:
    """Параметры узла, на которые ссылаются требования (config/lmb.json origin/master)."""
    try:
        cfg = json.loads(_git_show(clone, "config/lmb.json"))
    except ValueError:
        cfg = {}
    return {k: cfg.get(k, v) for k, v in CONFIG_DEFAULTS.items()}


def decode(crl, bag_path: str, topic: str) -> dict:
    """{время кадра J3, мс: линии + "rec" — время публикации сообщения, мс} (как crl.decode_lane_topic, плюс время
    сэмпла записи: поле 1 сэмпла — Timestamp {sec, nanos}; нужно для темпа и лага узла)."""
    import decode_localmap as dl  # noqa: PLC0415 — рядом с crl в клоне

    out = {}
    for path in sorted(glob.glob(os.path.join(crl.topic_dir(bag_path, topic), "*.bin"))):
        with open(path, "rb") as f:
            td = dl.parse_msg(f.read())
        for wt, v in td.get(2, []):
            if wt != 2:
                continue
            s = dl.parse_msg(v)
            payload = next((sv for swt, sv in s.get(2, []) if swt == 2), None)
            if payload is None:
                continue
            try:
                lanes = dl.decode_lanes(dl.parse_msg(payload))
            except Exception:  # noqa: BLE001 — битый сэмпл пропускаем
                continue
            if not lanes or not lanes["timestamp"] or lanes["timestamp"] in out:
                continue
            ts = dl.g_sub(s, 1)
            lanes["rec"] = dl.g_u64(ts, 1) * 1000 + dl.g_u64(ts, 2) / 1e6 if ts else None
            out[lanes["timestamp"]] = lanes
    return out


# --- геометрия и наличие (21.11) -----------------------------------------------------------------------------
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


# border_verification LMB (lane_tracking.hpp:42-43, lane_tracking.cpp:1671): граница короче required_span или
# начинающаяся дальше allowed_x_min отсекается штатно. 24.11 BAG_…14_27_55 (площадка): 784 из 798 «молчаний» — обрывок
# J3 ~5,03 м с x≈10,7 м; LMB его верно не взял, а замер считал «граница была»
BORDER_SPAN_M, BORDER_XMIN_M = 5.0, 10.0


def _raw_border_ok(crl, line) -> bool:
    c = line.get("curve") or {}
    return crl.valid(line) and (c.get("length") or 0) > BORDER_SPAN_M and (c.get("x_min") or 0.0) < BORDER_XMIN_M


def _raw_any_ok(crl, lanes) -> bool:
    return any(_raw_border_ok(crl, x) for x in (lanes.get("host") or [])[:2])


REINIT_MS = 200  # AVAIL.REQ.002: пустой выход на переинициализацию до 200 мс — не «молчание»


def _fill_short_gaps(ts: list, has: set, max_ms: int = REINIT_MS) -> set:
    """Кадры в пустых сериях не длиннее max_ms (по кадрам ts) — считать «есть выход». 24.11 BAG_…09_19_32
    +494,77 с: один пустой кадр (40 мс) на переинициализации давал нарушение AVAIL.REQ.002."""
    out, run = set(has), []
    for t in ts + [None]:
        if t is not None and t not in has:
            run.append(t)
            continue
        if run and run[-1] - run[0] + FRAME_MS <= max_ms:
            out.update(run)
        run = []
    return out


def _median(xs):
    return statistics.median(xs)


def _p(xs, q):
    ys = sorted(xs)
    return ys[min(len(ys) - 1, int(q * (len(ys) - 1) + 0.5))]


def _p90(xs):
    return _p(xs, 0.9)


def _sign(x):
    return (x > 0) - (x < 0)


def measure(crl, raw: dict, lmb: dict, params: dict | None = None) -> dict:
    """Записанный выход LMB против сырого J3 того же кадра → метрики требований и окна-нарушения."""
    # только кадры J3, которые LMB обработал: таймер узла 50 мс против 25–30 Гц камеры — ~1/3 кадров LMB не берёт
    # вовсе (это TIME.REQ.003 — processed_frac ниже), это не «молчание» на этих кадрах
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
    anyv = [t for t in ts if _raw_any_ok(crl, raw[t])]
    has = {t for t in ts if _any_ok(crl, lmb[t])}  # слоты позиционные: пустой слот — нули, не граница
    has = _fill_short_gaps(ts, has)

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
    jumps = [
        b["t"] for a, b in zip(rows, rows[1:]) if abs(b["c0_raw"] - a["c0_raw"]) > 1.0 and b["t"] - a["t"] <= GAP_MS
    ]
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
            [
                t
                for t in pair
                if t not in has and abs(0.5 * sum(crl.kappa_chord(h["curve"]) for h in raw[t]["host"][:2])) > CURVE_K
            ],
            [t for t in pair if abs(0.5 * sum(crl.kappa_chord(h["curve"]) for h in raw[t]["host"][:2])) > CURVE_K],
        ),
        "k_ratio_med": (
            round(_median([abs(r["k_raw"]) / max(1e-9, abs(r["k_lmb"])) for r in curve]), 3) if curve else None
        ),
        "sign_agree": frac([r for r in curve if _sign(r["k_raw"]) == _sign(r["k_lmb"])], curve),
        "shift_gt1_frac": frac([r for r in rows if abs(r["c0"]) > 1.0 and not r["transition"]], rows),
        "shift_max_m": (
            round(max((abs(r["c0"]) for r in rows if not r["transition"]), default=0.0), 2) if rows else None
        ),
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
    for t0, t1 in _episodes(
        pair, [t in by_t and abs(by_t[t]["c0"]) > 1.0 and not by_t[t]["transition"] for t in pair], 500
    ):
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
        "k_ratio_med": _windows(cts, [not 0.8 <= abs(r["k_raw"]) / max(1e-9, abs(r["k_lmb"])) <= 1.25 for r in curve]),
        "wide_frac": _windows([r["t"] for r in rows], [r["w_lmb"] > WIDE_M for r in rows]),
    }
    fm, fw = frame_metrics(raw, lmb, params or CONFIG_DEFAULTS)
    m.update(fm)
    windows.update(fw)
    return {"metrics": m, "episodes": eps[:20], "windows": windows, "t_start": ts[0]}


# --- кадровые метрики (23.11): поля выхода и время публикации ----------------------------------------------------
def _present(line) -> bool:
    c = line.get("curve") or {}
    return (c.get("length") or 0) > 0 or (c.get("a0") or 0) != 0


def frame_metrics(raw: dict, lmb: dict, params: dict) -> tuple[dict, dict]:
    """Темп, лаг, новизна кадра, позиционные слоты, перестроения, статусы и типы сторон, удержание без наблюдений.
    Сторона J3 — по знаку a0 (у J3 слоты не позиционные); у LMB — слот [0] левый, [1] правый (SEM.REQ.003)."""
    if not lmb:
        return {}, {}
    out_ts = sorted(lmb)
    m: dict = {
        # TIME.REQ.003 — доля кадров J3, по которым LMB выдал выход (тик 50 мс против 30 Гц входа)
        "processed_frac": round(len(set(lmb) & set(raw)) / len(raw), 3) if raw else None,
        # TIME.REQ.002 — время кадра взято из входа; признак новизны заполнен
        "ts_from_input": round(sum(1 for t in out_ts if t in raw) / len(out_ts), 3),
        "frame_num_nonzero": round(sum(1 for t in out_ts if lmb[t].get("frame_num")) / len(out_ts), 3),
        # SEM.REQ.003 — слоты host всегда два (позиционные)
        "host_slots2": round(sum(1 for t in out_ts if len(lmb[t].get("host") or []) == 2) / len(out_ts), 3),
    }
    # TIME.REQ.004 — лаг узла: публикация выхода минус публикация входа того же кадра (задержка J3 — не наша)
    lag = [lmb[t]["rec"] - raw[t]["rec"] for t in out_ts if t in raw and lmb[t].get("rec") and raw[t].get("rec")]
    if lag:
        m.update(lmb_lag_med_ms=round(_median(lag), 1), lmb_lag_p99_ms=round(_p(lag, 0.99), 1))
    age = [lmb[t]["rec"] - t for t in out_ts if lmb[t].get("rec")]
    if age:
        m.update(map_age_med_ms=round(_median(age)), map_age_p99_ms=round(_p(age, 0.99)))
    # SEM.REQ.003 — lane_change_status на перестроениях: J3 сообщил манёвр (его lane_change_status ≠ 0) —
    # у LMB в пределах ±TRANSITION_MS тоже ≠ 0
    ev, starts, prev = [], [], 0
    for t in sorted(raw):
        s = raw[t].get("lane_change_status") or 0
        if s and not prev:
            starts.append(t)
        prev = s
    lcs_t = [t for t in out_ts if lmb[t].get("lane_change_status")]
    hit = [s for s in starts if any(abs(t - s) <= TRANSITION_MS for t in lcs_t)]
    m["lane_change_events"] = len(starts)
    m["lcs_on_lane_change"] = round(len(hit) / len(starts), 3) if starts else None
    ev = [s for s in starts if s not in hit]
    # SEM.REQ.001 / 002 / 005, AVAIL.REQ.003 — по сторонам выхода
    meas = meas_noobs = typ_n = typ_ok = mark_old = 0
    bad_meas, bad_type, bad_mark, dr = [], [], [], []
    mem = int(params.get("marking_memory_ms") or 1000)
    for t in out_ts:
        r = raw.get(t)
        seen = [x for x in (r.get("host") or [] if r else []) if _present(x)]
        sides = [(("L", "R")[i], x) for i, x in enumerate((lmb[t].get("host") or [])[:2]) if _present(x)]
        bm = bt = bk = False
        for _s, x in sides:
            # 24.11 BAG_…14_27_55: та же линия J3 (Δa0 < 0,3) в слоте против знака a0 — наблюдение было; сопоставляем
            # по близости a0, а не по слоту/знаку
            o = min(seen, key=lambda y: abs(y["curve"]["a0"] - x["curve"]["a0"]), default=None)
            o = o if o is not None and abs(o["curve"]["a0"] - x["curve"]["a0"]) < MATCH_A0_M else None
            st = x.get("track_status")
            if st == LTS_MEASURED:
                meas += 1
                if o is None:
                    meas_noobs += 1
                    bm = True
                elif r is not None:
                    typ_n += 1
                    # цвет UNKNOWN у J3 LMB отдаёт как WHITE (convert.cpp ToPodColor) — не расхождение
                    color_ok = o.get("color") == x.get("color") or (o.get("color") == 0 and x.get("color") == 1)
                    same = o.get("type") == x.get("type") and color_ok
                    typ_ok += same
                    bt = bt or not same
            if o is None and x.get("type") not in LT_VIRTUAL and (x.get("life_time") or 0) > mem:
                mark_old += 1
                bk = True
        bad_meas.append(bm)
        bad_type.append(bt)
        bad_mark.append(bk)
        dr.append(bool(sides) and all(x.get("track_status") == LTS_PREDICTED for _s, x in sides))
    pub = [t for t in out_ts if any(_present(x) for x in (lmb[t].get("host") or [])[:2])]
    m.update(
        sides_measured=meas,
        sides_measured_obs=typ_n,
        measured_without_obs=round(meas_noobs / meas, 4) if meas else None,
        type_match=round(typ_ok / typ_n, 4) if typ_n else None,
        marking_beyond_memory=mark_old,
        # как run_dataset.py: доля опубликованных кадров, где ни одна сторона не скорректирована наблюдением
        dead_reckon_frac=round(sum(1 for t, d in zip(out_ts, dr) if d) / len(pub), 4) if pub else None,
    )
    holds = _windows(out_ts, dr)
    m["hold_max_ms"] = max((w[1] - w[0] + FRAME_MS for w in holds), default=0)
    windows = {
        "measured_without_obs": _windows(out_ts, bad_meas),
        "type_match": _windows(out_ts, bad_type),
        "marking_beyond_memory": _windows(out_ts, bad_mark),
        "hold_max_ms": [
            w for w in holds if w[1] - w[0] + FRAME_MS > int(params.get("max_prediction_interval_ms") or 500)
        ],
        "dead_reckon_frac": holds,
        "lcs_on_lane_change": [[s, s, 1] for s in ev],
    }
    return m, windows


# --- снимок кадров вокруг окна -----------------------------------------------------------------------------------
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
        "t0": t0,
        "t1": t1,
        "width_min": round(min(widths), 2) if widths else None,
        "width_max": round(max(widths), 2) if widths else None,
        "j3_jump_m": round(jump, 2),
        "lane_change": sorted(x for x in lcs if x),
        "lmb_out_frac": out_frac,
        "suspect": bool(implausible or jump > 1.0 or any(lcs - {0, None})),
    }


# --- профиль -----------------------------------------------------------------------------------------------------
@node
class Lmb(Node):
    name = "lmb"
    title = "LMB"
    frame_ms = FRAME_MS
    # снимок J3 (ширина пары, скачок центра, перестроение) объясняет окна геометрии и наличия; для кадровых метрик
    # (статусы, типы, перестроения) он всегда «подозрителен» — бэклог счёл бы их ошибкой замера
    snapshot_metrics = {
        "out_frac_any",
        "out_frac_pair",
        "silence_on_curve_pair",
        "shift_gt1_frac",
        "span_ratio_med",
        "sign_agree",
        "k_ratio_med",
        "wide_frac",
    }

    def load(self, ctx, bag: str, motion: dict):
        from orchestrator.core.services.bags.read import env_root
        from orchestrator.core.services.bags import BagStore

        clone = _clone(ctx)
        crl = _tools(clone)
        store = BagStore(env_root())
        s = store.fetch(bag, TOPICS, window=None, max_bytes=4096 << 20)
        raw, lmb = decode(crl, s["path"], crl.RAW_TOPIC), decode(crl, s["path"], crl.LMB_TOPIC)
        if not lmb:
            return "LMB в бэге нет"
        # после скачивания: J3 должен покрывать бег — рваная запись даёт ложные «нарушения»
        span = _span_s(raw, motion.get("seconds") or 0)
        if span is not None and motion.get("seconds") and span < 0.8 * motion["seconds"]:
            return f"J3 покрывает {span:.0f} с из {motion['seconds']} с"
        try:
            topics = [t.get("topic", "") for t in store.topics(bag)]
        except Exception:  # noqa: BLE001 — список топиков для метрики телеметрии необязателен
            topics = []
        return {"crl": crl, "raw": raw, "lmb": lmb, "params": config_params(clone), "topics": topics}

    def measure(self, data) -> dict:
        res = measure(data["crl"], data["raw"], data["lmb"], data["params"])
        if data["topics"]:  # TIME.REQ.004 / OBS.REQ.001: телеметрия узла (LmbDebug) записывается
            res.setdefault("metrics", {})["telemetry_topic"] = int(any(t.endswith("LmbDebug") for t in data["topics"]))
        return res

    def requirements(self, ctx) -> list[dict]:
        """Реестр LMB + известные отклонения из config/node_health/lmb.json (пока их нет в реестре)."""
        p = os.path.join(paths.ROOT, "config", "node_health", "lmb.json")
        try:
            with open(p, encoding="utf-8") as f:
                extra = json.load(f).get("requirements") or {}
        except (OSError, ValueError):
            extra = {}
        out = []
        for r in requirements(_clone(ctx)):
            dev = (extra.get(r["id"]) or {}).get("deviation")
            out.append({**r, "deviation": r.get("deviation") or dev} if dev else r)
        return out

    def thresholds(self, ctx) -> dict:
        _tools(_clone(ctx))
        try:
            return dict(getattr(_fresh("req_check"), "PARITY_SPEC", PARITY))
        except Exception:  # noqa: BLE001
            return PARITY

    def snapshot(self, data, window: list) -> dict:
        return _snapshot(data["crl"], data["raw"], data["lmb"], window)

    def version(self, ctx, sha: str) -> str:
        """Версия LMB в сборке прошивки (conan.lock коммита adcu); '' — не узнать."""
        if not sha:
            return ""
        try:
            from orchestrator.core.services import facts

            return facts.pins(ctx.services.gitlab, sha).get("local_map_builder", "")
        except Exception:  # noqa: BLE001 — версия для отчёта необязательна
            return ""

    def info_line(self, r: dict) -> str:
        m = r.get("metrics") or {}
        return f"J3: кадров {m.get('frames_raw')}, с парой host-линий {m.get('frames_pair')}, на поворотах {m.get('curve_frames')}"
