"""replay.run — прогон окна бэга на стенде (CSV/rrd): подготовка топиков, старт плеера, время бэга, сводка прогона."""

from __future__ import annotations
import csv
import datetime as dt
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from orchestrator.services.bags import BagError, BagStore, fmt_ms, parse_time
from orchestrator.services.replay.table import (  # noqa: F401 — аналитика таблицы прогона (replay/table)
    _pick,
    _short,
    _FUNCS,
    _FORMULA,
    _split_cols,
    _resolve_col,
    _compile,
    _formulas,
    _window,
    SPAN_GAP_S,
    _over,
    _col_stats,
    _fmt_over,
    _fmt_stats,
    _on_grid,
    _fmt_diff,
)
from orchestrator.services.replay.common import CAMERA, HEAVY, LIVE, RECORDED, RUNS, RUN_WAIT_S, STANDS, _STAMP, _host_path, _params_tag, _store, _zone_s, node_flags  # noqa: F401
from orchestrator.services.replay.stand import stands  # noqa: F401


def _topics_to_fetch(stand_dir: Path, store: BagStore, bag: str) -> list[str]:
    """Что replay берёт из бэга (topics.json стенда, кроме play:false и тяжёлого видео) ∩ что есть в бэге."""
    cfg = json.loads((stand_dir / "config/topics.json").read_text()).get("topicsConfig", {})
    want = {t for t, c in cfg.items() if c.get("play", True) and t.startswith("/") and not HEAVY.search(t)}
    want |= {cfg[t]["fallback"] for t in want if cfg[t].get("fallback")}  # старые имена того же топика
    have = {t["topic"] for t in store.topics(bag)}
    return sorted(want & have)


RECORDED_PLANNER = "/engineering/adcu/debug/ZMQ/navigation_api/ACCPlannerState"


def _recorded_set_speed(root, store: BagStore, bag: str, a: float, b: float) -> float | None:
    """Целевая скорость, заданная водителем на машине (записанный ACCPlannerState.target_speed, м/с →
    км/ч, медиана окна). Нет топика в бэге — None (DA останется на своей скорости по умолчанию)."""
    from orchestrator.services.bags import read as bagread

    if RECORDED_PLANNER not in {t["topic"] for t in store.topics(bag)}:
        return None
    store.fetch(bag, [RECORDED_PLANNER], window=(str(int((a) * 1000)), str(int((b) * 1000))), pad_s=1)
    v = [
        float(f["target_speed"])
        for _, f in bagread.frames(root, bag, RECORDED_PLANNER, str(int((a) * 1000)), str(int((b) * 1000)))
        if f.get("target_speed")
    ]
    return round(statistics.median(v) * 3.6, 1) if v else None


SIGNAL_GAP_S = 0.35  # DA выключается, если сигналы машины старше 0.5 с; replay добавляет свою задержку


def input_gaps(root, bag: str, topics: list[str], t_from: float, t_to: float) -> list[str]:
    """Дыры в записи шасси/IMU внутри окна, где DA должен работать: на дыре ≥ SIGNAL_GAP_S DA в replay
    выключается каждый раз («сигналы устарели») — окно непригодно, повторять прогон бессмысленно
    (15.11: BAG_2026_11_11_09_59_44 10:18:45 — ChassisPacket 440 мс, три попытки впустую)."""
    from orchestrator.services.bags import read as bagread

    out = []
    for t in topics:
        if not re.search(r"ChassisPacket$|imu/Imu$", t):
            continue
        prev = None
        try:
            for ms, _ in bagread.frames(root, bag, t, str(int((t_from) * 1000)), str(int((t_to) * 1000))):
                if prev is not None and (ms - prev) / 1000 >= SIGNAL_GAP_S:
                    out.append(f"{t.rsplit('/', 1)[-1]} {fmt_ms(prev)} +{(ms - prev) / 1000:.2f} с")
                prev = ms
        except BagError:
            continue
    return out


def _player_start(bag_dir: Path, zone_s: float, topics: list[str]) -> float:
    """t=0 плеера — начало самого раннего скачанного сегмента среди проигрываемых топиков (скачанные, но не
    проигрываемые, например Localization/Debug, его не сдвигают). Имена сегментов — местное время."""
    from orchestrator.services.bags import seg_utc, topic_dir

    best = None
    files = [f for t in topics for f in (bag_dir / topic_dir(t)).glob("*.bin")]
    for f in files:
        t = seg_utc(f.stem, zone_s / 3600)
        if t is not None:
            best = t if best is None else min(best, t)
    if best is None:
        raise BagError("в бэге нет скачанных сегментов")
    return best


def _bag_days(t_from: float, t_to: float, zone_s: float) -> tuple[str, ...]:
    """Даты (местное время бэга) окна прогона — метки лога replay в местном времени бэга.

    26.11 ADAS-51624: дата бралась по UTC — бэг 06.09 21:20 UTC (07.09 00:20 местного) давал «воспроизведение не
    стартовало (нет меток времени бэга в логе)»: метки 2026-09-07 не совпадали с днём 2026-09-06."""
    days, t = [], t_from
    while t <= t_to + 1:
        d = dt.datetime.fromtimestamp(t + zone_s, dt.timezone.utc).strftime("%Y-%m-%d")
        if d not in days:
            days.append(d)
        t += 3600
    end = dt.datetime.fromtimestamp(t_to + zone_s, dt.timezone.utc).strftime("%Y-%m-%d")
    return tuple(days + ([end] if end not in days else []))


def _abs0(log_text: str, bag_day, zone_s: float, window: tuple[float, float] | None = None) -> float | None:
    """Время бэга в момент старта воспроизведения: первая метка лога с датой бэга (местное время).
    bag_day — дата или кортеж дат окна (_bag_days); window — (от, до) в секундах UTC: метка вне окна бэга — настенное
    время самого прогона (26.11 ревью: бэг сегодняшний — даты совпали, abs0 = 14:08 прогона, все времена сдвинуты)."""
    days = (bag_day,) if isinstance(bag_day, str) else tuple(bag_day)
    for m in _STAMP.finditer(log_text):
        if m.group(1).startswith(days):
            t = dt.datetime.strptime(m.group(1)[:23], "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=dt.timezone.utc)
            ts = t.timestamp() - zone_s
            if window and not window[0] <= ts <= window[1]:
                continue
            return ts
    return None


def _prepare(root, d: Path, bag: str, t0: str, t1: str, lead_s: float, tail_s: float, rrd: bool = False):
    """Окно прогона: скачать нужные стенду топики (и видео для rrd) → (store, zone, a, b, topics, bag_dir, p0)
    или текст ошибки. a, b — UTC окна, p0 — старт плеера (от него считаются --start/--end)."""
    store = _store(root)
    zone = _zone_s(store, bag)
    start_ms = store.start_ms(bag)
    a, b = parse_time(t0, bag, start_ms) / 1000, parse_time(t1, bag, start_ms) / 1000
    if b <= a:
        return "t1 должно быть позже t0"
    topics = _topics_to_fetch(d, store, bag)
    have = {t["topic"] for t in store.topics(bag)}
    cam = [t for t in CAMERA if t in have] if rrd else []
    if rrd and not cam:
        return "rrd: в бэге нет видео J3 (/J3/debug/ZMQ/camera) — только CSV, запусти без rrd"
    store.fetch(bag, topics + cam, window=(str(int((a - lead_s) * 1000)), str(int((b + tail_s) * 1000))), pad_s=3)
    bag_dir = Path(str(store.root)) / bag
    return store, zone, a, b, topics, bag_dir, _player_start(bag_dir, zone, topics)


def run(
    root,
    stand_id: str,
    bag: str,
    t0: str,
    t1: str,
    live: str = "",
    lead_s: float = 15.0,
    tail_s: float = 2.0,
    da_on_s: float = 3.0,
    rrd: bool = False,
    calib: str = "",
    set_speed: str = "auto",
) -> str:
    """rrd — ещё запись rerun для человека: кадр камеры J3 с наложенными линиями J3/LMB, объекты, CIPV,
    траектория (видео окна качается отдельно, ~3 МБ/с записи). calib — машина для калибровки камеры
    (PT-1015; каталог config/share/atom/calibrations/configs/*_<calib>); пусто — по умолчанию replay.
    set_speed — целевая скорость DA, км/ч: «auto» — как на машине (записанный ACCPlannerState), число — своя,
    «off» — по умолчанию DA (~28 км/ч: в окне, где машина едет быстрее, ACC весь прогон тормозит)."""
    d = STANDS / stand_id
    binary = d / "build/Release/replay"
    if not binary.exists():
        return f"стенда {stand_id} нет или не собран; есть:\n{stands()}"
    mods = [m.strip() for m in live.split(",") if m.strip()]
    flags = node_flags(json.loads((d / "config/node_run_config.json").read_text()))
    bad = [m for m in mods if m not in LIVE and m not in flags]
    if bad:
        return f"live: {', '.join(bad)} — в этом стенде replay такой ноды нет; можно: {', '.join(sorted(set(LIVE) | set(flags)))}"
    w = _prepare(root, d, bag, t0, t1, lead_s, tail_s, rrd)
    if isinstance(w, str):
        return w
    store, zone, a, b, topics, bag_dir, p0 = w
    if mods or set_speed != "off":
        holes = input_gaps(root, bag, topics, a - lead_s + da_on_s, b + tail_s)
        if holes:
            return (
                f"окно непригодно для сравнения DA: в записи дыры входов ≥ {SIGNAL_GAP_S} с — {'; '.join(holes[:4])}. "
                "DA в replay выключится на них каждый раз (сигналы машины старше 0.5 с); сдвинь окно"
            )
    speed = None
    if set_speed == "auto":
        speed = _recorded_set_speed(root, store, bag, a, b)
    elif set_speed not in ("", "off"):
        speed = float(set_speed)
    start, end = max(0.0, a - lead_s - p0), b + tail_s - p0

    cfg = json.loads((d / "config/node_run_config.json").read_text())
    cfg.update(RECORDED)
    for m in mods:
        cfg.update(LIVE.get(m) or {m: True})  # новая нода — просто её флаг; выход остальных — из записи
    cfg.update({"navigation": True, "plotjuggler": True, "rerun": rrd, "j3_h265_decoder": rrd})
    calib_args, calib_name = [], "по умолчанию replay (PT-1011)"
    if calib:
        found = sorted((d / "config/share/atom/calibrations/configs").glob(f"*_{calib}"))
        if not found:
            have = sorted(p.name.split("_", 1)[-1] for p in (d / "config/share/atom/calibrations/configs").glob("*_*"))
            return f"калибровки машины {calib} нет; есть: {', '.join(have)}"
        calib_args, calib_name = ["--calibration-path", str(found[0] / "calibrations")], calib
    rid = f"{stand_id}-{bag[4:]}-{fmt_ms(int(a * 1000))[:8].replace(':', '')}-{'+'.join(mods) or 'rec'}" + (
        "-rrd" if rrd else ""
    ) + "-" + _params_tag(t1, lead_s, tail_s, da_on_s, calib, set_speed)
    out = RUNS / rid
    out.mkdir(parents=True, exist_ok=True)
    os.utime(out)  # повторный прогон того же окна — «свежий» для prune (mtime каталога перезапись файлов не трогает)
    (out / "node_run_config.json").write_text(json.dumps(cfg, indent=2))
    lock = open(STANDS / f"{stand_id}.run.lock", "w")
    waited = time.time()
    while True:  # стенд занят другим прогоном (параллельные A/B на одном стенде) — ждём очереди
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.time() - waited > RUN_WAIT_S:
                return f"стенд {stand_id} занят другим прогоном дольше {RUN_WAIT_S // 60} мин — повтори позже"
            time.sleep(5)
    from orchestrator.services.vcs.heavy import slot

    t_wall = time.time()
    artifacts = []
    log_text = ""
    hs = slot(f"replay {stand_id} {bag} {t0}")  # прогон под слотом: рядом сборка — брак DA (часы DANode)
    hs.__enter__()
    try:
        for attempt in range(3):
            with open(out / "replay.log", "w") as log:
                r = subprocess.run(
                    [
                        str(binary),
                        "--bag-path",
                        str(bag_dir),
                        "--config-path",
                        "config",
                        "--node-config",
                        str(out / "node_run_config.json"),
                        "--start",
                        f"{start:.2f}",
                        "--end",
                        f"{end:.2f}",
                        "--da-on-at",
                        f"{da_on_s:g}",
                        "--set-speed",
                        f"{speed:g}" if speed else "-1",
                        "--csv-out",
                        str(out / "out.csv"),
                    ]
                    + (["--rerun-out", str(out / "out.rrd")] if rrd else [])
                    + calib_args,
                    cwd=d,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    timeout=max(600, 4 * (end - start) + 120),
                )
            log_text = (out / "replay.log").read_text(errors="replace")
            # DANode (navigation) держит tinyware на настенных часах: подвисание replay на 0.5 с — «сигналы
            # машины устарели», DA выключается (Disabled to INIT). На машине этого нет — прогон повторяем.
            on = log_text.find("Activated by user")
            if on < 0 or "[DA] Disabled to INIT" not in log_text[on:]:
                break
            artifacts.append(attempt + 1)
    finally:
        hs.__exit__(None, None, None)
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    # лог — прочитанный под локом: после его снятия такой же прогон (тот же rid) уже обнулил replay.log (27.11, ревью)
    text = log_text
    abs0 = _abs0(text, _bag_days(a - lead_s - 120, b + tail_s + 120, zone), zone, (a - lead_s - 120, b + tail_s + 120))
    meta = {
        "lead": lead_s,
        "calib": calib_name,
        "set_speed": speed,
        "artifact_retries": artifacts,
        "stand": stand_id,
        "bag": bag,
        "t0": a,
        "t1": b,
        "live": mods,
        "abs0": abs0,
        "zone": zone,
        "start_ms": _store(root).start_ms(bag),  # «+N» в read/stats/diff — от старта бэга (ревью 26.11)
        "rc": r.returncode,
        "pins": json.loads((STANDS / f"{stand_id}.json").read_text())["pins"],
    }
    (out / "run.json").write_text(json.dumps(meta))
    return _summary(rid, meta, text, time.time() - t_wall)


def _summary(rid: str, meta: dict, log_text: str, wall: float) -> str:
    out = RUNS / rid
    rows = 0
    if (out / "out.csv").exists():
        with open(out / "out.csv") as f:
            rows = max(0, sum(1 for _ in f) - 1)
    head = (
        f"прогон {rid}: код {meta['rc']}, {wall:.0f} с, CSV {rows} строк; стенд {meta['stand']} "
        f"({', '.join(meta['pins']) or 'пины replay'}); live: {', '.join(meta['live']) or 'нет — всё из записи'}; "
        f"целевая скорость DA: {str(meta.get('set_speed')) + ' км/ч (как на машине)' if meta.get('set_speed') else 'по умолчанию DA'}"
    )
    if meta.get("rc") not in (0, None):
        # 27.11 (ревью): прогон упал посреди окна (segfault live-модуля) — CSV обрывок, A/B не должен давать вердикт
        head = f"❗ {head} — прогон упал (код {meta['rc']}), результат неполный"
    if meta["abs0"] is None:
        return (
            head
            + "\n❗ воспроизведение не стартовало (нет меток времени бэга в логе) — хвост лога:\n"
            + log_text[-800:]
        )
    late = meta["abs0"] - (meta["t0"] - meta.get("lead", 0))
    cover = (
        f"старт {fmt_ms(int(meta['abs0'] * 1000))}"
        + (f" (❗ на {late:.0f} с позже нужного — начало окна не воспроизведено)" if meta["abs0"] > meta["t0"] + 0.5
           else f" (на {late:.0f} с позже разгона)" if late > 2 else "")
        + f"; окно {fmt_ms(int(meta['t0'] * 1000))}–{fmt_ms(int(meta['t1'] * 1000))}"
    )
    pubs = re.findall(r"издатель (\S+) pub\.failed_total=(\d+) pub\.published_total=(\d+)", log_text)
    nodes = {}
    for name, failed, n in pubs:
        node, _, topic = name.partition("/")
        if node in ("bag_player", "") or "debug/ZMQ" in topic or "/PHB" in topic or "log_level" in topic:
            continue
        nodes.setdefault(node, []).append(
            f"{topic.rsplit('/', 1)[-1]} {n}" + (f" (сбоев {failed})" if failed != "0" else "")
        )
    zero = sorted(
        {n.rsplit("/", 1)[-1] for n, _, c in pubs if n.startswith("bag_player/") and c == "0" and "debug/ZMQ" not in n}
    )
    lines = [head, cover]
    if meta.get("artifact_retries"):
        n = len(meta["artifact_retries"])
        still = "[DA] Disabled to INIT" in log_text[max(0, log_text.find("Activated by user")) :]
        lines.append(
            f"  {'❗ ' if still else ''}DA выключался по устаревшим сигналам (дыр в записи нет — подвисание replay: "
            f"DANode на настенных часах) — повторов {n}"
            + ("; и в последнем тоже — сравнение DA в этом прогоне ненадёжно" if still else "; последний чистый")
        )
    lines += [f"  {k}: {', '.join(v[:8])}" for k, v in nodes.items()]
    errs = [ln for ln in log_text.splitlines() if "[error]" in ln and not re.search(r"MQTT|Paho|Topic not found", ln)]
    if errs:
        lines.append(f"  ошибок в логе: {len(errs)}, первая: {errs[0][-200:]}")
    if zero:
        lines.append(f"  входы без сообщений в окне: {', '.join(zero[:15])}")
    lines.append(f"  читать: replay_read / replay_stats run={rid}")
    files = [f for f in ("out.csv", "out.rrd") if (out / f).exists()]
    lines.append(
        "  файлы для человека: "
        + ", ".join(str(_host_path(out / f)) for f in files)
        + (
            f"  (rerun <файл>.rrd; CSV — PlotJuggler; калибровка камеры: {meta.get('calib')})"
            if "out.rrd" in files
            else ""
        )
    )
    return "\n".join(lines)
