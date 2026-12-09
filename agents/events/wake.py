"""Джобы по событиям: watch — единственный опрос GitLab/Jira, остальные берут только то, что изменилось.

21.11: каждая джоба (gitlab-comments, fix-pipeline, precheck, mr-review, jira-comments, task-review) на каждом
прогоне сама загружала все мои MR целиком (детали + треды) или все тикеты — GitLab отвечал 429. Теперь:
- watch раз в 10 мин превращает изменения в события (mr.head / mr.note / mr.pipeline / mr.merge_status / mr.new,
  ticket.updated …); обработчики событий будят нужные джобы: `poke(ctx, job, key)`;
- джоба на прогоне: `gate(ctx, job)` → (полный обход?, ключи с событиями). Нет событий и не время полного
  обхода — прогон не ходит в API вовсе; полный обход раз в `event_jobs.<job>` минут — страховка от потерянного
  события и для того, что событием не видно (target ушёл вперёд, повтор после сбоя).
"""

from __future__ import annotations

import json
import time

FULL_MIN = {  # полный обход, мин (переопределение — settings event_jobs.<job>)
    "gitlab-comments": 120,
    "fix-pipeline": 60,
    "precheck": 240,
    "mr-review": 180,
    "jira-comments": 120,
    "task-review": 120,
}


def _key(job: str) -> str:
    return f"wake.{job}"


def _taken(job: str) -> str:
    return f"wake.taken.{job}"


def restore(ledger, job: str) -> list[str]:
    """Старт демона, прогон джобы оборван: взятые им события — снова в очередь (09.12: рестарт посреди
    gitlab-comments — просьба в tsr!82 ждала бы полного обхода, до 2 ч). '*' — был полный обход: повторить."""
    taken = ledger.get_json(_taken(job), [])
    if not taken:
        return []
    if "*" in taken:
        ledger.set_state(f"wake.full.{job}", "0")
    keys = set(taken) - {"*"}
    if keys:
        ledger.set_state(_key(job), json.dumps(sorted(set(ledger.get_json(_key(job), [])) | keys)))
    ledger.set_state(_taken(job), "")
    return sorted(taken)


def poke(ctx, job: str, key: str) -> None:
    """Разбудить джобу по единице (MR id, тикет): возьмёт её при ближайшем прогоне."""
    if ctx.dry_run or not key:
        return
    cur = set(ctx.ledger.get_json(_key(job), []))
    if key not in cur:
        ctx.ledger.set_state(_key(job), json.dumps(sorted(cur | {key})))


def gate(ctx, job: str) -> tuple[bool, set[str]] | None:
    """→ None — прогон пустой (событий нет, полный обход не пора); иначе (full, keys) — ключи забраны."""
    minutes = float((ctx.settings.get("event_jobs", {}) or {}).get(job, FULL_MIN.get(job, 120)))
    full = time.time() - float(ctx.ledger.get_state(f"wake.full.{job}", "0") or 0) >= 60 * minutes
    keys = set(ctx.ledger.get_json(_key(job), []))
    if not ctx.dry_run:  # что взял этот прогон — вернёт restore, если его оборвёт рестарт
        taken = sorted(keys) + (["*"] if full else [])
        if taken or ctx.ledger.get_state(_taken(job), ""):
            ctx.ledger.set_state(_taken(job), json.dumps(taken) if taken else "")
    if not full and not keys:
        return None
    if not ctx.dry_run:
        # забираем только прочитанные ключи: poke из соседнего потока между чтением и записью не теряется
        # (ревью 26.11: событие пропадало до полного обхода — 2–4 ч)
        left = set(ctx.ledger.get_json(_key(job), [])) - keys
        ctx.ledger.set_state(_key(job), json.dumps(sorted(left)) if left else "")
        if full:
            ctx.ledger.set_state(f"wake.full.{job}", str(time.time()))
    if full or keys:
        ctx.log.info(f"{job}: " + ("полный обход" if full else f"по событиям: {', '.join(sorted(keys))[:200]}"))
    return full, keys


def only(full: bool, keys: set[str], items: list[dict], key=lambda m: m.get("id", "")) -> list[dict]:
    """Полный обход — всё; иначе — только единицы с событиями."""
    return items if full else [m for m in items if key(m) in keys]
