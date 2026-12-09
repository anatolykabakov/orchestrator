"""inbox/queue — очередь фоновой работы `work` (docs/archive/inbox_restructure_plan.md, этап 4).

Адаптер, получивший «похоже на работу» (длинный анализ бегов и т.п.), ставит ход в очередь и сразу
отвечает «взял» (без модели); джоба `work` (пайплайн work) берёт очередь БЕЗ приоритета на слот модели —
её нет в loop.priority_jobs, быстрые ответы inbox идут вперёд. Хранение — таблица work в ledger:
queued → running → done | failed; незавершённое прошлым процессом (running/interrupted) на старте демона
снова queued (cli daemon → ledger.work_requeue). Сбой — повтор, после shared.inbox.work_attempts — failed и
«❗ к тебе». Обработчик по виду задачи — @handler("вид"): fn(ctx, payload) → dict итога.
dry: очередь не мутирует — задачи только показываются.
"""

from __future__ import annotations

import json

from orchestrator.core.errors import Later, SkipItem
from orchestrator.agents.shared import inbox

HANDLERS: dict = {}
LAND_KIND = "task.land"  # посадка отложенного шага задачи по сохранённому патчу (care/tickets/task_land)


def handler(kind: str):
    def deco(fn):
        HANDLERS[kind] = fn
        return fn

    return deco


def enqueue(ctx, kind: str, key: str, payload: dict) -> int | None:
    """В очередь (live). → id или None (dry / уже стоит — по (kind, key) не дублируем)."""
    if ctx.dry_run:
        ctx.log.info(f"[dry] would queue work {kind} {key}")
        return None
    wid = ctx.ledger.work_enqueue(kind, key, json.dumps(payload, ensure_ascii=False))
    from orchestrator.agents.shared import status

    for to in status.addresses(payload):  # ход по просьбе поставил работу: ответ станет «Взял в работу», итог — потом
        status.pending(to)
    if wid:  # повторная постановка (уже в очереди) — не событие: 114 из 227 записей work.queued были dup (ревью 26.11)
        ctx.ledger.audit("work.queued", f"{kind} {key}", "ok", str(wid), run_id=ctx.run_id)
    return wid


def _settle_failed(ctx, row, why: str) -> None:
    """Работа сдалась: в треде запроса «Взял в работу» не висит с 👀 — итог «не получилось» и ❌."""
    from orchestrator.agents.shared import status

    try:
        payload = json.loads(row.get("payload") or "{}")
    except ValueError:
        return
    seen = set()
    for to in status.addresses(payload):
        if "jira" in to or status.key(to) in seen:  # Jira — отчёт мне, в тикет «не получилось» не пишем
            continue
        seen.add(status.key(to))
        # 05.12 adcu!3047: «Взял: <другой MR>» в треде — итог ставит очередь; строка сдалась — закрываем и его
        try:
            status.finish(ctx, to, f"Не получилось: {why}", ok=False)
        except Exception:  # noqa: BLE001 — человеку уходит отчёт и так
            pass


def take(ctx, _p):
    n = inbox.limit(ctx, "inbox", "work_per_run", 1)
    try:
        net = ctx.ledger.get_json("netcheck.state", {})
    except ValueError:
        net = {}
    if net.get("ok") is False:
        # корп лежит (netcheck): задача без Jira/GitLab тратит попытки впустую — 21.11 ADAS-55324 дважды
        # прогнал план и упал на URLError, пока NetBird был не поднят; ждём восстановления
        ctx.log.info(f"work: корп-сеть недоступна с {net.get('since', '?')} — задачи не беру")
        return []
    if ctx.dry_run:  # dry: показать, что стоит, не брать
        rows = ctx.ledger.work_items("queued", n)
    else:
        rows = ctx.ledger.work_claim(n, skip=LAND_KIND)  # посадку отложенного шага берёт джоба land
    ctx.log.info(f"work: в очереди взято {len(rows)}")
    return rows


def _network(e: BaseException) -> bool:
    import socket
    import urllib.error

    if isinstance(e, (urllib.error.URLError, ConnectionError, socket.timeout, TimeoutError)):
        return not isinstance(e, urllib.error.HTTPError) or e.code in (502, 503, 504)
    return "urlopen" in str(e) or "No route to host" in str(e)


def _env(e: BaseException) -> bool:
    """EnvFailure из run_work (act.py): отказ среды, строка задачи не провалена — ждёт починки в queued."""
    from orchestrator.core.errors import EnvFailure

    return isinstance(e, EnvFailure)


def _env_rest(text: str) -> list | None:
    """Остаток невышедших пунктов из сообщения EnvFailure («|остаток|[{...}]») — в payload строки после ре-queue
    идут только они: сделанное и запушенное не переделывать (05.12 tsr!82 — правки #1/#2 в ветке, #3 ждёт диск)."""
    tail = text.rsplit("|остаток|", 1)
    if len(tail) != 2:
        return None
    try:
        items = json.loads(tail[1])
    except ValueError:
        return None
    return items if isinstance(items, list) and items else None


def _detail(out: dict, limit: int = 2000) -> str:
    """Итог работы в ledger — разборный JSON (раньше срез [:500] посреди JSON: 22 записи не читались)."""
    text = json.dumps(out, ensure_ascii=False)
    cut = 400
    while len(text) > limit and cut > 20:
        text = json.dumps(
            {k: (v[:cut] + "…" if isinstance(v, str) and len(v) > cut else v) for k, v in out.items()},
            ensure_ascii=False,
        )
        cut //= 2
    return text if len(text) <= limit else json.dumps({k: out[k] for k in list(out)[:5]}, ensure_ascii=False)[:limit]


def _defer(ctx, row, e: Later) -> bool:
    """Задание ждёт внешнего (сборка пакета соседнего MR) — отложить без счёта попытки. Ждёт дольше
    inbox.work_wait_h — False: дальше как обычный сбой."""
    import time

    k = f"work.wait.{row['id']}"
    first = float(ctx.ledger.get_state(k, "0") or 0) or time.time()
    limit = e.wait_h if e.wait_h is not None else float(ctx.settings.get("inbox.work_wait_h", 3))
    if time.time() - first > limit * 3600:
        return False
    ctx.ledger.set_state(k, str(first))
    ctx.ledger.work_defer(row["id"], e.seconds, f"ждёт: {e}"[:200])
    ctx.log.info(f"work#{row['id']} {row['kind']}: {e} — отложено на {e.seconds // 60} мин")
    return True


def run_one(ctx, row):
    """Задание очереди → обработчик по виду. Правила — в порядке проверки:

    * нет обработчика — failed сразу;
    * Later (ждёт сборку, пост наката) — отложено без счёта попытки до горизонта (inbox.work_wait_h / wait_h),
      дальше — как обычный сбой;
    * dry — сбой наружу, очередь не мутирует;
    * сеть (до 12 сбоев подряд) — назад в queued без счёта попытки: окно падения NetBird — не попытка задачи;
    * отказ среды (EnvFailure: права, профиль, диск; до inbox.work_env_retries) — назад в queued без счёта, в payload —
      только невышедшие пункты; после капа — как обычный сбой;
    * обычный сбой — повтор до shared.inbox.work_attempts, затем failed, «Не получилось» в тред просьбы и «❗ к тебе».
    """
    fn = HANDLERS.get(row["kind"])
    if fn is None:
        if not ctx.dry_run:
            ctx.ledger.work_finish(row["id"], "failed", "нет обработчика")
        raise SkipItem(f"work#{row['id']}: нет обработчика {row['kind']}")
    try:
        out = fn(ctx, json.loads(row.get("payload") or "{}")) or {}
    except Exception as e:  # noqa: BLE001 — задача не теряется: повтор или failed + человеку
        if isinstance(e, Later) and not ctx.dry_run and _defer(ctx, row, e):
            return {"id": row["id"], "kind": row["kind"], "later": str(e)[:200]}
        if ctx.dry_run:
            raise
        why = _why(e)
        if not (_network(e) and _requeue_network(ctx, row, why)) and not (_env(e) and _requeue_env(ctx, row, e, why)):
            _retry_or_fail(ctx, row, why, env=_env(e))
        ctx.ledger.audit("work.error", f"{row['kind']} {row['key']}", "error", why, run_id=ctx.run_id)
        raise
    if not ctx.dry_run:
        ctx.ledger.work_finish(row["id"], "done", _detail(out))
    ctx.ledger.audit("work.done", f"{row['kind']} {row['key']}", "dry" if ctx.dry_run else "ok", run_id=ctx.run_id)
    return {"id": row["id"], "kind": row["kind"], **out}


def _why(e: BaseException) -> str:
    why = f"{type(e).__name__}: {e}"[:200]
    if _env(e):  # служебный хвост с остатком пунктов — не в лог и не в detail
        why = why.split("|остаток|", 1)[0][:200]
    return why


def _requeue(ctx, row, why: str) -> None:
    """Назад в queued без счёта попытки."""
    ctx.ledger._w("UPDATE work SET attempts=MAX(attempts-1, 0) WHERE id=?", (row["id"],))
    ctx.ledger.work_finish(row["id"], "queued", why)


def _requeue_network(ctx, row, why: str) -> bool:
    """Сетевой сбой — назад в очередь без счёта попытки (work.take не берёт, пока netcheck видит сбой).
    12 сетевых сбоев подряд — уже не окно сети: False, дальше как обычный сбой."""
    nk = f"work.net.{row['id']}"
    nets = int(ctx.ledger.get_state(nk, "0") or 0)
    if nets >= 12:
        return False
    ctx.ledger.set_state(nk, str(nets + 1))
    # 26.11 (ревью сессий work#77): обе попытки task.resume ушли в одно окно падения NetBird — failed.
    _requeue(ctx, row, why)
    ctx.log.warn(f"work#{row['id']} {row['kind']}: сеть — {why}; в очередь без счёта попытки")
    return True


def _requeue_env(ctx, row, e: BaseException, why: str) -> bool:
    """Отказ среды — назад в queued без счёта, в payload — только невышедшие пункты. Кап inbox.work_env_retries —
    иначе бесконечный лоппинг раз в минуту при нечинимой среде; после капа False — дальше как обычный сбой."""
    # 05.12 tsr!82: отказ среды (права/профиль/диск) — не провал задачи: назад в queued, attempt не горит,
    # в payload — только невышедшие пункты; «Не получилось» в тред не уходит.
    cap = inbox.limit(ctx, "inbox", "work_env_retries", 20)
    ek = f"work.env.{row['id']}"
    envs = int(ctx.ledger.get_state(ek, "0") or 0)
    if envs >= cap:
        ctx.log.warn(f"work#{row['id']} {row['kind']}: среда не поднялась за {cap} раз — как обычный сбой")
        return False
    ctx.ledger.set_state(ek, str(envs + 1))
    rest = _env_rest(str(e))
    if rest is not None:
        row_payload = json.loads(row.get("payload") or "{}")
        row_payload["items"] = rest
        ctx.ledger._w("UPDATE work SET payload=? WHERE id=?", (json.dumps(row_payload, ensure_ascii=False), row["id"]))
    _requeue(ctx, row, why)
    ctx.log.warn(f"work#{row['id']} {row['kind']}: среда — {why}; в очередь без счёта попытки ({envs + 1}/{cap})")
    return True


def _retry_or_fail(ctx, row, why: str, env: bool = False) -> None:
    """Обычный сбой: повтор до shared.inbox.work_attempts, затем failed — «Не получилось» в тред просьбы и «❗ к тебе»."""
    if int(row.get("attempts") or 0) < inbox.limit(ctx, "inbox", "work_attempts", 2):
        ctx.ledger.work_finish(row["id"], "queued", why)
        ctx.log.warn(f"work#{row['id']} {row['kind']}: {why} — повторю")
        return
    ctx.ledger.work_finish(row["id"], "failed", why)
    _settle_failed(ctx, row, why)
    ctx.report(
        f"work#{row['id']}",
        f"❗ к тебе: фоновая работа {row['kind']} {row['key']} не вышла{' (среда)' if env else ''} — {why}",
        once=f"work:{row['id']}",
    )


def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"work готово: {len(results)}")
    return {"done": len(results), "details": results}
