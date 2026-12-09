"""Описание MR вслед за кодом: что триаж видел, правка описания коротким ходом той же сессии."""

from __future__ import annotations

import os
import re

from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import READER, tracedir, workspace
from orchestrator.agents.autofix.models import FIX, SPLIT, Outcome
from orchestrator.agents.autofix.threads import clean


def retitle(ctx, mr, title: str, *, owner: bool) -> tuple[bool, str]:
    """Переименовать мой MR по просьбе в треде → (сделано, строка в тред | причина мне). Draft: сохраняется,
    рамки — autonomy `mr_title`."""
    from orchestrator.core import autonomy

    old = str(mr.get("title") or "")
    draft = re.match(r"\s*(draft:|\[draft\]|wip:)\s*", old, re.I)
    title = re.sub(r"^\s*(draft:|\[draft\]|wip:)\s*", "", title, flags=re.I).strip()
    if draft:
        title = f"Draft: {title}"
    if not title.strip():
        return False, "переименовать MR: не ясно, в какое название"
    if title == old:
        return True, f"MR уже называется «{title}»."
    mode = autonomy.mode(ctx, "mr_title", owner)
    if mode not in ("auto", "notify"):
        return False, f"переименовать MR в «{title}»: решать тебе (рамки автономии mr_title: {mode})"
    done = f"Переименовал MR: «{old}» → «{title}»."
    if ctx.dry_run:
        ctx.log.info(f"[dry] {mr['id']}: {done}")
        return True, done
    ctx.services.gitlab.set_title(mr["id"], title)
    mr["title"] = title
    ctx.log.info(f"{mr['id']}: {done}")
    if mode == "notify":
        ctx.report(mr, done)
    return True, done


def open_tickets(ctx, mr, verdicts: list) -> list:
    """Просьба в треде завести задачу (поле ticket) → задача на меня (рамки new_ticket) до правки описания MR:
    ссылку на неё ход описания ставит туда, куда просили (where). 09.12 lmb!202: Даниил просил задачу и её номер в
    «Остаётся» — демон не умел и отдал мне. Один тикет на реплику треда (ledger), повтор хода второй не заводит."""
    from orchestrator.core import autonomy
    from orchestrator.agents.autofix.models import ANSWER, HUMAN
    from orchestrator.agents.autofix.threads import origin, thread_link
    from orchestrator.agents.shared import new_ticket

    out = []
    for v in verdicts:
        if not v.ticket or v.verdict not in (FIX, ANSWER):
            out.append(v)
            continue
        t, tk = v.thread, dict(v.ticket)
        once = f"fc.ticket.{origin(mr, t['id'])}:{t.get('last_note_id', '')}"
        key = ctx.ledger.get_state(once, "") if ctx.ledger is not None else ""
        if not key:
            mode = autonomy.mode(ctx, "new_ticket", t.get("last_voice") in ("me", "ai:review"))
            if mode not in ("auto", "notify"):
                out.append(
                    v.but(
                        verdict=HUMAN,
                        desc="",
                        why=f"завести задачу «{tk['summary']}»: решать тебе (new_ticket: {mode})",
                    )
                )
                continue
            if ctx.dry_run:
                ctx.log.info(f"[dry] {mr['id']}: завёл бы задачу «{tk['summary']}»")
                key = "ADAS-?"
            else:
                body = (tk.get("description") or tk["summary"]) + f"\n\nИсточник: {thread_link(mr, t)} в {mr['id']}"
                try:
                    key, _ = new_ticket.for_me(ctx, tk["summary"], body)
                except Exception as e:  # noqa: BLE001 — Jira не дала завести: тред мне
                    out.append(v.but(verdict=HUMAN, desc="", why=f"задача не завелась ({type(e).__name__}: {e})"[:300]))
                    continue
                ctx.ledger.set_state(once, key)
                ctx.log.info(f"{mr['id']}: завёл задачу {key} — {tk['summary']}")
                if mode == "notify":
                    ctx.report(mr, f"завёл задачу {key} по просьбе в треде: {tk['summary']}")
        tk["key"] = key
        link = f"[{key}]({new_ticket.url(key)})" if key != "ADAS-?" else key
        where = tk.get("where") or "раздел про открытое"
        desc = f"добавить ссылку на задачу {link} ({tk['summary']}) — {where}"
        out.append(v.but(ticket=tk, desc=f"{v.desc}; {desc}" if v.desc else desc))
    return out


def drop_desc_mentions(reply: str) -> str:
    """Фразы модели про описание MR («Описание привожу в соответствие») — вон: о правке описания
    пишет оркестратор, и только если она прошла."""
    parts = re.split(r"(?<=[.!?])\s+", reply.strip())
    return " ".join(x for x in parts if not re.search(r"описани[еяю]", x, re.I)).strip()


DESC_CAP = 4000


DESC_PENDING: dict[str, tuple[str, str]] = {}


def desc_sent(ctx, sid_before: str, sid_after: str) -> None:
    got = DESC_PENDING.pop(sid_before, None)
    if got and sid_after and not ctx.dry_run:
        ctx.ledger.set_state(f"fc.desc_sent.{sid_after}", got[0])
        ctx.ledger.set_state(f"fc.desc_text.{sid_after}", got[1])


def desc_for_triage(ctx, mr, sid: str) -> str:
    """Описание MR в триаж: уже отправленное в эту сессию и не изменившееся — строкой «не менялось»; длинное —
    с обрезкой (аудит сессий 21.11: 23 тыс. знаков описания на тред в 338 знаков, 59% промпта — повтор)."""
    import hashlib

    from orchestrator.core.services.disclosure import plain

    import difflib

    text = plain(clean(mr.get("description", ""))) or "(пусто)"
    h = hashlib.sha1(text.encode()).hexdigest()[:12]
    key = f"fc.desc_sent.{sid}"
    if sid and ctx.ledger.get_state(key, "") == h:
        return "(описание MR не менялось с прошлого хода этой сессии — оно выше)"
    prev = ctx.ledger.get_state(f"fc.desc_text.{sid}", "") if sid else ""
    # «описание уже в сессии» — отмечаем ПОСЛЕ хода (desc_sent): ход не дошёл до сервера — описания в сессии нет
    # (ревью 26.11: следующий триаж получал «оно выше», а выше ничего не было)
    DESC_PENDING[sid] = (h, text)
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


def describe_mr(ctx, mr, verdicts, r: Outcome, sid: str, eng) -> bool:
    """Правка описания MR по тому, что реально в ветке: desc у fix — когда правка легла (иначе описание
    расходится с кодом), у split — когда разделение вышло, у answer/прочих — как есть. → описание поправлено."""
    notes = [
        v.desc
        for v in verdicts
        if v.desc
        and v.n not in r.postponed
        and (v.verdict != FIX or (r.landed and v.n in r.addressed))
        and (v.verdict != SPLIT or (r.splits.get(v.n) or {}).get("ok"))
    ]
    done = [r.addressed[n] for n in sorted(r.addressed)] if r.landed else []
    return _update_description(ctx, mr, notes, sid, done, eng) if (notes or done) and sid else False
