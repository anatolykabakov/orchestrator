"""Метрика качания руля DA по бэгу и replay-стенды — инструменты сессии (MCP orcbags: bag_da_windows,
bag_steer_metrics, bag_replay). Метод — из разбора ADAS-54813 (скрипты .orc/replay-54813-work/rides.py, analyze.py).

Знаки (по коду navigation): a0 — центр полосы относительно машины, + влево (среднее const_coeff двух
host_line LocalMap); смещение машины = −a0; команда руля и фактический угол + влево; фаза передаточной без
инверсии, «+» — выход опережает вход. Полоса качания 0.35–0.7 Гц, передаточная — усреднённый по полосе
взаимный спектр (окно Ханна). Корреляцию для фазы не используем: на синусоиде сдвиг на полпериода и смена
знака неотличимы (так и получилась ошибочная «задержка 400–480 мс в регуляторе»).
"""

from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import shutil
import subprocess
import time

P = "/engineering/adcu/debug/ZMQ/"
FS = 100.0
BAND = (0.35, 0.7)
TOPICS = {
    "cmd": ("navigation_api/ChassisCommand", "timestamp_us,steering_wheel_angle"),
    "chassis": ("ChassisPacket", "EPS_CONV.EPS_SteeringGearAngle,ACU_01.ACU_YawRate,IBS_Status_03.IBS_VehicleSpeed"),
    "da": ("navigation/DaDebug", "da_status,controls.lat_active"),
    "lm": ("LocalMapBuilder/LocalMap", "relevant_lanes.timestamp,relevant_lanes.host_line*poly_coeff*"),
}
_HL = "relevant_lanes.host_line[{i}].curve_info.poly_coeff.{c}"


def _np():
    import numpy as np  # в контейнере есть; импорт лениво — модуль грузится и без numpy

    return np


def sod(s: str) -> float:
    h, m, x = s.split(":")
    return int(h) * 3600 + int(m) * 60 + float(x)


def hm(x: float) -> str:
    return f"{int(x // 3600):02d}:{int(x % 3600 // 60):02d}:{x % 60:04.1f}"


def _rows(root, bag, topic, fields, t0=None, t1=None):
    """Кадры топика одним проходом (bagread.frames): постраничный read() открывал бэг заново на каждую
    страницу — на целом бэге «Too many open files». Поля — по маске fields (через запятую, * — шаблон)."""
    import fnmatch

    from orchestrator.core.services.bags import read as bagread

    pats = [f.strip() for f in fields.split(",") if f.strip()]
    for ms, flat in bagread.frames(root, bag, topic, t0, t1):
        ts = ms / 1000.0
        d = __import__("datetime").datetime.fromtimestamp(ts, __import__("datetime").timezone.utc)
        sec = d.hour * 3600 + d.minute * 60 + d.second + d.microsecond / 1e6
        yield sec, {k: str(v) for k, v in flat.items() if any(fnmatch.fnmatchcase(k, p) for p in pats)}


def series(root, bag, t0=None, t1=None) -> dict:
    """Сигналы петли DA за окно (или весь бэг) → {имя: (t, x)} в UTC-секундах суток. Топики качаются окном."""
    np = _np()
    from orchestrator.core.services.bags import BagStore

    BagStore(root).fetch(bag, [p for p, _ in TOPICS.values()], window=(t0, t1) if t0 and t1 else None, pad_s=5)
    out: dict = {}

    def put(name, pairs):
        if pairs:
            t, x = zip(*sorted(pairs))
            out[name] = (np.array(t), np.array(x, dtype=float))

    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 1.0 if v == "True" else 0.0 if v == "False" else None

    r = {k: list(_rows(root, bag, *TOPICS[k], t0, t1)) for k in TOPICS}
    put(
        "cmd",
        [
            (t, num(d.get("steering_wheel_angle")))
            for t, d in r["cmd"]
            if num(d.get("steering_wheel_angle")) is not None
        ],
    )
    for name, f in (
        ("swa", "EPS_CONV.EPS_SteeringGearAngle"),
        ("yaw", "ACU_01.ACU_YawRate"),
        ("v", "IBS_Status_03.IBS_VehicleSpeed"),
    ):
        put(name, [(t, num(d.get(f))) for t, d in r["chassis"] if num(d.get(f)) is not None])
    put("da", [(t, num(d.get("da_status"))) for t, d in r["da"] if num(d.get("da_status")) is not None])
    put(
        "lat",
        [(t, num(d.get("controls.lat_active"))) for t, d in r["da"] if num(d.get("controls.lat_active")) is not None],
    )
    a0, kap, age = [], [], []
    for t, d in r["lm"]:
        lv = [num(d.get(_HL.format(i=i, c="const_coeff"))) for i in (0, 1)]
        if None in lv or not (lv[0] > 0 > lv[1]):  # левая линия +, правая − (иначе кадр без полосы)
            continue
        a0.append((t, (lv[0] + lv[1]) / 2))
        k = [num(d.get(_HL.format(i=i, c="second_order_coeff"))) for i in (0, 1)]
        if None not in k:
            kap.append((t, k[0] + k[1]))
        ts = num(d.get("relevant_lanes.timestamp"))
        if ts:
            age.append((t, t - (ts / 1000.0) % 86400))
    put("a0", a0)
    put("kap", kap)
    put("frame_age", age)
    return out


def _rs(s, k, g):
    np = _np()
    t, x = s[k]
    ok = np.isfinite(x)
    return np.interp(g, t[ok], x[ok])


def _detrend(x):
    np = _np()
    n = np.arange(len(x))
    return x - np.polyval(np.polyfit(n, x, 1), n)


def _bp(x):
    np = _np()
    X = np.fft.rfft(_detrend(x))
    f = np.fft.rfftfreq(len(x), 1 / FS)
    X[(f < BAND[0]) | (f > BAND[1])] = 0
    return np.fft.irfft(X, len(x))


def _rms(x):
    np = _np()
    return float(np.sqrt(np.mean(x**2)))


def _dom(x, lo=0.1, hi=2.0):
    np = _np()
    y = _detrend(x) * np.hanning(len(x))
    n = len(y) * 8
    p = np.abs(np.fft.rfft(y, n)) ** 2
    f = np.fft.rfftfreq(n, 1 / FS)
    m = (f >= lo) & (f <= hi)
    return float(f[m][np.argmax(p[m])])


def transfer(x, y):
    """Передаточная x→y в полосе → (|H|, фаза °, «+» = y опережает x; эквивалент мс; частота; когерентность)."""
    np = _np()
    w = np.hanning(len(x))
    X, Y = np.fft.rfft(_detrend(x) * w), np.fft.rfft(_detrend(y) * w)
    f = np.fft.rfftfreq(len(x), 1 / FS)
    m = (f >= BAND[0]) & (f <= BAND[1])
    sxx = np.sum(np.abs(X[m]) ** 2)
    sxy = np.sum(np.conj(X[m]) * Y[m])
    h = sxy / sxx
    fc = float(np.sum(f[m] * np.abs(X[m]) ** 2) / sxx)
    coh = float(abs(sxy) ** 2 / (sxx * np.sum(np.abs(Y[m]) ** 2)))
    ph = float(np.degrees(np.angle(h)))
    return float(abs(h)), ph, ph / 360 / fc * 1000, fc, coh


def find_windows(root, bag, vlo=45.0, vhi=65.0, kmax=1e-3, tmin=15.0) -> str:
    """Окна с активным DA (da_status 12 и lat_active) на прямой/пологой при vlo–vhi км/ч, не короче tmin с."""
    np = _np()
    s = series(root, bag)
    if "cmd" not in s or "da" not in s:
        return f"{bag}: нет ChassisCommand/DaDebug — DA в бэге не работал или топиков нет"
    g = np.arange(s["cmd"][0][0], s["cmd"][0][-1], 0.1)
    ok = (
        (np.abs(np.interp(g, *s["da"]) - 12) < 0.01)
        & (np.interp(g, *s["lat"]) > 0.99)
        & (_rs(s, "v", g) > vlo)
        & (_rs(s, "v", g) < vhi)
        & (np.abs(_rs(s, "kap", g)) < kmax)
    )
    v, kap, out, i = _rs(s, "v", g), _rs(s, "kap", g), [], 0
    while i < len(g):
        if ok[i]:
            j = i
            while j < len(g) and ok[j]:
                j += 1
            if g[j - 1] - g[i] >= tmin:
                out.append(
                    f"{hm(g[i])}–{hm(g[j - 1])} ({g[j - 1] - g[i]:.0f} с), {v[i:j].mean():.0f} км/ч, "
                    f"кривизна {kap[i:j].mean():+.5f}"
                )
            i = j
        i += 1
    return f"{bag}: окна DA {vlo:.0f}–{vhi:.0f} км/ч, |κ|<{kmax:g}, ≥{tmin:.0f} с:\n" + ("\n".join(out) or "нет")


def window_metrics(root, bag, t0: str, t1: str) -> str:
    np = _np()
    s = series(root, bag, t0, t1)
    need = [k for k in ("cmd", "swa", "yaw", "v", "a0") if k not in s]
    if need:
        return f"{bag} {t0}–{t1}: нет сигналов {', '.join(need)}"
    g = np.arange(sod(t0), sod(t1), 1 / FS)
    X = {k: _rs(s, k, g) for k in ("cmd", "swa", "yaw", "v", "a0")}
    da = sorted({int(round(x)) for x in np.interp(g, *s["da"])}) if "da" in s else []
    lines = [
        (
            f"{bag} {t0}–{t1}: {X['v'].mean():.1f} км/ч, da_status {da}, lat_active min "
            f"{np.interp(g, *s['lat']).min():.0f}"
            if "lat" in s
            else f"{bag} {t0}–{t1}: {X['v'].mean():.1f} км/ч"
        )
    ]
    names = {
        "cmd": "команда, °",
        "swa": "факт. руль, °",
        "yaw": "рыскание, °/с",
        "a0": "a0 (центр полосы, + влево), мм",
    }
    for k, u in names.items():
        x = X[k] * (1000 if k == "a0" else 1)
        lines.append(
            f"  {u}: rms в полосе {_rms(_bp(x)):.3f}, частота {_dom(x):.2f} Гц (в полосе {_dom(x, *BAND):.2f})"
        )
    for a, b, what in (("a0", "cmd", "°/м"), ("cmd", "swa", ""), ("cmd", "yaw", "°/с на °")):
        h, ph, ms, fc, coh = transfer(X[a], X[b])
        lines.append(
            f"  {a}→{b}: |H| {h:.3f} {what}, фаза {ph:+.0f}° ({ms:+.0f} мс, + = опережает) "
            f"на {fc:.2f} Гц, когерентность {coh:.2f}"
        )
    if "frame_age" in s:
        t, a = s["frame_age"]
        m = (t >= g[0]) & (t < g[-1])
        if m.any():
            lines.append(
                f"  кадр камеры → приём LocalMap: p50 {np.median(a[m]) * 1000:.0f} мс, "
                f"p95 {np.percentile(a[m], 95) * 1000:.0f} мс"
            )
    return "\n".join(lines)


# --- replay-стенды ---------------------------------------------------------------------------------------
STANDS_GLOB = os.path.expanduser("~/atom/.orc/replay-*")
REPLAY_TOPICS = [
    "ChassisPacket",
    "LocalMapBuilder/LocalMap",
    "LocalMapBuilder/VisionLaneMarkList",
    "Localization/FusedOdometry",
    "Odometry",
    "objects/VisionLaneMarkList",
    "CamObjectsList",
    "FusedObjectList/acc",
    "DTCReport",
    "Sys_time",
    "navigation_api/ChassisCommand",
    "navigation/DaDebug",
]


def stands() -> dict:
    """Собранные replay-стенды → {имя: версия navigation}."""
    out = {}
    for d in sorted(glob.glob(STANDS_GLOB)):
        if not os.path.exists(os.path.join(d, "build/Release/replay")):
            continue
        try:
            m = re.search(r'"navigation/([0-9][^"]*)"', open(os.path.join(d, "conan/conanfile.py")).read())
        except OSError:
            m = None
        out[os.path.basename(d)] = m.group(1) if m else "?"
    return out


def replay(
    root,
    stand: str,
    bag: str,
    t0: str,
    t1: str,
    params: str = "",
    env: str = "",
    da_on_s: float = 6.0,
    lead_s: float = 30.0,
) -> str:
    """Прогнать стенд на окне бэга (DA включается командой IVI через da_on_s с от старта, старт — за lead_s до t0)
    и сравнить команду с записью. params — «Control.yaw_rate_damp_s=0.1;…» в config/tinyware.json стенда
    на время прогона; env — «ADAS54813_PP_LATENCY_COMP=0;…» (переопределения инструментированных сборок)."""
    np = _np()
    from orchestrator.core.services.bags import BagStore

    st = stands()
    if stand not in st:
        return f"нет стенда {stand}; есть: " + ", ".join(f"{k} (navigation {v})" for k, v in st.items())
    d = os.path.join(os.path.dirname(STANDS_GLOB), stand)
    store = BagStore(root)
    p = store.params(bag)
    b0 = int(p["start_time"]) / 1e9
    day = dt.datetime.fromtimestamp(b0, dt.timezone.utc)
    sod0 = day.hour * 3600 + day.minute * 60 + day.second + day.microsecond / 1e6
    start, end = max(0.0, sod(t0) - lead_s - sod0), sod(t1) + 2 - sod0
    store.fetch(bag, REPLAY_TOPICS, window=(hm(sod0 + start), hm(sod0 + end)), pad_s=5)
    cfg = lambda n: os.path.join(
        "config", n if os.path.exists(os.path.join(d, "config", n)) else n.replace(".54813", "")
    )  # noqa: E731
    tw = os.path.join(d, "config/tinyware.json")
    lock = os.path.join(d, ".replay.lock")
    if os.path.exists(lock) and time.time() - os.path.getmtime(lock) < 1800:
        return f"стенд {stand} занят другим прогоном"
    open(lock, "w").close()
    backup = tw + ".bak"
    if os.path.exists(backup):
        # 27.11 (ревью): прошлый прогон убит (SIGKILL MCP-сервера) до finally — переопределения остались в конфиге и
        # стали бы «базой» следующих прогонов, а повтор с params затёр бы оригинал. Сначала вернуть оригинал.
        shutil.move(backup, tw)
    try:
        if params:
            shutil.copy(tw, backup)
            conf = json.load(open(tw))
            for kv in params.replace(",", ";").split(";"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    node, _, name = k.strip().partition(".")
                    conf.setdefault(node, {})[name] = json.loads(v.strip())
            json.dump(conf, open(tw, "w"), indent=2)
        e = {**os.environ, "REPLAY_DA_SET_AT_S": str(da_on_s)}
        for kv in env.replace(",", ";").split(";"):
            if "=" in kv:
                k, v = kv.split("=", 1)
                e[k.strip()] = v.strip()
        csv_out = os.path.join("out", f"tool_{int(time.time())}.csv")
        os.makedirs(os.path.join(d, "out"), exist_ok=True)
        r = subprocess.run(
            [
                "./build/Release/replay",
                "--bag-path",
                os.path.join(str(root), bag),
                "--config-path",
                "config",
                "--node-config",
                cfg("node_run_config.54813.json"),
                "--topics-config",
                cfg("topics.54813.json"),
                "--start",
                f"{start:.1f}",
                "--end",
                f"{end:.1f}",
                "--speed",
                "1",
                "--csv-out",
                csv_out,
            ],
            cwd=d,
            env=e,
            capture_output=True,
            text=True,
            timeout=1800,
            stdin=subprocess.DEVNULL,
        )
    finally:
        if params and os.path.exists(backup):
            shutil.move(backup, tw)
        os.remove(lock)
    path = os.path.join(d, csv_out)
    if not os.path.exists(path):
        return f"replay {stand} не дал CSV (код {r.returncode}): {(r.stderr or r.stdout)[-600:]}"
    return _compare(
        np,
        root,
        bag,
        t0,
        t1,
        path,
        f"{stand} (navigation {st[stand]})" + (f", {params}" if params else "") + (f", {env}" if env else ""),
    )


def _compare(np, root, bag, t0, t1, path, label) -> str:
    import csv

    with open(path) as f:
        rd = csv.reader(f)
        hdr = next(rd)
        ci = next(i for i, c in enumerate(hdr) if "ChassisCommand" in c and c.endswith("steering_wheel_angle"))
        di = next((i for i, c in enumerate(hdr) if "DaDebug" in c and "lat_active" in c), None)
        rows = []
        for r in rd:
            try:
                t = float(r[0])
                t = (
                    t
                    if t < 1e8
                    else (lambda d: d.hour * 3600 + d.minute * 60 + d.second + d.microsecond / 1e6)(
                        dt.datetime.fromtimestamp(t, dt.timezone.utc)
                    )
                )
                rows.append((t, float(r[ci]), float(r[di]) if di is not None and r[di] not in ("", None) else np.nan))
            except (ValueError, IndexError):
                continue
    if not rows:
        return f"{label}: в CSV нет команды"
    rows.sort()
    tr = np.array([x[0] for x in rows])
    g = np.arange(sod(t0), sod(t1), 1 / FS)
    if tr[0] > g[0] or tr[-1] < g[-1]:
        return f"{label}: replay не покрыл окно ({hm(tr[0])}–{hm(tr[-1])})"
    rep = np.interp(g, tr, np.array([x[1] for x in rows]))
    lat = np.array([x[2] for x in rows])
    s = series(root, bag, t0, t1)
    rec, a0 = _rs(s, "cmd", g), _rs(s, "a0", g)
    out = [
        f"replay {label}, окно {t0}–{t1}"
        + (f"; lat_active в окне {np.nanmean(np.interp(g, tr, lat)):.2f}" if not np.all(np.isnan(lat)) else "")
    ]
    for name, x in (("запись", rec), ("replay", rep)):
        h, ph, ms, _fc, coh = transfer(a0, x)
        out.append(
            f"  {name}: команда rms в полосе {_rms(_bp(x)):.3f}°, частота {_dom(x, *BAND):.2f} Гц; a0→cmd |H| "
            f"{h:.1f} °/м, фаза {ph:+.0f}° ({ms:+.0f} мс), когерентность {coh:.2f}"
        )
    for name, x in (("запись", rec), ("replay", rep)):  # не раздувает ли правка шум выше полосы качания
        X = np.fft.rfft(_detrend(x))
        f = np.fft.rfftfreq(len(x), 1 / FS)
        X[(f < 1.0) | (f > 3.0)] = 0
        out.append(f"  {name}: команда rms 1–3 Гц {_rms(np.fft.irfft(X, len(x))):.4f}°")
    c = float(np.corrcoef(_bp(rep), _bp(rec))[0, 1])
    out.append(f"  replay ↔ запись в полосе: корреляция {c:+.2f}")
    return "\n".join(out)
