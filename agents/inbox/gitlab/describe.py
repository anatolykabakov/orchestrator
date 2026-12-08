"""Описание MR вслед за кодом: что триаж видел, правка описания коротким ходом той же сессии."""

from __future__ import annotations

import os
import re

from orchestrator.agents import prompts
from orchestrator.agents.taskctx import READER, tracedir, workspace
from orchestrator.agents.inbox.gitlab.models import FIX, SPLIT, _Landed
from orchestrator.agents.inbox.gitlab.threads import _clean


def _drop_desc_mentions(reply: str) -> str:
    """Фразы модели про описание MR («Описание привожу в соответствие») — вон: о правке описания
    пишет оркестратор, и только если она прошла."""
    parts = re.split(r"(?<=[.!?])\s+", reply.strip())
    return " ".join(x for x in parts if not re.search(r"описани[еяю]", x, re.I)).strip()


DESC_CAP = 4000


_DESC_PENDING: dict[str, tuple[str, str]] = {}


def _desc_sent(ctx, sid_before: str, sid_after: str) -> None:
    got = _DESC_PENDING.pop(sid_before, None)
    if got and sid_after and not ctx.dry_run:
        ctx.ledger.set_state(f"fc.desc_sent.{sid_after}", got[0])
        ctx.ledger.set_state(f"fc.desc_text.{sid_after}", got[1])


def _desc_for_triage(ctx, mr, sid: str) -> str:
    """Описание MR в триаж: уже отправленное в эту сессию и не изменившееся — строкой «не менялось»; длинное —
    с обрезкой (аудит сессий 21.11: 23 тыс. знаков описания на тред в 338 знаков, 59% промпта — повтор)."""
    import hashlib

    from orchestrator.services.disclosure import plain

    import difflib

    text = plain(_clean(mr.get("description", ""))) or "(пусто)"
    h = hashlib.sha1(text.encode()).hexdigest()[:12]
    key = f"fc.desc_sent.{sid}"
    if sid and ctx.ledger.get_state(key, "") == h:
        return "(описание MR не менялось с прошлого хода этой сессии — оно выше)"
    prev = ctx.ledger.get_state(f"fc.desc_text.{sid}", "") if sid else ""
    # «описание уже в сессии» — отмечаем ПОСЛЕ хода (_desc_sent): ход не дошёл до сервера — описания в сессии нет
    # (ревью 26.11: следующий триаж получал «оно выше», а выше ничего не было)
    _DESC_PENDING[sid] = (h, text)
    if prev:
        # 26.11 (ревью сессий 25.11, 52774): описание правит сам бот после фиксов — хеш другой, и в ходы 4, 8, 10
        # уходил весь текст (~4,8 тыс. с шапкой) ради пары строк. Прошлая версия уже в сессии — только изменения
        diff = [
            ln
            for ln in difflib.unified_diff(prev.splitlines(), text.splitlines(), lineterm="", n=0)
            if not ln.startswith(("---", "+++", "@@"))
        ]
        body = "\n".join(diff)
        if body and len(body) < len(text) // 2:
            return (
                f"(описание MR изменилось с прошлого хода этой сессии — изменения, «-» убрано, «+» добавлено):\n{body}"
            )
    return (
        text
        if len(text) <= DESC_CAP
        else text[:DESC_CAP] + f"\n… (описание обрезано: {len(text)} знаков; целиком — mr_info)"
    )


def _update_description(ctx, mr, notes: list[str], sid: str, done: list[str] = (), eng=None) -> bool:
    """Ход той же сессии (orc-reader) → исправленное описание → PUT через API. True — обновлено.
    notes — что поправить по замечаниям; done — что правка этого хода изменила в коде."""
    gl = ctx.services.gitlab
    body = (mr.get("description") or "").strip()
    if not (notes or done) or not body:
        return False
    lst = lambda xs: "\n".join(f"- {x}" for x in xs) or "- (нет)"  # noqa: E731
    # чистая сессия: всё нужное (замечания, что сделано, тело) — в промпте; история задачи ему не нужна
    # (аудит сессий 21.11: описание MR стартовало со 146 тыс. токенов истории при 0 вызовов инструментов)
    final, _ = (eng or ctx.services.engine).run(
        prompts.render("gitlab_comments.description", mr=mr["id"], notes=lst(notes), done=lst(done), body=body),
        cwd=workspace(ctx),
        resume="",
        agent=READER,
        timeout=int(ctx.settings.get("gitlab_comments.desc_timeout_s", 300)),  # 26.11: до 44 вызовов и 5 мин
        stream_path=os.path.join(tracedir(ctx), f"oc-desc-{ctx.run_id}.jsonl"),
    )
    m = re.search(r"===\s*description\s*===\s*(.+?)\s*===\s*end\s*===", final or "", re.S)
    text = m.group(1).strip() if m else ""
    if len(text) < max(80, len(body) // 3):  # пусто/обрезано — не портим описание
        ctx.log.info(f"{mr['id']}: исправленное описание не получено — не трогаю")
        return False
    if ctx.dry_run:
        dest = os.path.join(tracedir(ctx), f"oc-desc-{ctx.run_id}.md")
        with open(dest, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        ctx.log.info(f"[dry] новое описание MR {mr['id']} → {dest}")
    return (
        ctx.effect(
            "update MR description",
            mr["id"],
            lambda: gl.set_description(mr["id"], text) or True,
            audit="gitlab_comments.description",
            detail="; ".join([*notes, *done])[:80],
        )
        is not None
    )


def _describe(ctx, mr, verdicts, r: _Landed, sid: str, eng) -> bool:
    """Правка описания MR по тому, что реально в ветке: desc у fix — когда правка легла (иначе описание
    расходится с кодом), у split — когда разделение вышло, у answer/прочих — как есть. → описание поправлено."""
    notes = [
        v["desc"]
        for n, v in enumerate(verdicts, 1)
        if v["desc"]
        and n not in r.postponed
        and (v["verdict"] != FIX or (r.landed and n in r.addressed))
        and (v["verdict"] != SPLIT or (r.splits.get(n) or {}).get("ok"))
    ]
    done = [r.addressed[n] for n in sorted(r.addressed)] if r.landed else []
    return _update_description(ctx, mr, notes, sid, done, eng) if (notes or done) and sid else False
