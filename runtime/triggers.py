"""Когда запускать джобу: `{interval: 5m}` или `{daily: "04:30"}` (голая строка `5m` — тоже интервал).
Триггер отвечает на next_after(now) — ближайший слот не раньше now."""

from __future__ import annotations

import datetime
import math
import re


class IntervalTrigger:
    def __init__(self, every_s: float):
        self.every_s = every_s

    def next_after(self, now: float) -> float:
        """Ближайший слот >= now, кратный every_s (слоты всех интервальных джоб выровнены по эпохе)."""
        return max(0, math.ceil(now / self.every_s)) * self.every_s


class DailyTrigger:
    """Раз в день в HH:MM локального времени."""

    def __init__(self, hour: int, minute: int = 0):
        self.hour = hour
        self.minute = minute

    def next_after(self, now: float) -> float:
        today = datetime.datetime.fromtimestamp(now).replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        if today.timestamp() >= now:
            return today.timestamp()
        return (today + datetime.timedelta(days=1)).timestamp()


_DUR = re.compile(r"^\s*(\d+)\s*([smhd])\s*$")
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text: str) -> float:
    m = _DUR.match(str(text))
    if not m:
        raise ValueError(f"не длительность: {text!r} (ожидается 30s/5m/2h/1d)")
    return int(m.group(1)) * _UNIT[m.group(2)]


def build_trigger(spec):
    if isinstance(spec, dict) and "interval" in spec:
        return IntervalTrigger(parse_duration(spec["interval"]))
    if isinstance(spec, dict) and "daily" in spec:
        hh, _, mm = str(spec["daily"]).partition(":")
        return DailyTrigger(int(hh), int(mm or 0))
    if isinstance(spec, str):
        return IntervalTrigger(parse_duration(spec))
    raise ValueError(f"не распознан триггер: {spec!r} (ожидается {{interval: 5m}} или {{daily: 'HH:MM'}})")
