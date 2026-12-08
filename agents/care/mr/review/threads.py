"""Сопровождение моих тредов по вердиктам модели: закрыть (resolved / clarified / withdraw), ответить, к владельцу."""

from __future__ import annotations

from orchestrator.agents.care.mr.review.context import is_mine
from orchestrator.agents.care.mr.review.models import CLOSED_TAG, CLOSERS, CLOSING


def settle_threads(ctx, gl, mr, data, threads, me, links) -> tuple[int, int, int]:
    """Вердикты модели по моим открытым тредам → действия в GitLab → (закрыто, отвечено, к владельцу).
    Рамки поверх модели: без текста или два моих подряд — не пишем; своё замечание снимаю только после ответа
    автора; спор дольше review.max_rounds — к владельцу."""
    by_id = {t["id"]: t for t in threads}
    closed = replied = handed = 0
    for v in (data.get("threads") or []) if isinstance(data, dict) else []:
        t = by_id.get(str(v.get("id") or ""))
        if not t:
            continue
        verdict, why = _verdict(ctx, mr, t, v, me)
        reply = str(v.get("reply") or "").strip()
        if verdict in CLOSERS:
            nid = _close(ctx, gl, mr, t, verdict, reply, me)
            if nid is None:
                continue
            closed += 1
            links["closed"].append(nid)
        elif verdict == "reply":
            nid = ctx.effect(
                "answer thread",
                f"{mr['id']} {t['id']}",
                lambda t=t, reply=reply: gl.reply_thread(mr["id"], t["id"], reply, role="review")
                or t.get("note_id", ""),
                audit="review.reply",
                audit_target=mr["id"],
                detail=reply[:80],
            )
            if nid is not None:
                replied += 1
                links["replied"].append(nid)
        elif verdict == "handoff":
            _hand_off(ctx, mr, t, why)
            handed += 1
    return closed, replied, handed


def _verdict(ctx, mr, t, v, me) -> tuple[str, str]:
    """Вердикт модели по треду с рамками → (вердикт, почему)."""
    verdict = str(v.get("verdict") or "wait")
    why = v.get("why")
    reply = str(v.get("reply") or "").strip()
    mine = sum(1 for n in t["notes"][1:] if is_mine(n, me, mr))
    if verdict == "reply" and (not reply or is_mine(t["notes"][-1] if t.get("notes") else {}, me, mr)):
        verdict = "wait"  # без текста или два моих подряд — не пишем
    # своё замечание снимаем только после ответа автора: без чужой реплики после моего замечания
    # clarified/withdraw — это я сам себя убедил (lmb!151: cut-in-гейт снят по доке, без автора)
    if verdict in ("clarified", "withdraw") and not any(not is_mine(n, me, mr) for n in t["notes"][1:]):
        verdict = "wait"
    if verdict == "reply" and mine >= int(ctx.settings.get("review.max_rounds", 1)):
        verdict, why = "handoff", why or "автор не согласен, а я уже отвечал"
    return verdict, why


def _close(ctx, gl, mr, t, verdict, reply, me):
    """Закрыть тред (с репликой-закрытием, если её ещё не было) → id ноты | None (эффект не прошёл)."""

    def close():
        nid = t.get("note_id", "")
        if not any(CLOSED_TAG in n["body"] for n in t["notes"] if is_mine(n, me, mr)):
            nid = gl.reply_thread(mr["id"], t["id"], f"{reply or CLOSING[verdict]}\n{CLOSED_TAG}", role="review") or nid
        gl.resolve_thread(mr["id"], t["id"])
        return nid

    return ctx.effect(
        f"close thread [{verdict}]",
        f"{mr['id']} {t['id']}",
        close,
        audit="review.close",
        audit_target=mr["id"],
        detail=f"{verdict}: {t['id'][:8]}",
    )


def _hand_off(ctx, mr, t, why) -> None:
    where = f"тред ревью {t.get('path') or ''}:{t.get('line') or ''}"
    if mr.get("web_url") and t.get("note_id"):
        where = f"[{where}]({mr['web_url']}#note_{t['note_id']})"
    ctx.report(mr, f"❗ к тебе: {where} — " f"{str(why or '')[:150]}", once=f"review-handoff:{mr['id']}:{t['id']}")
