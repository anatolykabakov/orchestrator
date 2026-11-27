"""Бэги: имена топиков в tar бэга, время (UTC epoch-мс, пояс сегментов), ошибка модуля."""

from __future__ import annotations

import datetime as dt
import re
import struct
from pathlib import Path

PREFIX = "/engineering/adcu/debug/ZMQ/"
_SEG_TS = re.compile(r"(\d{4})_(\d\d)_(\d\d)_(\d\d)_(\d\d)_(\d\d)")


def zone_h(params: dict) -> float:
    """Пояс бэга, часы: zone_delta_hours из params.json (имена сегментов и метки — местное время)."""
    return float((params or {}).get("zone_delta_hours") or 0)


def seg_utc(name: str, zone: float = 0.0) -> float | None:
    """Имя сегмента/бэга с местным временем «2026_09_03_13_27_23…» → секунды UTC (пояс zone, часы); нет метки — None.
    Одно место на весь код (раньше — три разбора: окно сегментов, _utc, старт плеера replay; ADAS-51624)."""
    m = _SEG_TS.search(name or "")
    if not m:
        return None
    return dt.datetime(*map(int, m.groups()), tzinfo=dt.timezone.utc).timestamp() - zone * 3600


BAG_RE = re.compile(r"BAG_\d{4}(?:_\d\d){5}")  # имя бэга в тексте (тикет, тред, ссылка)
_DATE_RE = re.compile(r"_(\d{4})_(\d{2})_(\d{2})_")
CAMERA_DIRS = ("__J3__debug__ZMQ__camera", "__J3__debug__ZMQ__camera_meta")


class BagError(RuntimeError):
    pass


# --- имена топиков и время ---------------------------------------------------------------------
MQTT_ROOT = "vehicle"  # MQTT-топики машины (vehicle/<VIN>/assist/…, …/hardware/…) — каталоги vehicle__<VIN>__…


def _is_topic_dir(p: str) -> bool:
    """Каталог топика в tar бэга: ZMQ — «__engineering__…», MQTT — «vehicle__<VIN|*>__…» (24.11: MQTT не видели)."""
    return p.startswith("__") or p.startswith(f"{MQTT_ROOT}__")


def topic_dir(topic: str) -> str:
    """Каталог топика в бэге: «objects/VisionLaneMarkList» → __engineering__adcu__debug__ZMQ__objects__…;
    MQTT «vehicle/<VIN>/assist/x» → vehicle__<VIN>__assist__x."""
    t = topic.strip()
    if _is_topic_dir(t):
        return t
    if t.startswith(f"{MQTT_ROOT}/"):
        return t.replace("/", "__")
    full = t if t.startswith("/") else PREFIX + t
    return full.replace("/", "__")


def dir_topic(d: str) -> str:
    return d.replace("__", "/")


def _stamps_ns(idx: Path) -> list[int]:
    raw = idx.read_bytes()
    n = len(raw) // 8
    return list(struct.unpack(f"<{n}q", raw[: n * 8])) if n else []


def bag_day(bag: str) -> dt.date:
    m = _DATE_RE.search(bag)
    if not m:
        raise BagError(f"в имени бэга нет даты: {bag}")
    return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def parse_time(spec: str | float | int, bag: str, start_ms: int | None) -> int:
    """Момент → UTC epoch-мс. «10:30:37.905» — UTC в день бэга; «2026-09-03T10:30:37.9Z» — ISO UTC;
    «+195.2» — секунды от первого сообщения бэга; число > 1e12 — epoch-мс, > 1e9 — epoch-с."""
    s = str(spec).strip()
    if s.startswith("+"):
        if start_ms is None:
            raise BagError("относительное время: сначала скачайте хоть один топик (нужен старт бэга)")
        return start_ms + int(float(s) * 1000)
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(Z|[+-]00:?00)?$", s)
    if m:  # ISO «2026-09-03T10:30:28.5Z» — UTC
        day = dt.datetime.fromisoformat(m.group(1)).replace(tzinfo=dt.timezone.utc)
        hms = [float(x) for x in m.group(2).split(":")]
        return int(day.timestamp() * 1000 + (hms[0] * 3600 + hms[1] * 60 + (hms[2] if len(hms) > 2 else 0)) * 1000)
    if re.match(r"^\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?$", s):
        parts = [float(x) for x in s.split(":")]
        h, m_, sec = parts[0], parts[1], parts[2] if len(parts) > 2 else 0.0
        day = dt.datetime.combine(bag_day(bag), dt.time(0), tzinfo=dt.timezone.utc)
        return int(day.timestamp() * 1000 + (h * 3600 + m_ * 60 + sec) * 1000)
    v = float(s)
    if v < 1e9:  # 22.11 (ревью сессий ADAS-55322): t0="1670" принималось как 1970 год — окно молча пустое
        raise BagError(
            f"время «{s}» — не epoch и не смещение: смещение от начала бэга — «+{s}», время дня UTC — HH:MM:SS, "
            "или ISO 2026-09-03T10:30:28"
        )
    return int(v) if v > 1e12 else int(v * 1000)


def fmt_ms(ms: int) -> str:
    t = dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc)
    return t.strftime("%H:%M:%S.") + f"{ms % 1000:03d}"

