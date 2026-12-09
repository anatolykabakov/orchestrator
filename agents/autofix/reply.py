"""Ответы по тредам после правки: «Поправил в sha», fixes — в очередь, hold, human; ответы, пережившие обрыв хода."""

from __future__ import annotations

import collections
import json
import re

from orchestrator.agents.shared import inbox, status
from orchestrator.agents.shared import hold as holds
from orchestrator.agents.autofix.describe import drop_desc_mentions
from orchestrator.agents.autofix.fix import not_in_commit
from orchestrator.agents.autofix.models import ANSWER, ELSEWHERE, FIX, HUMAN, SPLIT, Outcome, Verdict
from orchestrator.agents.autofix.queue import is_answered, owner_decision
from orchestrator.agents.autofix.threads import (
    handed_key,
    head_key,
    mark_seen,
    origin,
    pending_key,
    reply_to,
    short,
    thread_link,
    who_where,
)


def flush_pending(ctx, mr, threads) -> list[dict]:
    """Ответы «Поправил в <sha>» по правке, которая запушена, но ход оборвался до ответов (13.11, !248:
    перезапуск через 4 с после push — тред остался без ответа, следующий прогон нашёл правку уже в ветке,
    «файлы не изменены» → к человеку). Публикует их и возвращает треды без отвеченных."""
    try:
        pend = ctx.ledger.get_json(pending_key(mr), {})
    except ValueError:
        pend = {}
    if not pend.get("items") or ctx.dry_run:
        return threads
    gl, rest = ctx.services.gitlab, []
    seen_at = pend.get("last") or {}  # last_note_id треда на момент push
    for t in threads:
        text = pend["items"].get(t["id"])
        if not text or (t["id"] in seen_at and str(t.get("last_note_id", "")) != seen_at[t["id"]]):
            # после обрыва ревьюер дописал в тред — это новая просьба: в обычный триаж, не «Поправил» вслепую
            rest.append(t)
            continue
        ctx.effect(
            "reply thread",
            origin(mr, t["id"]),
            lambda t=t, text=text: reply_to(gl, mr, t["id"], text),
            audit="gitlab_comments.fix",
            audit_target=mr["id"],
            detail=f"(после обрыва) {text[:70]}",
        )
        ctx.log.info(f"{origin(mr, t['id'])}: ответ по правке {pend.get('sha', '')[:8]} — после обрыва хода")
        mark_seen(ctx, mr, t)
    ctx.ledger.set_state(pending_key(mr), "")
    return rest


def save_pending(ctx, mr, verdicts: list[Verdict], addressed: dict, sha: str) -> None:
    """Ответы по запушенной правке — в ledger до рассылки: обрыв хода не теряет их (flush_pending)."""
    done = {v.thread["id"]: (v.n, v.thread) for v in verdicts if v.n in addressed}
    state = {
        "sha": sha,
        "items": {tid: f"Поправил в {sha}: {addressed[n].rstrip('.')}." for tid, (n, _) in done.items()},
        "last": {tid: str(t.get("last_note_id", "")) for tid, (_, t) in done.items()},
    }
    ctx.ledger.set_state(pending_key(mr), json.dumps(state, ensure_ascii=False))


_TICKET_TALK = re.compile(r"задач|тикет|jira|заявк", re.I)


def drop_ticket_talk(reply: str) -> str:
    """Фразы модели про заведение задачи — вон: задачу заводит оркестратор и пишет об этом сам. 09.12 lmb!202: модель
    ответила «Задачу ещё не создавал: … номера пока нет», а следом оркестратор — «Завёл задачу ADAS-56201»."""
    out = []
    for para in (reply or "").split("\n\n"):
        keep = [s for s in re.split(r"(?<=[.!?])[ \t]+", para) if s.strip() and not _TICKET_TALK.search(s)]
        if keep:
            out.append(" ".join(keep).strip())
    return "\n\n".join(out)


def final_reply(ctx, mr, v: Verdict, r: Outcome) -> tuple[str, str, Verdict] | None:
    """Итоговый вердикт треда после правки и разделения → (вердикт, ответ, v); None — тред отложен на следующий
    прогон (без ответа и дедупа). Правка не легла / разделение не вышло / «в другом MR» не нашлось — человеку."""
    n, t, verdict, reply = v.n, v.thread, v.verdict, v.reply
    where = origin(mr, t["id"])
    if n in r.postponed:  # сверх лимита правок
        ctx.log.info(f"итог {where}: fix отложен (лимит правок за ход)")
        return None
    if verdict == FIX:
        missing = not_in_commit(v.task, r.files)
        if n in r.addressed and r.landed and missing:
            # 07.12 tlr!61: кодер «вернул двойные пробелы» в README, правка схлопнулась (README не в коммите), а в тред
            # ушло «Поправил в e68f485d» — отчёт кодера сверяем с коммитом
            ctx.log.info(f"итог {where}: fix не в коммите ({', '.join(missing)})")
            return HUMAN, "", v.but(why=f"кодер отчитался, но {', '.join(missing)} в коммите {r.sha} не изменён")
        if n in r.addressed and r.landed:
            reply = f"Поправил в {r.sha}: {r.addressed[n].rstrip('.')}."
            if v.deferred:
                reply += f"\n\nОстаётся (не закрыто этим MR, к обсуждению): {v.deferred}"
            if v.elsewhere:  # правка легла здесь — соседние MR в очередь work (не легла — не трогаем)
                more, why = _elsewhere(ctx, mr, v)
                if more:
                    reply += f"\n\n{more}"
                else:
                    why = short(f"здесь поправил, в других MR не взял: {why}", 300)
                    inbox.to_human(ctx, mr, thread_link(mr, t), why, once=f"fcx:{where}")
        elif r.coder_failed:  # ход кодера сорвался — не человеку: следующий прогон повторит
            ctx.log.info(f"итог {where}: fix отложен (кодер не ответил)")
            return None
        elif r.env_failed:
            # 05.12 lmb!201: conan без профиля — три правки ушли «человеку» и пометились сделанными навсегда;
            # сбой среды не решение по треду: без ответа и дедупа, следующий прогон повторит (work.land уже сообщил мне)
            ctx.log.info(f"итог {where}: fix отложен (среда: {r.env_failed[:120]})")
            return None
        else:  # кодер пропустил / правки нет / сборка красная
            verdict = HUMAN
    if verdict == HUMAN and n in r.addressed and r.landed:  # часть треда (git rm --cached) сделал оркестратор
        v = v.but(why=f"{r.addressed[n]} — в {r.sha}. Остальное: {v.why}")
    if verdict == SPLIT:
        if n not in r.splits:  # одно разделение за прогон
            ctx.log.info(f"итог {where}: split отложен (одно за прогон)")
            return None
        s = r.splits[n]
        if s.get("ok"):
            me_n = mr["id"].rsplit("!", 1)[-1]
            how = (
                " (в целевую ветку, собирается отдельно)"
                if s["mode"] == "раздельно"
                else f" (поверх !{me_n}, вливать после него)"
            )
            target = f"в {s['mr']}{how}" if s.get("mr") else "в отдельный MR"
            reply = (
                f"Разделил: {v.title or 'вторая часть'} — {target}; здесь в {s['sha']} эти файлы "
                f"({len(s['files'])}) вернул как в целевой ветке." + (f"\n\n{v.reply}" if v.reply else "")
            )
        else:
            v, verdict = v.but(why=f"разделение не вышло: {s.get('why', '')}"), HUMAN
    if verdict == ELSEWHERE:
        reply, why = _elsewhere(ctx, mr, v)
        if not reply:
            v, verdict = v.but(why=why), HUMAN
    if verdict in (ANSWER, FIX):  # просьбы переименовать MR / поправить описание тикета — делаю сам
        from orchestrator.agents.autofix.describe import retitle
        from orchestrator.agents.shared import ticket_desc

        owner = t.get("last_voice") in ("me", "ai:review")
        done = []
        if v.ticket.get("key"):
            from orchestrator.agents.shared import new_ticket

            reply = drop_ticket_talk(reply)
            k = v.ticket["key"]
            link = f"[{k}]({new_ticket.url(k)})" if k != "ADAS-?" else k
            done.append((True, f"Завёл задачу {link}: {v.ticket['summary']}; ссылка — в описании MR."))
        if v.mr_title:
            done.append(retitle(ctx, mr, v.mr_title, owner=owner))
        if v.jira:
            done.append(ticket_desc.edit(ctx, v.jira, owner=owner))
        for ok, line in done:
            if ok:
                reply = f"{reply}\n\n{line}".strip()
            elif not reply:
                v, verdict = v.but(why=line), HUMAN
            else:
                inbox.to_human(ctx, mr, thread_link(mr, t), line, once=f"fce:{where}")
    return verdict, reply, v


def reply_threads(ctx, mr, verdicts: list[Verdict], r: Outcome) -> tuple[collections.Counter, dict]:
    """Ответы в треды MR (fix/answer/split/elsewhere), «человеку» — в ЛС, остальное — только дедуп.
    → (счётчики по вердиктам + skip/posted, id нот ответов по вердиктам — для ссылок в уведомлении)."""
    gl = ctx.services.gitlab
    me = gl.me()
    last = {t["id"]: is_answered(t, me) and not owner_decision(ctx, mr, t, me) for t in gl.unresolved_threads(mr["id"])}
    head = (gl.get_mr(mr["id"]) or {}).get("sha", "")  # голова после правок этого хода
    count = collections.Counter()
    links = {FIX: [], ANSWER: [], SPLIT: [], ELSEWHERE: []}
    for v in verdicts:
        n, t = v.n, v.thread
        final = final_reply(ctx, mr, v, r)
        if final is None:
            continue
        verdict, reply, v = final
        where = origin(mr, t["id"])
        ctx.log.info(f"итог {where}: {verdict}")
        if verdict in links:
            if v.desc:
                reply = drop_desc_mentions(reply)
                if r.desc_done:
                    reply += "\n\nОписание MR поправлено."  # desc — задание ходу описания, не текст
            if last.get(t["id"]) and not t.get("command_id"):  # уже ответили (гонка/повтор) — не дублируем
                mark_seen(ctx, mr, t)
                continue
            if ctx.dry_run:
                ctx.log.info(f"[dry] ответ {where}:\n{reply}")
            posted = ctx.effect(
                "reply thread",
                where,
                lambda t=t, reply=reply: reply_to(gl, mr, t["id"], reply),
                audit=f"gitlab_comments.{verdict}",
                audit_target=mr["id"],
                detail=reply[:80],
            )
            nid = posted or t.get("last_note_id", "")
            if nid is not None:
                count["posted"] += 1
                links[verdict].append(nid)
                if verdict == ELSEWHERE and posted and not ctx.dry_run:
                    # 05.12 adcu!3047: «Взял» ушёл мимо хода — итог работы (status.finish) не знал, что править, и
                    # завёл вторую ноту. Запоминаем свою свежую ноту: «Взял…» правится на итог.
                    status.remember_ack(ctx, status.gl(mr["id"], t["id"]), posted)
            count[verdict] += 1
        elif verdict == HUMAN:  # в GitLab не пишем
            ctx.ledger.audit("gitlab_comments.human", mr["id"], "ok", t["id"][:8], run_id=ctx.run_id)
            why = (
                r.skipped.get(n)
                or v.why
                or (v.task and f"правка не легла: {v.task}")
                or v.reply
                or "триаж: решать тебе"
            )
            inbox.to_human(ctx, mr, thread_link(mr, t), short(why, 300), once=f"fc:{where}:{t.get('last_note_id', '')}")
            if not ctx.dry_run:  # мой следующий ответ в треде — решение (owner_decision)
                ctx.ledger.set_state(handed_key(mr, t), str(t.get("last_note_id", "")))
                ctx.ledger.set_state(head_key(mr, t), head)  # новый коммит — пересмотр (_head_moved)
            count[HUMAN] += 1
        else:
            count["skip"] += 1
        if verdict != HUMAN and not ctx.dry_run and ctx.ledger.get_state(handed_key(mr, t), ""):
            ctx.ledger.set_state(handed_key(mr, t), "")  # решение выполнено — тред снова обычный
            ctx.ledger.set_state(head_key(mr, t), "")
        mark_seen(ctx, mr, t)
    return count, links


def hold_mr(ctx, mr, v: Verdict) -> dict:
    """Ревьюер/я попросили пока не править: пауза на MR (agents/shared/hold), тред паузы — мне строкой, остальные треды не
    трогаем и не помечаем — после снятия паузы их разберёт следующий прогон."""
    t = v.thread
    why = v.reply or v.task or "просят пока ничего не править"
    holds.put(ctx, mr, t, why)
    ctx.log.info(f"{mr['id']}: пауза по просьбе {t.get('last_author', '?')} — правок нет: {why[:100]}")
    inbox.to_human(
        ctx,
        mr,
        thread_link(mr, t),
        short(f"MR на паузе, демон не правит: {why}", 140),
        once=f"hold:{origin(mr, t['id'])}:{t.get('last_note_id', '')}",
    )
    mark_seen(ctx, mr, t)
    return {
        "mr": mr["id"],
        "status": "hold",
        "fixed": 0,
        "answered": 0,
        "human": 1,
        "skipped": 0,
        "pushed": False,
        "replied": 0,
    }


def _elsewhere(ctx, mr, v: Verdict) -> tuple[str, str]:
    """Правки по треду в других моих MR (act.queue_fixes), итог «Сделал» придёт в этот тред; что не правка или MR не
    нашёлся — одной строкой ко мне. → (ответ в тред, '' | почему всё ко мне)."""
    from orchestrator.agents.shared import act

    t = v.thread
    taken, left = act.queue_fixes(
        ctx,
        v.elsewhere,
        status.gl(mr["id"], t["id"]),
        f"{origin(mr, t['id'])}:{t.get('last_note_id', '')}",
        owner=t.get("last_voice") in ("me", "ai:review"),
        here=mr["id"],
        note=f"\n(по ревью {who_where(t, mr)} в {mr['id']})",
    )
    left = ([v.human] if v.human else []) + left
    if not taken:
        return "", "; ".join(left)[:300] or "правки в других MR не взяты"
    if left:
        inbox.to_human(ctx, mr, thread_link(mr, t), short("; ".join(left), 200), once=f"fcx:{origin(mr, t['id'])}")
    took = "; ".join(f"{lbl} — {task.rstrip('.')}" for lbl, task, _ in taken)
    reply = f"Взял: {took}. Отпишусь здесь, как запушу."
    if left:
        reply += "\n\nОстальное — за мной: " + "; ".join(x.split(" (")[0] for x in left) + "."
    return reply, ""
