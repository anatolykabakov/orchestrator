"""Триггеры (план §3): когда запускать job. MVP — interval/at/manual/after.

Каждый триггер отвечает на next_after(now) -> ts|None (когда запустить сам по себе).
Полноценный cron вынесен за рамки MVP (interval покрывает демо).
"""

from __future__ import annotations

import re


class Trigger:
    def next_after(self, now: float) -> float | None:
        raise NotImplementedError


class ManualTrigger(Trigger):
    """Только через `orc run`."""

    def next_after(self, now: float) -> float | None:
        return None


class IntervalTrigger(Trigger):
    def __init__(self, every_s: float, anchor: float = 0.0):
        self.every_s = every_s
        self.anchor = anchor

    def next_after(self, now: float) -> float | None:
        """Ближайший слот >= now (включительно), выровненный по anchor."""
        if self.every_s <= 0:
            return None
        import math

        k = max(0, math.ceil((now - self.anchor) / self.every_s))
        return self.anchor + k * self.every_s


class AtTrigger(Trigger):
    """Разовый запуск в момент ts (one-shot): due при now>=ts, потом None."""

    def __init__(self, ts: float):
        self.ts = ts

    def next_after(self, now: float) -> float | None:
        return self.ts if now <= self.ts else None


class DailyTrigger(Trigger):
    """Раз в день в HH:MM локального времени."""

    def __init__(self, hour: int, minute: int = 0):
        self.hour = hour
        self.minute = minute

    def next_after(self, now: float) -> float | None:
        import datetime

        dt = datetime.datetime.fromtimestamp(now)
        target = dt.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        ts = target.timestamp()
        if ts < now:  # сегодняшний слот прошёл → завтра
            ts = (target + datetime.timedelta(days=1)).timestamp()
        return ts

    def last_slot(self, now: float) -> float:
        """Последний наступивший слот (сегодня, если HH:MM уже прошло, иначе вчера) — для догона (O3)."""
        import datetime

        dt = datetime.datetime.fromtimestamp(now)
        target = dt.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        if target.timestamp() > now:
            target -= datetime.timedelta(days=1)
        return target.timestamp()


class AfterTrigger(Trigger):
    """Цепочка: запускается по событию job.finished:<name> (не по времени)."""

    def __init__(self, job: str):
        self.job = job

    def next_after(self, now: float) -> float | None:
        return None  # событийный; Scheduler дернёт при финише зависимого job


_DUR = re.compile(r"^\s*(\d+)\s*([smhd])\s*$")
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text: str) -> float:
    m = _DUR.match(str(text))
    if not m:
        raise ValueError(f"не длительность: {text!r} (ожидается 30s/5m/2h/1d)")
    return int(m.group(1)) * _UNIT[m.group(2)]


def build_trigger(spec) -> Trigger:
    """spec: 'manual' | {interval: 30m} | {daily: '09:00'} | {at: <ts>} | {after: job}."""
    if spec in (None, "manual"):
        return ManualTrigger()
    if isinstance(spec, dict):
        if "interval" in spec:
            return IntervalTrigger(parse_duration(spec["interval"]))
        if "daily" in spec:
            hh, _, mm = str(spec["daily"]).partition(":")
            return DailyTrigger(int(hh), int(mm or 0))
        if "at" in spec:
            return AtTrigger(float(spec["at"]))
        if "after" in spec:
            return AfterTrigger(str(spec["after"]))
    if isinstance(spec, str):  # голая строка-длительность = интервал
        return IntervalTrigger(parse_duration(spec))
    raise ValueError(f"не распознан триггер: {spec!r}")
