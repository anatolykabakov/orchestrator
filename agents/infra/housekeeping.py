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
STATE_DAYS = 30  # служебные ключи ledger (счётчики попыток, кеши вердиктов/описаний, размеры и метки сессий)
BAGS_DAYS = 30  # кеш бэгов ~/atom/bags — не трогали N дней: перекачается из S3 по требованию
# 27.11 (ревью): ключи без удаления — растут по десятку в день; «пустые» (set_state(k, "")) — тоже
STATE_PREFIXES = (
    "chat.attempts.",
    "glc.attempts.",
    "work.net.",
    "events.net_retry.",
    "fc.verdict.",
    "fc.desc_text.",
    "session.ctx.",
    "session.labeled.",
    "prompt.sent.",
    "audit.session.",
    "review.session.",
    "nudge.",
    "pushed.",
)


def _ledger(ctx, now: float) -> dict:
    """Старое в ledger: служебные ключи state, пустые ключи, законченная очередь, обработанные события, аудит.
    Дедуп (done) не трогаем: без метки старый открытый тред разобрался бы заново."""
    sd = float(ctx.settings.get("housekeeping.state_days", STATE_DAYS)) * 86400
    q, w = ctx.ledger._q, ctx.ledger._w
    rules = [
        ("state", "val = '' AND at < ?", (now - 7 * 86400,)),
        (
            "state",
            "(" + " OR ".join("key LIKE ?" for _ in STATE_PREFIXES) + ") AND at < ?",
            tuple(p + "%" for p in STATE_PREFIXES) + (now - sd,),
        ),
        ("work", "status IN ('done', 'failed') AND updated < ?", (now - 30 * 86400,)),
        ("events", "handled IS NOT NULL AND at < ?", (now - 30 * 86400,)),
        ("audit", "at < ?", (now - 90 * 86400,)),
    ]
    out = {}
    for table, where, args in rules:
        n = int((q(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", args) or [{"n": 0}])[0]["n"])
        out[table] = out.get(table, 0) + n
        if n and not ctx.dry_run:
            w(f"DELETE FROM {table} WHERE {where}", args)
    return out


def _bags(ctx, now: float) -> tuple[int, float]:
    """Каталоги бэгов, к которым не обращались BAGS_DAYS (по самому свежему файлу) → (сколько, ГБ)."""
    import shutil

    from orchestrator.services.bags.read import env_root

    days = float(ctx.settings.get("housekeeping.bags_days", BAGS_DAYS))
    root, n, gb = env_root(), 0, 0.0
    for e in os.scandir(root) if os.path.isdir(root) else []:
        if not (e.is_dir() and e.name.startswith("BAG_")):
            continue
        files = [os.path.join(d, f) for d, _, fs in os.walk(e.path) for f in fs]
        stats = [os.stat(f) for f in files if os.path.isfile(f)]
        if now - max([e.stat().st_mtime] + [s.st_mtime for s in stats]) < days * 86400:
            continue
        n, gb = n + 1, gb + sum(s.st_size for s in stats) / 2**30
        if not ctx.dry_run:
            shutil.rmtree(e.path, ignore_errors=True)
    return n, round(gb, 1)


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
    out["ledger"] = _ledger(ctx, now)
    try:
        out["bags"], out["bags_gb"] = _bags(ctx, now)
    except Exception as e:  # noqa: BLE001 — уборка вторична
        ctx.log.warn(f"housekeeping: бэги не убраны ({type(e).__name__}: {e})"[:200])
    try:  # стенды replay и их локи (prune звался только при сборке нового стенда)
        from orchestrator.services.replay import stand as replay_stand

        if not ctx.dry_run:
            replay_stand.prune(days=float(ctx.settings.get("housekeeping.stands_days", 7)))
    except Exception as e:  # noqa: BLE001
        ctx.log.warn(f"housekeeping: стенды replay не убраны ({type(e).__name__}: {e})"[:200])
    ctx.log.info(
        f"housekeeping: трейсов {out['traces']} ({out['traces_mb']} МБ) старше {tdays:g} дн., прогонов ok старше "
        f"{rdays:g} дн. — {out['runs']}; ledger {out['ledger']}; бэгов {out.get('bags', 0)} ({out.get('bags_gb', 0)} ГБ)"
        + (f", лог {out['log']}" if out["log"] else "")
    )
    return out


housekeeping = registry.pipeline("housekeeping", [Produce(lambda ctx: None), run])
