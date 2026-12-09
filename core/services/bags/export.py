"""Выгрузка полей бэгов для глаз человека (MCP orcbags.bag_export): CSV для PlotJuggler и .rrd для Rerun — файлом
в var/plots, в чат — вложением ({"attach": путь}).

Соглашения — как у replay (scripts/analyze_bag.py, нода rerun): колонка/путь «<топик>/<поле>», строка CSV —
сообщение (колонки других топиков пустые), к полю времени ADCU — «<поле>/interval_ms» (интервал до предыдущего
сообщения по этому полю). Время — время записи бэга: CSV `time` в секундах epoch, rrd — таймлайн `record`.
Поля читаются общим читателем (core/services/bags/read): новые поля прошивки (mono_ts_us) — установленной схемой.
"""

from __future__ import annotations

import csv
import re
import time

from orchestrator.core.services.bags import read as R
from orchestrator.core.services.bags.plot import plots_dir, topic_tail

FORMATS = ("csv", "rrd")
MAX_ROWS = 2_000_000  # строк CSV / точек на ряд rrd — больше не выгружаем (файл в чат десятки МБ)
_TIME = re.compile(r"(^|[._])(timestamp|ts|time|stamp)([._]|$)|_(us|ms|ns)$", re.I)


def _is_time(field: str) -> bool:
    return bool(_TIME.search(field.rsplit(".", 1)[-1]))


def _rows(root, bags, topics, fields, t0, t1):
    """(epoch-мс, колонка, значение) по всем бэгам и топикам, с interval_ms для полей времени."""
    for bag in bags:
        for topic in topics:
            prefix, prev = topic_tail(topic), {}
            n = 0
            for ms, flat in R.frames(root, bag, topic, t0, t1):
                row = {}
                for k, v in R._select(flat, fields).items():
                    if not isinstance(v, (int, float)) or isinstance(v, bool):
                        continue
                    row[f"{prefix}/{k}"] = v
                    if _is_time(k):
                        if k in prev:
                            row[f"{prefix}/{k}/interval_ms"] = (v - prev[k]) * R._unit_us([v], k) / 1000.0
                        prev[k] = v
                if row:
                    n += 1
                    yield bag, ms, row
                if n >= MAX_ROWS:
                    break
            if n == 0:
                raise R.BagError(f"{bag}: в {topic} нет числовых полей {', '.join(fields) or '(все)'} в окне")


def export(root, bags, topics, fields, fmt="csv", t0=None, t1=None) -> tuple[str, str]:
    """→ (путь файла, сводка). fields — маски полей (пусто — все числовые поля, осторожно с большими топиками)."""
    if fmt not in FORMATS:
        raise R.BagError(f"format — одно из {', '.join(FORMATS)}")
    if not bags or not topics:
        raise R.BagError("нужны bags и topics (через запятую)")
    slug = re.sub(r"[^a-z0-9]+", "-", "-".join(topic_tail(t) for t in topics).lower()).strip("-")[:40]
    path = plots_dir() / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}.{fmt}"
    rows = list(_rows(root, bags, topics, fields, t0, t1))
    cols = list(dict.fromkeys(c for _b, _ms, r in rows for c in r))
    if fmt == "csv":
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["time", "bag", *cols])
            for bag, ms, r in rows:
                w.writerow([f"{ms / 1000:.6f}", bag, *(r.get(c, "") for c in cols)])
    else:
        _rrd(path, rows, cols)
    per_bag = {}
    for bag, _ms, _r in rows:
        per_bag[bag] = per_bag.get(bag, 0) + 1
    size = path.stat().st_size / 1e6
    return str(path), (
        f"{fmt}: {len(rows)} сообщений ({', '.join(f'{b} {n}' for b, n in per_bag.items())}), колонок {len(cols)}, "
        f"{size:.1f} МБ; колонки: {', '.join(cols[:40])}{' …' if len(cols) > 40 else ''}"
    )


def _rrd(path, rows, cols) -> None:
    import numpy as np
    import rerun as rr

    rec = rr.RecordingStream("orc_bag_export")
    rec.save(str(path))
    for c in cols:
        pts = [(ms, r[c]) for _b, ms, r in rows if c in r]
        t = np.asarray([p[0] for p in pts], dtype="datetime64[ms]")
        v = np.asarray([float(p[1]) for p in pts], dtype=float)
        rec.send_columns(c, indexes=[rr.TimeColumn("record", timestamp=t)], columns=rr.Scalars.columns(scalars=v))
    rec.flush()
    rec.disconnect()  # файл дописан и закрыт до того, как путь уйдёт в чат
