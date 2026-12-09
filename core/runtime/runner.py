"""Runner (план §3): исполнить ОДИН триггер под ctx, классифицировать ошибку.

Агент остаётся чистым `(ctx,value)->value` и ничего не знает про dry/ledger/ошибки —
это забота Runner'а. mark-after-effect: done метится только в live-прогоне после успеха.
"""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass

from orchestrator.core.errors import SkipItem


@dataclass
class RunOutcome:
    run_id: str
    name: str
    status: str  # ok | skipped | error | paused
    value: object = None
    detail: str = ""


PENDING = "notify.pending"  # недоставленные ❗ (Mattermost не ответил) — досылаются следующим уведомлением любой джобы
_PENDING_MU = threading.Lock()  # джобы — потоки одного процесса: очередь досылки забирает одна


def _take_pending(ctx) -> list:
    """Забрать очередь досылки целиком. 09.12: три джобы закончились разом, каждая прочла очередь до того, как
    первая её очистила, — одно «недоставленное» пришло трижды."""
    with _PENDING_MU:
        pending = ctx.ledger.get_json(PENDING, []) or []
        if pending:
            ctx.ledger.set_state(PENDING, "[]")
    return pending


def _notify(ctx, job: str, name: str, dry_run: bool):
    """Что сделал прогон → одно сообщение в Mattermost (`notify.channel`; self — ЛС себе).
    Только live, только если есть строки, не для джоб из `notify.skip_jobs` (чаты, дайджест).
    Сбой доставки прогон не роняет: ❗ уходят в очередь PENDING и досылаются следующим уведомлением — повторного
    прогона может не быть (07.12: тред tsr!82 уже помечен обработанным, ❗ «к тебе» потерялась на TLS-таймауте)."""
    if dry_run or not (ctx.reports or ctx.ledger.get_json(PENDING, [])):
        return
    st = ctx.settings
    target = st.get("notify.channel")
    mm = ctx.services.mattermost
    if not target or not mm or job in (st.get("notify.skip_jobs", []) or []):
        _mark_once(ctx)  # доставлять некуда по конфигу — не повторять каждый тик
        return
    pending = _take_pending(ctx)
    if pending:
        if _send(ctx, "недоставленное", pending, mm, target):
            for it in pending:
                ctx.ledger.mark("notify", it["once"])
        else:
            _queue(ctx, pending)  # снова не дошло — вернуть в очередь
    if not ctx.reports:
        return
    if _send(ctx, job if job != "-" else name, ctx.report_items, mm, target, ctx.reports):
        _mark_once(ctx)
    else:
        _queue(ctx, [it for it in ctx.report_items if it.get("once")])


def _send(ctx, head: str, items: list, mm, target: str, lines=None) -> bool:
    """Доставить строки отчёта; False — Mattermost не ответил."""
    lines = lines if lines is not None else [f"{it['ref']} — {it['text']}" if it["ref"] else it["text"] for it in items]
    try:
        if ctx.settings.get("notify.threads", True) and len(items) == len(lines):
            from orchestrator.core.runtime import notify  # уровни: лог / тред единицы работы / канал

            notify.deliver(ctx, head, items, mm, target, _chunks)
        else:
            for msg in _chunks(f"**{head}**", [f"• {ln}" for ln in lines]):
                mm.post(target, msg)
    except Exception as e:  # noqa: BLE001 — уведомление вторично
        ctx.log.warn(f"notify: не отправилось ({type(e).__name__}: {e})")
        return False
    return True


def _queue(ctx, items: list) -> None:
    """❗ этого прогона — в очередь досылки (без дублей по ключу once, без служебных полей deliver)."""
    with _PENDING_MU:
        pending = ctx.ledger.get_json(PENDING, []) or []
        have = {it["once"] for it in pending}
        for it in items:
            if it["once"] not in have:
                have.add(it["once"])
                pending.append({k: v for k, v in it.items() if not k.startswith("_")})
        ctx.ledger.set_state(PENDING, json.dumps(pending, ensure_ascii=False))
    if items:
        ctx.log.info(f"notify: {len(items)} ❗ в очереди досылки")


def _mark_once(ctx):
    for k in ctx.once_keys:
        ctx.ledger.mark("notify", k)


MM_LIMIT = 9000  # Mattermost режет посты длиннее 10000 символов (claude-plugins!4: 19 тредов со ссылками)


def _chunks(head: str, lines: list[str], limit: int = MM_LIMIT) -> list[str]:
    """Строки уведомления → сообщения не длиннее limit, по границам строк; продолжение — с «(N/M)»."""
    parts, cur = [], []
    for ln in lines:
        ln = ln if len(ln) <= limit - 200 else ln[: limit - 201] + "…"
        if cur and len(head) + sum(len(x) + 1 for x in cur) + len(ln) + 20 > limit:
            parts.append(cur)
            cur = []
        cur.append(ln)
    if cur:
        parts.append(cur)
    n = len(parts)
    return [f"{head}" + (f" ({i}/{n})" if n > 1 else "") + "\n" + "\n".join(p) for i, p in enumerate(parts, 1)]


class Runner:
    def __init__(self, ctx_factory, ledger):
        """ctx_factory(run_id, dry_run) -> Context; ledger — общий SQLite-леджер."""
        self.ctx_factory = ctx_factory
        self.ledger = ledger

    def run(self, agent, value=None, *, dry_run=True, job="-", mark=None) -> RunOutcome:
        run_id = uuid.uuid4().hex[:8]
        name = getattr(agent, "name", None) or job
        ctx = self.ctx_factory(run_id, dry_run)
        self.ledger.start_run(run_id, job, name, "manual", dry_run)
        try:
            try:
                out = agent(ctx, value)
            except SkipItem as e:
                self.ledger.finish_run(run_id, "skipped", str(e))
                return RunOutcome(run_id, name, "skipped", detail=str(e))
            except Exception as e:  # bare — «баг должен быть громким»
                import traceback

                self.ledger.audit(name, job, "error", traceback.format_exc()[-3000:], run_id)
                self.ledger.finish_run(run_id, "error", str(e))
                return RunOutcome(run_id, name, "error", detail=f"{type(e).__name__}: {e}")
            except BaseException:
                # 27.11 (ревью): Ctrl-C ручного прогона оставлял `running` — следующий старт демона считал джобу
                # прерванной и запускал сразу (второй дайджест за день)
                self.ledger.finish_run(run_id, "interrupted", "прерван (KeyboardInterrupt/SystemExit)")
                raise

            # mark-after-effect: метим ТОЛЬКО если реально действовали (не dry)
            if mark and not dry_run:
                self.ledger.mark(*mark)
            errs = ctx.item_errors
            if errs:  # часть элементов упала — не «ok» (раньше fix-pipeline падал на каждом MR, а прогон был ok)
                self.ledger.finish_run(run_id, "partial", f"упало элементов: {len(errs)}; {errs[0]}"[:500])
                return RunOutcome(run_id, name, "partial", value=out, detail=errs[0])
            self.ledger.finish_run(run_id, "ok")
            return RunOutcome(run_id, name, "ok", value=out)
        finally:
            _notify(ctx, job, name, dry_run)
