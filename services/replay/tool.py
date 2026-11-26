"""Replay как инструмент: воспроизвести поведение машины на окне бэга и проверить фикс A/B.

Схема — разомкнутый стенд: входы из бэга, «живым» запускается только проверяемый модуль (live: lmb,
localization), остальное — записанные топики. Одинаковые входы, разная версия модуля → разные данные
в его выходных топиках; их пишет CSV replay (колонки sim/…, ADAS-54817).

- стенд = replay (SRC — клон adas/replay на master) + пины модулей (`build_with.sh --set`); кэш по хешу пинов;
- прогон = окно бэга [t0−lead, t1+tail] на стенде; CSV и лог — в каталоге прогона;
- A/B = запись (стенд A, всё из бэга) · A (стенд A, live) · B (стенд B, live) по колонкам в окне t0..t1;
  гейт: A должен повторять запись — иначе вывод по B не делается.
"""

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

HOME = Path(os.path.expanduser("~/atom/.orc"))
SRC = HOME / "replay-src"
STANDS = HOME / "stands"
RUNS = STANDS / "runs"

# live-модуль → флаги node_run_config. Не live — его выход берётся из записи.
LIVE = {
    "lmb": {"lmb": True, "lanes_from_recorded_lmb": False},
    "localization": {"localization": True},
}
RECORDED = {"lmb": False, "lanes_from_recorded_lmb": True, "localization": False}
# флаги node_run_config, которые не ноды (плеер, запись, часы, симуляция) — live ими не бывает
INFRA = {
    "bag_player",
    "rerun",
    "plotjuggler",
    "m_thread",
    "step_clock",
    "realtime_clock",
    "vehicle_sim",
    "vehicle_sim_kinematic",
    "scenario_driver",
    "j3_h265_decoder",
    "tap",
    "log",
    "lanes_from_recorded_lmb",
    "uss_pmb_mock",
    "navigation",
}


def node_flags(cfg: dict) -> list[str]:
    """Ноды, которые стенд replay умеет запускать вживую: булевы флаги node_run_config, кроме инфраструктуры
    (README replay: lmb, localization, parking, tsr, tlr, sea, ldw, ta, blis, rcta, ahb, …). Новая нода
    появляется здесь, как только её флаг добавили в replay — обёртку менять не нужно."""
    return sorted(k for k, v in cfg.items() if isinstance(v, bool) and k not in INFRA)


# колонки по умолчанию для A/B по live-модулю
FOCUS = {
    # host — полосы LMB (VisionLaneMarkList), lmbh — его LocalMap.host_lane (дуга + far-horizon сегмент,
    # ADAS-52774), j3 — сырой J3 на тех же входах: докуда видно на самом деле
    "lmb": "lmb/probe/j3_*_range_m,lmb/probe/host_*_range_m,lmb/probe/lmbh_*_range_m,lmb/probe/host_*_y_at_30,"
    "lmb/probe/lmbh_*_y_at_60,ACCPlannerState/cipv_id,DaDebug/cipv_distance_m,DaDebug/lat_active,"
    "LocalMap/input_status",
    "localization": "localization/fused/velocity/x,localization/fused/position/*",
}
# Условие, без которого сравнение по live-модулю ничего не доказывает: колонка (маска) → (не сработало?, текст).
# 18.11, A/B LMB!182: во всех окнах DA не рулил и input_status ни разу не «потерян» — «B не отличается от A»
# читалось как «регресса нет».
TRIGGERS = {
    "DaDebug/lat_active": (lambda st: st.get("max") == 0, "DA в окне ни разу не рулил (lat_active = 0)"),
    "LocalMap/input_status": (lambda st: st.get("min") == st.get("max"), "input_status в окне не менялся"),
}
RUN_WAIT_S = 1800
CAMERA = ["/J3/debug/ZMQ/camera", "/J3/debug/ZMQ/camera_meta"]  # для rrd: кадр J3 с наложением линий
HEAVY = re.compile(r"image|rgb|h265|raw2rgb|camera_frame|lidar|point_cloud|ParkingMap|uss", re.I)
_STAMP = re.compile(r"\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+)\]")
_SEG = re.compile(r"(\d{4})_(\d\d)_(\d\d)_(\d\d)_(\d\d)_(\d\d)\.bin$")


def _store(root) -> BagStore:
    return BagStore(root)


def _zone_s(store: BagStore, bag: str) -> float:
    return float(store.params(bag).get("zone_delta_hours") or 0) * 3600


# --- стенды ------------------------------------------------------------------------------------
def _bag_pins(store: BagStore, bag: str) -> dict:
    """Пакеты сборки, на которой записан бэг (паспорт: «пакеты (conan.lock коммита): name ver@chan, …»)."""
    from orchestrator.services.bags import passport

    text = passport(store, bag)
    line = next((ln for ln in text.splitlines() if "пакеты (conan.lock коммита)" in ln), "")
    return {m.group(1): f"{m.group(1)}/{m.group(2)}" for m in re.finditer(r"([\w.+-]+) (\S+@[\w/.-]+)", line)}


def _resolve(spec: str, store: BagStore | None, bag: str) -> str:
    """«pkg/ver@chan» — как есть; «pkg@bag» — версия из сборки бэга; «pkg@mr-N» — пакет, опубликованный
    пайплайном MR (лог conan upload его последнего пайплайна)."""
    spec = spec.strip()
    name, _, how = spec.partition("@")
    if "/" in name:
        return spec
    if how == "bag":
        if not bag or store is None:
            raise BagError(f"{spec}: нужен bag")
        pins = _bag_pins(store, bag)
        if name not in pins:
            raise BagError(f"{spec}: в паспорте бэга нет {name} (есть: {', '.join(pins) or '—'})")
        return pins[name]
    m = re.fullmatch(r"mr-?(\d+)", how)
    if m:
        from orchestrator.services import facts
        from orchestrator.services.gitlab_api.live import GitlabLive

        project = facts.packages().get(name)
        if not project:
            raise BagError(f"{spec}: репо пакета {name} не знаю (fix_pipeline.packages)")
        pubs = GitlabLive().published(f"{project}!{m.group(1)}", ["publish", "cpp_publish"])
        ref = next((p["ref"] for p in pubs if p["ref"].startswith(f"{name}/")), "")
        if not ref:
            raise BagError(f"{spec}: пайплайн {project}!{m.group(1)} не опубликовал {name} (ещё идёт или упал)")
        return ref
    raise BagError(f"пин «{spec}»: нужен pkg/ver@chan, pkg@bag или pkg@mr-N")


LOCKS = STANDS / "locks"
ALIASES = {"adcu": "adas/mw/adcu/adcu_soc_sw"}


def _lock_of(spec: str) -> tuple[str, Path]:
    """«lock@<project>!N» (adcu!2830 — сокращение) → (метка с head-sha, путь к conan.lock MR на его head);
    «lock@<project>» без !N — лок головы master (стенд A для проверки MR adcu на регресс).
    Версии из лока берутся только для пакетов, которые replay вообще требует (build_with.sh --from-lock)."""
    from orchestrator.services.gitlab_api.live import GitlabLive

    ref = spec.partition("@")[2]
    m = re.fullmatch(r"([\w./-]+?)(?:!(\d+))?", ref)
    if not m:
        raise BagError(f"«{spec}»: нужен lock@<project>[!N], например lock@adcu!2830 или lock@adcu")
    project = ALIASES.get(m.group(1), m.group(1))
    gl = GitlabLive()
    if m.group(2):
        sha = gl.mr_state(project, int(m.group(2))).get("sha") or ""
        what = f"{project}!{m.group(2)}"
    else:
        import urllib.parse as up

        br = gl.cli.json("GET", f"/api/v4/projects/{up.quote(project, safe='')}/repository/branches/master") or {}
        sha = (br.get("commit") or {}).get("id", "")
        what = f"{project}@master"
    if not sha:
        raise BagError(f"{what}: не нашёл head")
    text = ""
    for path in ("conan/conan.lock", "conan.lock"):
        text = gl.raw_file(project, path, sha) or ""
        if text:
            break
    if not text:
        raise BagError(f"{what}: conan.lock не нашёл")
    LOCKS.mkdir(parents=True, exist_ok=True)
    path = LOCKS / f"{project.replace('/', '__')}_{m.group(2) or 'master'}_{sha[:10]}.lock"
    path.write_text(text)
    return f"lock {what}@{sha[:8]}", path


def _src_sha() -> str:
    return subprocess.run(["git", "-C", str(SRC), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def _alive(pidfile: Path) -> bool:
    """Сборка ещё идёт. Зомби (завершилась, но PID 1 контейнера её не прибрал) — не идёт."""
    try:
        pid = int(pidfile.read_text())
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return True
    if fields[0] == "Z":
        return False
    # 26.11 (ревью): после рестарта контейнера PID из старого файла достаётся другому процессу — готовый стенд
    # навсегда «собирался». Процесс, стартовавший позже записи pid-файла, — не наш
    try:
        boot = next(float(ln.split()[1]) for ln in Path("/proc/stat").read_text().splitlines() if ln.startswith("btime"))
        started = boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")
        if started > pidfile.stat().st_mtime + 5:
            return False
    except (OSError, ValueError, IndexError, StopIteration):
        pass
    return True


def stands() -> str:
    STANDS.mkdir(parents=True, exist_ok=True)
    rows = []
    for meta in sorted(STANDS.glob("s-*.json")):
        m = json.loads(meta.read_text())
        sid = meta.stem
        state = (
            "готов"
            if (STANDS / sid / "build/Release/replay").exists()
            else "собирается" if _alive(STANDS / f"{sid}.building") else "не собран (см. лог)"
        )
        rows.append(
            f"{sid}: {', '.join(m['pins']) or 'пины replay'} — {state}; {m.get('replay') or 'replay ' + m['src'][:8]}"
        )
    return "\n".join(rows) or "стендов нет"


def _replay_ref(spec: str) -> tuple[str, str]:
    """Версия самого replay для стенда: «replay@master» (по умолчанию), «replay@!71» (ветка MR), «replay@<ветка>»,
    «replay@<sha>» → (метка, sha). Раньше версию задавал ручной checkout SRC на ветку (стенды для !2830 —
    на неслитом !71). Сеть недоступна — текущий HEAD клона."""
    ref = spec.partition("@")[2].strip() or "master"
    branch, label = ref, f"replay@{ref}"
    if ref.startswith("!"):
        from orchestrator.services.gitlab_api.live import GitlabLive

        m = GitlabLive().get_mr(f"adas/replay{ref}") or {}
        branch = m.get("branch") or m.get("source_branch") or ""
        if not branch:
            raise BagError(f"{spec}: MR adas/replay{ref} не найден")
    if re.fullmatch(r"[0-9a-f]{7,40}", branch):
        sha = subprocess.run(
            ["git", "-C", str(SRC), "rev-parse", branch], capture_output=True, text=True
        ).stdout.strip()
    else:
        f = subprocess.run(["git", "-C", str(SRC), "fetch", "-q", "origin", branch], capture_output=True, text=True)
        sha = subprocess.run(
            ["git", "-C", str(SRC), "rev-parse", "FETCH_HEAD" if f.returncode == 0 else "HEAD"],
            capture_output=True,
            text=True,
        ).stdout.strip()
    if not sha:
        raise BagError(f"{spec}: версию replay не нашёл")
    return f"{label}@{sha[:8]}", sha


def stand(pins: list[str], root=None, bag: str = "") -> str:
    """Стенд под пины: готов — его id; нет — запускает сборку в фоне (минуты–десятки минут). Версия replay —
    пин replay@… (по умолчанию master), не ручной checkout клона."""
    if not (SRC / ".git").exists():
        return f"нет клона adas/replay в {SRC}"
    store = _store(root) if root else None
    rp = [p.strip() for p in pins if p.strip().startswith("replay@")]
    rlabel, src = _replay_ref(rp[0] if rp else "replay@master")
    pins = [p for p in pins if not p.strip().startswith("replay@")]
    locks = [_lock_of(p.strip()) for p in pins if p.strip().startswith("lock@")]
    refs = sorted(_resolve(p, store, bag) for p in pins if p.strip() and not p.strip().startswith("lock@"))
    refs = [label for label, _ in locks] + refs  # метка лока — в id и в списке стендов
    sid = "s-" + hashlib.sha1((src + "|" + "|".join(refs)).encode()).hexdigest()[:10]
    what_replay = rlabel
    STANDS.mkdir(parents=True, exist_ok=True)
    d, log, pid = STANDS / sid, STANDS / f"{sid}.log", STANDS / f"{sid}.building"
    what = ", ".join(refs + [what_replay])
    if (d / "build/Release/replay").exists() and not _alive(pid):
        return f"стенд {sid} готов: {what}"
    if _alive(pid):
        tail = log.read_text(errors="replace").strip().splitlines()[-1:] if log.exists() else []
        return f"стенд {sid} собирается ({what}); последняя строка лога: {tail[0][:200] if tail else '—'}"
    if log.exists() and "REPLAY_BIN=" not in log.read_text(errors="replace") and d.exists():
        err = [
            ln
            for ln in log.read_text(errors="replace").splitlines()
            if re.search(r"error:|CMake Error|ERROR:|ConanException", ln)
        ][-5:]
        # без ошибок в логе — сборку оборвали (перезапуск контейнера убил фоновый процесс): собрать заново
        if err and not os.environ.get("ORC_REPLAY_REBUILD"):
            return f"стенд {sid} ({what}) не собрался; лог {log}:\n" + "\n".join(e[:300] for e in err)
    (STANDS / f"{sid}.json").write_text(
        json.dumps({"pins": refs, "src": src, "replay": rlabel, "started": time.time()})
    )
    if not d.exists():
        prune()  # новый стенд — повод убрать давно не нужные (место: стенды по ~300 МБ, rrd по сотням МБ)
    if (
        not d.exists()
    ):  # рабочая копия нужной версии replay; build_with.sh из неё же и существующий --out переиспользует
        subprocess.run(["git", "-C", str(SRC), "worktree", "prune"], capture_output=True)
        w = subprocess.run(
            ["git", "-C", str(SRC), "worktree", "add", "-q", "--detach", str(d), src], capture_output=True, text=True
        )
        if w.returncode != 0:
            return f"стенд {sid}: не создал рабочую копию replay {rlabel}: {w.stderr[-300:]}"
    args = ["bash", str(d / "scripts/build_with.sh"), "--out", str(d)]
    for _, path in locks[:1]:  # build_with.sh принимает один лок; --set применяются поверх него
        args += ["--from-lock", str(path)]
    for r in refs[len(locks) :]:
        args += ["--set", r]
    from orchestrator.services.vcs.heavy import wrap

    args = wrap(args)  # сборка стенда — тоже тяжёлая работа: ждёт слот (services/vcs/heavy.py)
    with open(log, "w") as f:
        p = subprocess.Popen(
            args, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, cwd=str(d)
        )
    pid.write_text(str(p.pid))
    return f"стенд {sid} ({what}) — сборка запущена, обычно 5–20 мин; повтори replay_stand с теми же пинами"


# --- прогон ------------------------------------------------------------------------------------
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
    store.fetch(bag, [RECORDED_PLANNER], window=(fmt_ms(int(a * 1000)), fmt_ms(int(b * 1000))), pad_s=1)
    v = [
        float(f["target_speed"])
        for _, f in bagread.frames(root, bag, RECORDED_PLANNER, fmt_ms(int(a * 1000)), fmt_ms(int(b * 1000)))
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
            for ms, _ in bagread.frames(root, bag, t, fmt_ms(int(t_from * 1000)), fmt_ms(int(t_to * 1000))):
                if prev is not None and (ms - prev) / 1000 >= SIGNAL_GAP_S:
                    out.append(f"{t.rsplit('/', 1)[-1]} {fmt_ms(prev)} +{(ms - prev) / 1000:.2f} с")
                prev = ms
        except BagError:
            continue
    return out


def _player_start(bag_dir: Path, zone_s: float, topics: list[str]) -> float:
    """t=0 плеера — начало самого раннего скачанного сегмента среди проигрываемых топиков (скачанные, но не
    проигрываемые, например Localization/Debug, его не сдвигают). Имена сегментов — местное время."""
    from orchestrator.services.bags import topic_dir

    best = None
    files = [f for t in topics for f in (bag_dir / topic_dir(t)).glob("*.bin")]
    for f in files:
        m = _SEG.search(f.name)
        if m:
            t = dt.datetime(*map(int, m.groups()), tzinfo=dt.timezone.utc).timestamp() - zone_s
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
    store.fetch(bag, topics + cam, window=(fmt_ms(int((a - lead_s) * 1000)), fmt_ms(int((b + tail_s) * 1000))), pad_s=3)
    bag_dir = Path(str(store.root)) / bag
    return store, zone, a, b, topics, bag_dir, _player_start(bag_dir, zone, topics)


def _params_tag(*parts) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:6]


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
    text = (out / "replay.log").read_text(errors="replace")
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


def _host_path(p: Path) -> Path:
    """Путь на хосте: в контейнере ~/atom — /workspace/atom, у человека — ~/atom."""
    host = os.environ.get("ORC_HOST_ATOM", "~/atom")
    s = str(p)
    if host and s.startswith(str(Path(os.path.expanduser("~/atom")))):
        return Path(host + s[len(str(Path(os.path.expanduser("~/atom")))) :])
    return p


# --- tap: полные сообщения выхода нод ---------------------------------------------------------------
# CSV plotjuggler — пробы и скаляры: полоса видна в нескольких точках, отсутствие стороны — только как «строки нет».
# Tap (pyreplay + TapNode) отдаёт сообщение целиком: valid/статусы сторон, дуга (коэффициенты, start_x, length).
# Выбранные поля пишутся CSV прогона (строка = сообщение), дальше — те же replay_read/stats/diff, формулы и over.
TAP_TOPICS = (
    "LocalMap",
    "VisionLaneMarkList",
    "FusedObjectList/acc",
    "ACCPlannerState",
    "odom",
    "fused_odom",
    "localization",
    "ldw",
    "tsr",
    "tlr",
    "sea",
    "ta",
    "blis",
    "rcta",
    "ahb",
)
TAP_RUNNER = Path(__file__).with_name("tap_run.py")
DEFAULT_CALIB = "config/share/atom/calibrations/configs/15_PT-1011/calibrations"


def _pyreplay(d: Path) -> bool:
    return any((d / "build/Release/pyreplay").glob("core*.so"))


_PY_ERR = re.compile(r"\berror:|CMake Error|^ERROR:|ninja: build stopped|make(?:\[\d+\])?: \*\*\*")


def _python_build(stand_id: str) -> str:
    """Биндинги pyreplay на готовом стенде, в фоне (~2–3 мин). Два шага: conan build с build_python_bindings —
    рецепт переводит зависимости на fPIC (иначе модуль не линкуется: статическая калибровка без -fPIC); затем
    BUILD_PYTHON_BINDINGS=ON в кэше CMake явно — тулчейн conan пишет ON без FORCE, а кэш первой сборки держит OFF."""
    d, log, pid = STANDS / stand_id, STANDS / f"{stand_id}.py.log", STANDS / f"{stand_id}.py.building"
    if _alive(pid):
        return f"стенд {stand_id}: биндинги pyreplay собираются (лог {log}); повтори replay_tap через пару минут"
    if log.exists() and not _pyreplay(d):
        # 26.11 (ревью): подстрока «error» есть в каждом успешном логе (absl::strerror) — прерванная сборка (рестарт
        # контейнера) навсегда считалась упавшей. Ошибка — строки компилятора/CMake/conan; иначе пересобираем
        err = [ln for ln in log.read_text(errors="replace").splitlines() if _PY_ERR.search(ln)][-3:]
        if err:
            return f"стенд {stand_id}: биндинги pyreplay не собрались (лог {log}):\n" + "\n".join(e[:300] for e in err)
    from orchestrator.services.vcs.heavy import wrap

    cmd = (
        'conan build conan -s build_type=Release -o "&:build_python_bindings=True" --lockfile=conan/conan.lock '
        "--lockfile-partial --build=missing --deployer=atom_assets --deployer-folder=config && "
        "cmake -DBUILD_PYTHON_BINDINGS=ON build/Release && cmake --build build/Release -j8"
    )
    with open(log, "w") as f:
        p = subprocess.Popen(
            wrap(["bash", "-c", cmd]), stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True, cwd=str(d),
        )
    pid.write_text(str(p.pid))
    return (
        f"стенд {stand_id}: собираю биндинги pyreplay для tap (2–3 мин, разово); повтори replay_tap. ❗ conan заново "
        "развернёт config/share стенда — ручные правки конфигов нод (lmb.json и т.п.) пропадут, верни их после сборки"
    )


def _tap_fields(topics: list[str], fields: str) -> dict[str, list[str]] | str:
    """«LocalMap.host_lane.left.valid, LocalMap.host_lane.left.line@20» → {топик: [пути]}; топик можно не писать,
    если он один."""
    out: dict[str, list[str]] = {t: [] for t in topics}
    for f in [x.strip() for x in fields.split(",") if x.strip()]:
        t = next((t for t in sorted(topics, key=len, reverse=True) if f.startswith(t + ".")), None)
        if t is None and len(topics) == 1:
            t, f = topics[0], topics[0] + "." + f
        if t is None:
            return f"поле «{f}»: начни с топика ({', '.join(topics)}), например {topics[0]}.<путь>"
        out[t].append(f[len(t) + 1 :])
    return out


def _tap_runner(d: Path, spec: dict, out: Path, timeout: float) -> tuple[int, str]:
    (out / "tap.json").write_text(json.dumps(spec))
    env = {**os.environ, "PYTHONPATH": f"{d / 'build/Release'}:{d / 'scripts'}"}
    with open(out / "replay.log", "w") as log:
        r = subprocess.run(
            [sys.executable, str(TAP_RUNNER), str(out / "tap.json")],
            cwd=d, stdout=subprocess.PIPE, stderr=log, stdin=subprocess.DEVNULL, text=True, env=env, timeout=timeout,
        )
    return r.returncode, r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""


def tap(
    root,
    stand_id: str,
    bag: str,
    t0: str,
    t1: str,
    topics: str,
    fields: str = "",
    live: str = "",
    lead_s: float = 5.0,
    calib: str = "",
) -> str:
    """Окно бэга через pyreplay с tap → CSV выбранных полей сообщений (id прогона для replay_read/stats/diff).
    Без fields — список путей полей топиков (что можно выбрать). DA через tap не включается (pyreplay не умеет
    --da-on-at): выход DA (ACCPlannerState) — с выключенным DA; для модулей до DA (LMB, локализация) не важно."""
    d = STANDS / stand_id
    if not (d / "build/Release/replay").exists():
        return f"стенда {stand_id} нет или не собран; есть:\n{stands()}"
    want = [t.strip() for t in topics.split(",") if t.strip()]
    bad = [t for t in want if t not in TAP_TOPICS]
    if not want or bad:
        return f"topics: {', '.join(bad) or 'пусто'} — tap умеет только: {', '.join(TAP_TOPICS)}"
    if not _pyreplay(d):
        return _python_build(stand_id)
    tmp = RUNS / f"tap-schema-{stand_id}"
    prefixes = [f.strip().rstrip("*") for f in fields.split(",") if f.strip()]
    if not fields.strip() or all(f.strip().endswith("*") for f in fields.split(",") if f.strip()):
        tmp.mkdir(parents=True, exist_ok=True)
        spec = {"topics": want, "schema_out": str(tmp / "schema.json")}
        rc, _ = _tap_runner(d, spec, tmp, 300)
        if rc != 0 or not (tmp / "schema.json").exists():
            return f"схема полей не получилась (лог {tmp / 'replay.log'})"
        sch = json.loads((tmp / "schema.json").read_text())
        lines = ["fields — пути полей через запятую (Топик.путь; [i] — элемент, без [i] — число элементов, "
                 "линия@x — y полинома на x м). Поля топиков:"]
        for t, paths in sch.items():
            if paths and prefixes:  # «LocalMap.host_lane.*» — только эта ветка
                paths = [x for x in paths if any((t + "." + x).startswith(pre) for pre in prefixes)]
            more = f" … ещё {len(paths) - 150} (сузь: fields=<Топик.ветка>.*)" if paths and len(paths) > 150 else ""
            lines.append(f"{t}: " + (", ".join(paths[:150]) + more if paths else "тип не найден / ветки нет"))
        return "\n".join(lines)
    fmap = _tap_fields(want, fields)
    if isinstance(fmap, str):
        return fmap
    mods = [m.strip() for m in live.split(",") if m.strip()]
    flags = node_flags(json.loads((d / "config/node_run_config.json").read_text()))
    if [m for m in mods if m not in LIVE and m not in flags]:
        return f"live: такой ноды в стенде нет; можно: {', '.join(sorted(set(LIVE) | set(flags)))}"
    w = _prepare(root, d, bag, t0, t1, lead_s, 2.0)
    if isinstance(w, str):
        return w
    store, zone, a, b, _topics, bag_dir, p0 = w
    calib_path = DEFAULT_CALIB
    if calib:
        found = sorted((d / "config/share/atom/calibrations/configs").glob(f"*_{calib}"))
        if not found:
            return f"калибровки машины {calib} нет"
        calib_path = str(found[0] / "calibrations")
    cfg = json.loads((d / "config/node_run_config.json").read_text())
    cfg.update(RECORDED)
    for m in mods:
        cfg.update(LIVE.get(m) or {m: True})
    rid = (f"{stand_id}-{bag[4:]}-{fmt_ms(int(a * 1000))[:8].replace(':', '')}-tap-{'+'.join(mods) or 'rec'}-"
           + _params_tag(t1, lead_s, calib, topics, fields))
    out = RUNS / rid
    out.mkdir(parents=True, exist_ok=True)
    os.utime(out)
    (out / "node_run_config.json").write_text(json.dumps(cfg, indent=2))
    start, end = max(0.0, a - lead_s - p0), b + 2.0 - p0
    spec = {
        "config": "config",
        "node_config": str(out / "node_run_config.json"),
        "calibration": calib_path,
        "bag_dir": str(bag_dir),
        "start": start,
        "end": end,
        "topics": want,
        "fields": fmap,
        "out": str(out / "out.csv"),
    }
    from orchestrator.services.vcs.heavy import slot

    lock = open(STANDS / f"{stand_id}.run.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)  # стенд один на прогон (run и tap делят build/Release и config)
    t_wall = time.time()
    try:
        with slot(f"replay tap {stand_id} {bag} {t0}"):
            rc, res = _tap_runner(d, spec, out, max(600, 6 * (end - start) + 120))
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    try:
        info = json.loads(res)
    except ValueError:
        tail = (out / "replay.log").read_text(errors="replace").strip().splitlines()[-5:]
        return f"❗ tap {rid}: код {rc}; лог {out / 'replay.log'}:\n" + "\n".join(x[:300] for x in tail)
    meta = {"stand": stand_id, "bag": bag, "t0": a, "t1": b, "lead": lead_s, "live": mods, "abs0": 0.0,
            "zone": zone, "rc": rc, "tap": want, "calib": calib or "PT-1011",
            "pins": json.loads((STANDS / f"{stand_id}.json").read_text())["pins"]}
    (out / "run.json").write_text(json.dumps(meta))
    _, header, rows = _load(rid)
    inside = [r for r in rows if r and a <= float(r[0]) <= b]
    empty = [_short(c) for i, c in enumerate(header) if i and not any(i < len(r) and r[i] != "" for r in inside)]
    lines = [f"tap {rid}: код {rc}, {time.time() - t_wall:.0f} с; сообщений в окне {len(inside)} (строка CSV = сообщение)",
             "  по топикам (весь прогон с разгоном): " + ", ".join(f"{t} {n}" for t, n in info["counts"].items())]
    if info.get("types_missing"):
        lines.append(f"  ❗ типов нет в adas_spec Python: {', '.join(info['types_missing'])} — их поля пусты")
    if info.get("unmatched"):
        lines.append("  ❗ сообщения с топиков, не сопоставленных ни с одним из topics (не в CSV): "
                     + ", ".join(f"{k} {v}" for k, v in info["unmatched"].items()))
    if any(info.get("unparsed", {}).values()):
        lines.append("  ❗ не разобрались: " + ", ".join(f"{t} {n}" for t, n in info["unparsed"].items() if n))
    if empty:
        lines.append(f"  пусты во всём окне: {', '.join(empty)} — поле не заполнено или нет в этой версии adas-spec")
    lines.append(f"  колонки: {', '.join(_short(c) for c in header[1:])}")
    lines.append(f"  читать: replay_read / replay_stats run={rid} (маски, формулы «имя=…», over)")
    return "\n".join(lines)


# --- чтение CSV --------------------------------------------------------------------------------
def _load(rid: str):
    out = RUNS / rid
    if not (out / "run.json").exists():
        have = sorted(p.name for p in RUNS.glob("*") if (p / "run.json").exists())[-10:]
        raise BagError(f"прогона {rid} нет; последние: {', '.join(have) or '—'}")
    meta = json.loads((out / "run.json").read_text())
    if meta.get("abs0") is None and (out / "replay.log").exists():
        # прогон до 26.11 с бэгом около полуночи UTC: старт не нашёлся (_bag_days) — досчитываем из его лога;
        # zone в run.json пишется с fb3a98e — у старых берём из бэга
        zone = meta.get("zone")
        if zone is None and meta.get("bag"):
            try:
                from orchestrator.services.bags.read import env_root

                zone = _zone_s(BagStore(env_root()), meta["bag"])
            except Exception:  # noqa: BLE001 — бэга нет локально: досчитать не из чего
                zone = None
        if zone is not None:
            log = (out / "replay.log").read_text(errors="replace")
            lo, hi = meta["t0"] - meta.get("lead", 0) - 120, meta["t1"] + 120
            meta["abs0"] = _abs0(log, _bag_days(lo, hi, zone), zone, (lo, hi))
    with open(out / "out.csv") as f:
        rows = list(csv.reader(f))
    return meta, rows[0] if rows else [], rows[1:]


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
    hits = [
        i for i, c in enumerate(header) if i and (_short(c) == tail or _short(c).endswith("/" + tail))
    ]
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
    ok = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Name, ast.Load, ast.Call)
    ok_ops = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.USub, ast.UAdd)
    refs = {}
    for node in ast.walk(tree):
        if isinstance(node, ok_ops):
            continue
        if not isinstance(node, ok):
            raise BagError(f"формула «{expr.strip()}»: {type(node).__name__} нельзя (числа, колонки, + - * / **, abs/min/max)")
        if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
            raise BagError(f"формула «{expr.strip()}»: только числа")
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            node.value = float(node.value)  # 9**9**9 целыми — часы в однопоточном MCP; float — OverflowError
        if isinstance(node, ast.Call) and not (isinstance(node.func, ast.Name) and node.func.id in _FUNCS):
            raise BagError(f"формула «{expr.strip()}»: из функций только abs/min/max")
        if isinstance(node, ast.Name) and node.id not in _FUNCS:
            refs[node.id] = _resolve_col(node.id, header)
    return compile(tree, "<formula>", "eval"), refs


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


def _cols(rid: str, columns: str):
    """Прогон + колонки запроса (маски и формулы) → (meta, header, rows, индексы)."""
    meta, header, rows = _load(rid)
    masks, specs = [], []
    for c in _split_cols(columns):
        m = _FORMULA.match(c)
        if m:
            specs.append((m[1], float(m[2] or 0.0), m[3]))
        else:
            masks.append(c)
    names = _formulas(header, rows, specs) if specs else []
    idx = _pick(header, ",".join(masks)) if masks else []
    return meta, header, rows, idx + [header.index(n, len(header) - len(names)) for n in names]


def _window(meta, rows, t0, t1):
    base = meta["abs0"] or 0.0
    lo = parse_time(t0, meta["bag"], None) / 1000 if t0 else meta["t0"]
    hi = parse_time(t1, meta["bag"], None) / 1000 if t1 else meta["t1"]
    for r in rows:
        try:
            t = base + float(r[0])
        except (ValueError, IndexError):
            continue
        if lo <= t <= hi:
            yield t, r


def read(rid: str, columns: str, t0: str = "", t1: str = "", every: int = 1, limit: int = 40) -> str:
    meta, header, rows, idx = _cols(rid, columns)
    if not idx:
        return f"колонок по «{columns}» нет; примеры: " + ", ".join(_short(c) for c in header[1:40:3])
    out, n = [], 0
    for t, r in _window(meta, rows, t0, t1):
        vals = [(header[i], r[i]) for i in idx if i < len(r) and r[i] != ""]
        if not vals:
            continue
        n += 1
        if (n - 1) % max(1, every):
            continue
        out.append(fmt_ms(int(t * 1000)) + "  " + "  ".join(f"{_short(c)}={v}" for c, v in vals))
        if len(out) >= limit:
            out.append(f"… ещё есть (every / сузь окно)")
            break
    return "\n".join(out) or "в окне значений нет"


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
    if st.get("cat"):
        return f"{st['mode']:g} ({st['share']:.0%}); {st['values']}"
    over = _fmt_over(st, spans)
    return f"{st['med']:.2f} [{st['min']:.2f}…{st['max']:.2f}] n={st['n']}" + (f"; {over}" if over else "")


def column_stats(rid: str, columns: str, t0: str = "", t1: str = "", over: float | None = None) -> dict:
    meta, header, rows, idx = _cols(rid, columns)
    vals = {header[i]: [] for i in idx}
    for t, r in _window(meta, rows, t0, t1):
        for i in idx:
            if i < len(r) and r[i] != "":
                vals[header[i]].append((t, r[i]))
    return {_short(c): _col_stats(v, over) for c, v in vals.items()}


def stats(rid: str, columns: str, t0: str = "", t1: str = "", over: float | None = None) -> str:
    res = column_stats(rid, columns, t0, t1, over)
    if not res:
        return f"колонок по «{columns}» нет"
    lines = []
    for c, st in res.items():
        lines.append(f"{c}: {_fmt_stats(st, spans=5)}")
        if st.get("changes") and len(st["changes"]) > 1:
            lines.append("    смены: " + " ".join(st["changes"][:12]) + (" …" if len(st["changes"]) > 12 else ""))
    return "\n".join(lines)


def _series(rid: str, columns: str, t0: str = "", t1: str = "") -> dict:
    """Колонки прогона → {имя: [(t_abs, value)]} в окне."""
    meta, header, rows, idx = _cols(rid, columns)
    out = {_short(header[i]): [] for i in idx}
    for t, r in _window(meta, rows, t0, t1):
        for i in idx:
            if i < len(r) and r[i] != "":
                try:
                    out[_short(header[i])].append((t, float(r[i])))
                except ValueError:
                    pass
    return out


def _on_grid(series: list, grid: list) -> list:
    """Последнее значение не старше 0.2 с к каждому моменту сетки, иначе None."""
    out, j = [], 0
    for g in grid:
        while j + 1 < len(series) and series[j + 1][0] <= g:
            j += 1
        out.append(series[j][1] if series and series[j][0] <= g and g - series[j][0] <= 0.2 else None)
    return out


def diff(run_a: str, run_b: str, columns: str, t0: str = "", t1: str = "", step: float = 0.05) -> dict:
    """Покадрово A против B на общей сетке (шаг step c): непрерывные — corr, rms и max |B−A|; статусы и id —
    доля совпавших кадров и первое расхождение."""
    a, b = _series(run_a, columns, t0, t1), _series(run_b, columns, t0, t1)
    res = {}
    for c in a:
        sa, sb = a[c], b.get(c, [])
        if not sa or not sb:
            res[c] = {"n": 0}
            continue
        lo, hi = max(sa[0][0], sb[0][0]), min(sa[-1][0], sb[-1][0])
        grid = [lo + k * step for k in range(int((hi - lo) / step) + 1)]
        pa, pb = _on_grid(sa, grid), _on_grid(sb, grid)
        pairs = [(g, x, y) for g, x, y in zip(grid, pa, pb) if x is not None and y is not None]
        if not pairs:
            res[c] = {"n": 0}
            continue
        xs, ys = [x for _, x, _ in pairs], [y for _, _, y in pairs]
        cat = len(set(xs) | set(ys)) <= 12 and all(v == int(v) for v in xs + ys)
        d = {"n": len(pairs), "cat": cat}
        if cat:
            same = sum(1 for x, y in zip(xs, ys) if x == y)
            first = next((g for g, x, y in pairs if x != y), None)
            d.update(same=same / len(pairs), first=first)
        else:
            dif = [y - x for x, y in zip(xs, ys)]
            mx, my = statistics.fmean(xs), statistics.fmean(ys)
            sx = sum((x - mx) ** 2 for x in xs) ** 0.5
            sy = sum((y - my) ** 2 for y in ys) ** 0.5
            cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
            k = max(range(len(dif)), key=lambda i: abs(dif[i]))
            d.update(
                corr=cov / (sx * sy) if sx and sy else (1.0 if not any(dif) else 0.0),
                rms=(sum(v * v for v in dif) / len(dif)) ** 0.5,
                max=abs(dif[k]),
                at=pairs[k][0],
                scale=max(abs(v) for v in xs) or 1.0,
            )
        res[c] = d
    return res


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


def diff_text(run_a: str, run_b: str, columns: str, t0: str = "", t1: str = "") -> str:
    return "\n".join(f"{c}: {_fmt_diff(d)}" for c, d in diff(run_a, run_b, columns, t0, t1).items()) or "колонок нет"


# --- A/B ---------------------------------------------------------------------------------------
def _same(x: dict, y: dict) -> bool:
    if not x.get("n") or not y.get("n"):
        return x.get("n", 0) == y.get("n", 0)
    if x.get("cat") and y.get("cat"):
        return x["mode"] == y["mode"]
    return abs(x["med"] - y["med"]) <= max(0.3, 0.1 * abs(y["med"]))


def ab(
    root,
    bag: str,
    t0: str,
    t1: str,
    a: str,
    b: str,
    live: str,
    columns: str = "",
    lead_s: float = 15.0,
    rrd: bool = False,
    calib: str = "",
    over: float | None = None,
) -> str:
    mods = [m.strip() for m in live.split(",") if m.strip()]
    if not mods:
        return "live: какую ноду проверяем (флаг node_run_config стенда: lmb, localization, tsr, sea, …) — она вживую, остальное из записи"
    columns = columns or ",".join(FOCUS.get(m, "") for m in mods)
    if not columns.strip(","):
        return (
            f"columns: какие колонки сравнивать для {live} — колонки выхода ноды в CSV прогона "
            "(replay_read по прогону покажет заголовок); для lmb / localization есть по умолчанию"
        )
    runs = {}
    for label, sid, lv in (("запись", a, ""), ("A", a, live), ("B", b, live)):
        s = run(root, sid, bag, t0, t1, lv, lead_s=lead_s, rrd=rrd and label != "запись", calib=calib)
        rid = re.match(r"прогон (\S+):", s)
        if not rid or "❗" in s:
            return f"{label}: {s}"
        runs[label] = rid.group(1)
    st = {k: column_stats(v, columns, t0, t1, over) for k, v in runs.items()}
    cols = list(st["A"])
    lines = [
        f"A/B {bag} {t0}–{t1}; live: {live}; A={a}, B={b}",
        "  запись — стенд A без live-модулей: их выход из бэга",
        "",
    ]
    lines.append("| колонка | запись | A | B |")
    lines.append("|---|---|---|---|")
    gate_bad, moved = [], []
    for c in cols:
        r_, a_, b_ = st["запись"].get(c, {}), st["A"].get(c, {}), st["B"].get(c, {})
        lines.append(f"| {c} | {_fmt_stats(r_)} | {_fmt_stats(a_)} | {_fmt_stats(b_)} |")
        if r_.get("n") and not _same(a_, r_):
            gate_bad.append(c)
        if not _same(b_, a_):
            moved.append(c)
    lines.append("")
    rec_cols = [c for c in cols if st["запись"].get(c, {}).get("n")]
    if not rec_cols:
        lines.append("❗ гейт: в записи этих колонок нет — сверить A с машиной не по чему")
    elif gate_bad:
        lines.append(
            f"❗ гейт не пройден: A не повторяет запись по {', '.join(gate_bad)} — стенд воспроизводит не то, "
            "что было на машине; вывод по B ненадёжен (сверь пины A с паспортом бэга, live, окно)"
        )
    else:
        lines.append(f"✓ гейт: A повторяет запись по {', '.join(rec_cols)}")
    dormant = [
        f"{text} (A и B)"
        for mask, (idle, text) in TRIGGERS.items()
        for c in cols
        if c.removesuffix("/value").endswith(mask)
        and all(st[k].get(c, {}).get("n") and idle(st[k][c]) for k in ("A", "B"))
    ]
    if dormant:
        lines.append(
            "❗ условие не воспроизвелось: " + "; ".join(dormant) + " — совпадение B с A ничего не доказывает, "
            "нужно окно, где это происходит"
        )
    lines.append(f"B отличается от A (медианы): {', '.join(moved)}" if moved else "B не отличается от A по медианам")
    if over is not None:
        lines += _over_lines(st, cols, over)
    lines.append("")
    lines.append("Покадрово B против A:")
    lines += [f"- {c}: {_fmt_diff(d)}" for c, d in diff(runs["A"], runs["B"], columns, t0, t1).items()]
    lines.append("прогоны: " + ", ".join(f"{k}={v}" for k, v in runs.items()) + " — детали replay_stats/replay_read")
    for k in ("A", "B"):
        files = [str(_host_path(RUNS / runs[k] / f)) for f in ("out.rrd", "out.csv") if (RUNS / runs[k] / f).exists()]
        lines.append(f"  {k} для глаз: " + ", ".join(files))
    return "\n".join(lines)


def _over_lines(st: dict, cols: list[str], thr: float) -> list[str]:
    """Превышения порога по запись / A / B — критерий тикета («изгиб ≤ 0.3 м»): меньше ли их в B, чем в A."""
    out = ["", f"Превышения |x|>{thr:g} (кадров; худший):"]
    for c in cols:
        cell = {k: st[k].get(c, {}) for k in ("запись", "A", "B")}
        if not any("thr" in x for x in cell.values()):
            continue
        n = {k: x.get("n_over") for k, x in cell.items() if "thr" in x}
        a, b = n.get("A"), n.get("B")
        if a is None or b is None:
            verdict = ""
        elif b == a:
            verdict = " — B как A"
        elif b < a:
            verdict = f" — в B меньше ({a}→{b})"
        else:
            verdict = f" — ❗ в B больше ({a}→{b})"
        parts = [
            f"{k} {x['n_over']}" + (f" ({x['worst']:+.2f})" if x.get("n_over") else "")
            for k, x in cell.items()
            if "thr" in x
        ]
        out.append(f"- {c}: " + ", ".join(parts) + verdict)
        for k in ("A", "B"):
            if cell[k].get("spans"):
                out.append(f"    {k}: " + _fmt_over(cell[k], spans=4))
    return out


# --- A/B в фоне ---------------------------------------------------------------------------------
# Шесть окон A/B — 20–30 мин: синхронный вызов MCP упирается в таймаут хода модели. Задание в фоне, итог —
# replay_ab_status (файл ab-<id>.txt рядом с прогонами).
def ab_start(root, **kw) -> str:
    import sys

    RUNS.mkdir(parents=True, exist_ok=True)
    # то же задание уже идёт (рунбук велит «повтори fix_check») — не второй фон: два задания перезапускали прогон
    # «запись» с тем же id, пока первое читало его CSV (ревью 26.11)
    for f in RUNS.glob("ab-*.json"):
        try:
            same = json.loads(f.read_text()).get("kw") == json.loads(json.dumps(kw))
        except (OSError, ValueError):
            continue
        if same and _alive(RUNS / f"{f.stem}.pid"):
            return f"A/B с этими параметрами уже идёт: задание {f.stem}. Итог: replay_ab_status job={f.stem}"
    jid = "ab-" + hashlib.sha1(json.dumps(kw, sort_keys=True).encode() + str(time.time()).encode()).hexdigest()[:8]
    (RUNS / f"{jid}.json").write_text(json.dumps({"root": str(root), "kw": kw, "started": time.time()}))
    env = {**os.environ, "PYTHONPATH": os.path.expanduser("~/atom")}
    with open(RUNS / f"{jid}.log", "w") as log:
        p = subprocess.Popen(
            [sys.executable, "-c", f"from orchestrator.services.replay import tool as R; R._ab_job({jid!r})"],
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
    (RUNS / f"{jid}.pid").write_text(str(p.pid))
    w = kw.get("t0", ""), kw.get("t1", "")
    return (
        f"A/B запущен в фоне: задание {jid} ({kw.get('bag')} {w[0]}–{w[1]}, a={kw.get('a')}, b={kw.get('b')}); "
        "три прогона — минуты на окно. Итог: replay_ab_status job=" + jid
    )


def _ab_job(jid: str):
    spec = json.loads((RUNS / f"{jid}.json").read_text())
    try:
        text = ab(spec["root"], **spec["kw"])
    except Exception as e:  # noqa: BLE001 — итог задания, а не падение фона
        text = f"❗ A/B упал: {type(e).__name__}: {e}"
    (RUNS / f"{jid}.txt").write_text(text)


def ab_status(jid: str) -> str:
    out = RUNS / f"{jid}.txt"
    if out.exists():
        return out.read_text()
    meta = RUNS / f"{jid}.json"
    if not meta.exists():
        have = sorted(p.stem for p in RUNS.glob("ab-*.json"))[-10:]
        return f"задания {jid} нет; последние: {', '.join(have) or '—'}"
    spec = json.loads(meta.read_text())
    alive = _alive(RUNS / f"{jid}.pid")
    started = spec.get("started", time.time())
    runs = sorted(
        p.name for p in RUNS.glob(f"*-{spec['kw'].get('bag', '')[4:]}-*") if p.is_dir() and p.stat().st_mtime >= started
    )
    state = "идёт" if alive else "❗ фон завершился без итога (см. лог " + str(RUNS / f"{jid}.log") + ")"
    return f"{jid}: {state}, {int(time.time() - started)} с; готовых прогонов окна: {len(runs)} из 3"


# --- состояние фона по id (стенд s-…, задание ab-…) -------------------------------------------
# Чат запускает сборку стенда / A/B и отвечает «запущено» — итог приходит позже. agents/inbox/bg_watch по этим id
# возвращается в тред сам (24.11: оба стенда A/B navigation!426 упали через 5 мин, тред висел на «запущен»).
BG_ID = re.compile(r"\b(s-[0-9a-f]{10}|ab-[0-9a-f]{8})\b")


def _build_errors(log: Path, n: int = 6) -> list[str]:
    if not log.exists():
        return []
    lines = log.read_text(errors="replace").splitlines()
    err = [ln for ln in lines if re.search(r"error:|CMake Error|ERROR:|undefined reference", ln)]
    return [e[:300] for e in err[:n]]  # первые: последние — эхо conan о той же ошибке


def bg_state(bid: str) -> tuple[str, str]:
    """→ (running | ready | failed | gone, текст итога). gone — такого фона нет (чужой id в тексте, почищен)."""
    if bid.startswith("s-"):
        meta = STANDS / f"{bid}.json"
        if not meta.exists():
            return "gone", ""
        if _alive(STANDS / f"{bid}.building"):
            return "running", ""
        m = json.loads(meta.read_text())
        what = ", ".join(m.get("pins") or []) + (f", {m['replay']}" if m.get("replay") else "")
        if (STANDS / bid / "build/Release/replay").exists():
            return "ready", f"стенд {bid} собран ({what})"
        err = _build_errors(STANDS / f"{bid}.log")
        body = "\n".join(err) or "ошибок в логе нет — сборку оборвали (перезапуск контейнера?)"
        return "failed", f"стенд {bid} не собрался ({what}); лог {STANDS / f'{bid}.log'}:\n```\n{body}\n```"
    if bid.startswith("ab-"):
        if (RUNS / f"{bid}.txt").exists():
            text = (RUNS / f"{bid}.txt").read_text()
            return ("failed" if text.startswith("❗") else "ready"), text
        if not (RUNS / f"{bid}.json").exists():
            return "gone", ""
        if _alive(RUNS / f"{bid}.pid"):
            return "running", ""
        return "failed", f"A/B {bid}: фон завершился без итога (лог {RUNS / f'{bid}.log'})"
    return "gone", ""


# --- проверка фикса MR по бэгу ----------------------------------------------------------------
LIVE_BY_PKG = {"local_map_builder": "lmb", "turning_assistant": "ta"}  # пакет → live-модуль (если имя другое)


def _live_for(pkg: str, stand_id: str) -> str:
    """live-модуль для пакета MR: явное соответствие или флаг ноды с именем пакета в стенде; '' — не знаю.
    26.11 (ревью): для ldw/blis/tsr… подставлялся lmb — модуль под проверкой брался из записи в A и B,
    и A/B отвечал «B не отличается от A»."""
    if pkg in LIVE_BY_PKG:
        return LIVE_BY_PKG[pkg]
    try:
        flags = node_flags(json.loads((STANDS / stand_id / "config/node_run_config.json").read_text()))
    except (OSError, ValueError):
        return ""
    return pkg if pkg in flags else ""


def fix_check(
    root,
    mr: str,
    bag: str,
    t0: str,
    t1: str,
    with_pins: str = "",
    live: str = "",
    columns: str = "",
    rrd: bool = False,
    over: float | None = None,
) -> str:
    """Фикс MR модуля на окне бэга одним вызовом: A — сборка ADCU с головы master (lock@adcu), B — то же +
    пакет, опубликованный пайплайном MR (pkg@mr-N) и with_pins (зависимости фикса: «adas-spec@mr-129»).
    Стенды не готовы — запускает сборку и говорит повторить; готовы — A/B в фоне (id задания)."""
    from orchestrator.services import facts

    proj, _, iid = mr.strip().rpartition("!")
    pkg = next((k for k, v in facts.packages().items() if v == proj), "")
    if not pkg or not iid.isdigit():
        return f"{mr}: пакет репы {proj or mr} не знаю (fix_pipeline.packages) — нужен MR пакета вида group/proj!N"
    extra = [p.strip() for p in with_pins.split(",") if p.strip()]
    sa = stand(["lock@adcu"], root, bag)
    sb = stand(["lock@adcu", f"{pkg}@mr-{iid}", *extra], root, bag)
    ids = [re.search(r"стенд (s-[0-9a-f]+)", x) for x in (sa, sb)]
    ready = [" готов" in x for x in (sa, sb)]
    if not all(ready) or not all(ids):
        return f"стенды ещё не готовы — повтори replay_fix_check через несколько минут:\nA: {sa}\nB: {sb}"
    lv = live or _live_for(pkg, ids[1].group(1))
    if not lv:
        return (f"{mr}: какой модуль запускать вживую для пакета {pkg}, не знаю — укажи live (ноды стенда: "
                f"{', '.join(node_flags(json.loads((STANDS / ids[1].group(1) / 'config/node_run_config.json').read_text())))})")
    return ab_start(
        root,
        bag=bag,
        t0=t0,
        t1=t1,
        a=ids[0].group(1),
        b=ids[1].group(1),
        live=lv,
        columns=columns,
        rrd=rrd,
        over=over,
    )


# --- чистка ----------------------------------------------------------------------------------------
def _busy(sid: str) -> bool:
    """На стенде идёт прогон (держит flock .run.lock) — не удалять из-под работающего бинарника."""
    p = STANDS / f"{sid}.run.lock"
    if not p.exists():
        return False
    with open(p, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
    return False


def prune(days: float = 7.0, dry: bool = False) -> str:
    """Прогоны старше days и стенды, которыми не пользовались days (нет свежих прогонов и сборка не идёт),
    удаляются: стенд ~300 МБ, rrd прогона — сотни МБ (15.11 за день набралось 12 стендов и 2.5 ГБ rrd)."""
    import shutil

    cutoff = time.time() - days * 86400
    gone, freed = [], 0

    def size(p: Path) -> int:
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0

    def fresh(p: Path) -> float:  # свежесть каталога — по самому новому файлу (перезапись mtime каталога не меняет)
        return max([p.stat().st_mtime] + [f.stat().st_mtime for f in p.iterdir()]) if p.exists() else 0.0

    used = set()
    for run_dir in RUNS.glob("*") if RUNS.exists() else []:
        if not run_dir.is_dir():
            if run_dir.name.startswith("ab-") and run_dir.stat().st_mtime < cutoff and not dry:
                run_dir.unlink(missing_ok=True)  # итоги/логи/pid заданий A/B
            continue
        if fresh(run_dir) < cutoff:
            freed += size(run_dir)
            gone.append(run_dir.name)
            if not dry:
                shutil.rmtree(run_dir, ignore_errors=True)
        else:
            used.add("-".join(run_dir.name.split("-")[:2]))  # «s-xxxxxxxxxx-2026_…» → id стенда
    for meta in STANDS.glob("s-*.json"):
        sid = meta.stem
        d = STANDS / sid
        if sid in used or _alive(STANDS / f"{sid}.building") or meta.stat().st_mtime >= cutoff or _busy(sid):
            continue
        freed += size(d)
        gone.append(sid)
        if not dry:
            subprocess.run(["git", "-C", str(SRC), "worktree", "remove", "--force", str(d)], capture_output=True)
            shutil.rmtree(d, ignore_errors=True)
            for ext in (".json", ".log", ".building", ".run.lock", ".py.log", ".py.building"):
                (STANDS / f"{sid}{ext}").unlink(missing_ok=True)
    if not dry:
        subprocess.run(["git", "-C", str(SRC), "worktree", "prune"], capture_output=True)
    return (
        f"{'удалю' if dry else 'удалено'} {len(gone)} (стендов и прогонов старше {days:g} дн.), "
        f"{freed / 2**30:.1f} ГБ" + (f": {', '.join(gone[:20])}" if gone else "")
    )
