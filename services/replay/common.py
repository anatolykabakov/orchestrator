"""replay.common — общее: пути стендов и прогонов, live-модули и флаги нод, бэг (хранилище, пояс), «жив ли процесс сборки»."""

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


def _store(root) -> BagStore:
    return BagStore(root)


def _zone_s(store: BagStore, bag: str) -> float:
    from orchestrator.services.bags import zone_h

    return zone_h(store.params(bag)) * 3600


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


def _params_tag(*parts) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:6]


def _host_path(p: Path) -> Path:
    """Путь на хосте: в контейнере ~/atom — /workspace/atom, у человека — ~/atom."""
    host = os.environ.get("ORC_HOST_ATOM", "~/atom")
    s = str(p)
    if host and s.startswith(str(Path(os.path.expanduser("~/atom")))):
        return Path(host + s[len(str(Path(os.path.expanduser("~/atom")))) :])
    return p
