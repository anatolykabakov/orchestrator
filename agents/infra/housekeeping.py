"""housekeeping — суточная чистка того, что демон копит без предела.

26.11 (ревью сессий за неделю): traces ~25 МБ/день (372 МБ), runs 82 тыс. строк (11,7 тыс. в неделю холостых chat /
events / work), orchestrator.log 21 МБ без ротации. Чистим старое; ledger-состояние задач (state, units) не трогаем.
"""

from __future__ import annotations

import os
import time

from orchestrator.core import Produce, registry

TRACES_DAYS = 14
RUNS_DAYS = 30
LOG_MAX_BYTES = 50 << 20


@registry.agent("housekeeping.run")
def run(ctx, _v):
    base = os.path.dirname(ctx.ledger.path)
    now = time.time()
    out = {"traces": 0, "traces_mb": 0.0, "runs": 0, "log": ""}
    tdays = float(ctx.settings.get("housekeeping.traces_days", TRACES_DAYS))
    traces = os.path.join(base, "traces")
    for name in os.listdir(traces) if os.path.isdir(traces) else []:
        p = os.path.join(traces, name)
        try:
            st = os.stat(p)
        except OSError:
            continue
        if os.path.isfile(p) and now - st.st_mtime > tdays * 86400:
            out["traces"] += 1
            out["traces_mb"] += st.st_size / 2**20
            if not ctx.dry_run:
                os.remove(p)
    rdays = float(ctx.settings.get("housekeeping.runs_days", RUNS_DAYS))
    cut = now - rdays * 86400
    rows = ctx.ledger._q("SELECT COUNT(*) AS n FROM runs WHERE status='ok' AND started < ?", (cut,))
    out["runs"] = int(rows[0]["n"]) if rows else 0
    if out["runs"] and not ctx.dry_run:  # успешные старые прогоны; ошибки и прерванные — остаются для разборов
        ctx.ledger._w("DELETE FROM runs WHERE status='ok' AND started < ?", (cut,))
    log = os.path.join(base, "orchestrator.log")
    try:
        if os.path.getsize(log) > LOG_MAX_BYTES and not ctx.dry_run:
            os.replace(log, log + ".1")  # одна прошлая копия
            if hasattr(ctx.log, "reopen"):
                ctx.log.reopen()
            out["log"] = "повёрнут"
    except OSError:
        pass
    out["traces_mb"] = round(out["traces_mb"], 1)
    ctx.log.info(
        f"housekeeping: трейсов {out['traces']} ({out['traces_mb']} МБ) старше {tdays:g} дн., прогонов ok старше "
        f"{rdays:g} дн. — {out['runs']}" + (f", лог {out['log']}" if out["log"] else "")
    )
    return out


housekeeping = registry.pipeline("housekeeping", [Produce(lambda ctx: None), run])
