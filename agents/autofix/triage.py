"""Триаж (reader): треды → вердикты fix / fixes / answer / split / hold / human / ignore; кэш вердиктов на сутки;
рамки автономии поверх (agents/shared/act.policy)."""

from __future__ import annotations

import json
import os
import re
import time

from orchestrator.agents.shared import prompts, land
from orchestrator.agents.shared.session import (
    DEV,
    handoff_note,
    READER,
    delta_note,
    parent_ticket,
    resumed,
    session_key,
    workspace,
)
from orchestrator.agents.shared import inbox
from orchestrator.agents.shared import hold as holds
from orchestrator.agents.autofix.describe import DESC_PENDING, desc_for_triage, desc_sent
from orchestrator.agents.autofix.models import ANSWER, ELSEWHERE, FIX, HUMAN, IGNORE, SPLIT, ALIASES, Verdict
from orchestrator.core.services.vcs.repo import discard
from orchestrator.agents.autofix.threads import origin, clean, seen_key, turn


def _say(author: str, text: str) -> str:
    """«автор: реплика» без подписи ассистента «🤖 … AI-generated» (аудит сессий 21.11: подпись в каждой реплике);
    реплика ассистента — «ассистент»."""
    from orchestrator.core.services.disclosure import is_ai, plain

    return f"{'ассистент' if is_ai(text or '') else author}: {plain(clean(text))}"


SNIPPET_LINES, SNIPPETS_CAP = 12, 12000


def _snippet(root: str, path: str, line: int) -> str:
    """Код вокруг строки треда из клона ветки MR (±SNIPPET_LINES) — модель шла за ним первыми вызовами: примерно
    половина триажей и 7 из 10 правок по ревью (аудит сессий 21.11)."""
    try:
        with open(os.path.join(root, path), encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return ""
    a, b = max(1, line - SNIPPET_LINES), min(len(lines), line + SNIPPET_LINES)
    return "\n".join(f"      {i}{'>' if i == line else ':'} {lines[i - 1][:200]}" for i in range(a, b + 1))


def render_threads(threads, root: str = "") -> str:
    out, budget = [], SNIPPETS_CAP
    for n, t in enumerate(threads, 1):
        where = f"{t['path']}:{t.get('line', 0)}" if t.get("path") else "общий"
        out.append(f"#{n} [{where}] {_say(t.get('author', 'ревьюер'), t['text'])}")
        out += [f"   ↳ {_say(r['author'], r['text'])}" for r in t.get("replies", [])]
        if t.get("owner_decision"):
            out.append(
                "   ⚑ тред отдавался владельцу MR, последняя реплика — его решение: выполни его (fix, правки в других"
                " MR — в elsewhere; answer), human — только если решение неясно"
            )
        if root and t.get("path") and t.get("line") and budget > 0:
            code = _snippet(root, t["path"], int(t["line"]))
            if code:
                out.append(f"   код в ветке MR сейчас ({t['path']}):\n{code}"[:budget])
                budget -= len(code)
    return "\n".join(out)


_SUB = re.compile(r"(?:сабмодул|подмодул|submodule|gitlink)\w*\s+`?([\w./-]+)", re.I)


_SUB_MOVE = re.compile(r"перевест|поднят|подним|сдвин|вернут|обнов|переключ|bump|move", re.I)


_CODE_FILE = re.compile(r"\.(?:cpp|cc|hpp|hh|h|c|py|cmake|txt|json|ya?ml|cfg|proto|md|sh)\b")


def _git_op(task: str) -> str:
    """Fix-задача — только перевод указателя сабмодуля → текст «к тебе» с командой; иначе пусто.

    26.11 (ревью сессий 25.11, ADAS-55323 ход 6): «Перевести сабмодуль depend/atom_addon на 899b0252» ушло в ход
    правки — модель ответила «gitlink правится только git'ом», ход впустую. Ссылки на подмодули демон в коммит
    не кладёт намеренно (repo.stage_all, adcu!2841) — такую правку делает человек."""
    sub, shas = _SUB.search(task), re.findall(r"\b[0-9a-f]{7,40}\b", task)
    if not (sub and shas and _SUB_MOVE.search(task)):
        return ""
    if _CODE_FILE.search(re.sub(r"\([^)]*\)", "", task)):  # есть правка файлов кода — не чистая git-операция
        return ""
    path, sha = sub.group(1).rstrip(".,:;`"), shas[-1]
    return f"git: сабмодуль {path} → {sha[:9]} (fetch+checkout в нём, add, commit — правкой кода не сделать)"


def norm(item: dict) -> Verdict:
    """Пункт триажа → Verdict (без треда: его прикрепляет triage_turn). Мусор / без текста → human."""
    v = str(item.get("verdict", "")).lower()
    v = ALIASES.get(v.strip(), v)
    verdict = next((x for x in (holds.HOLD, SPLIT, ELSEWHERE, FIX, ANSWER, HUMAN, IGNORE) if x in v), HUMAN)
    out = {k: str(item.get(k, "") or "").strip() for k in ("task", "deferred", "reply", "desc")}
    if verdict == SPLIT:
        paths = item.get("paths") or []
        paths = re.split(r"[,\s]+", paths) if isinstance(paths, str) else [str(x) for x in paths]
        out["paths"] = [x.strip() for x in paths if x and x.strip()]
        out["title"] = str(item.get("title", "") or "").strip()
        out["body"] = str(item.get("body", "") or "").strip()
        if not out["paths"]:
            verdict = HUMAN
    if verdict in (ELSEWHERE, FIX):  # у fix — правки в соседних MR вдобавок к этой
        out["elsewhere"] = [
            {"mr": str(f.get("mr") or "").strip(), "task": str(f.get("task") or "").strip()}
            for f in (item.get("fixes") or item.get("elsewhere") or [])
            if isinstance(f, dict) and str(f.get("task") or "").strip()
        ]
    if verdict == ELSEWHERE:
        out["human"] = str(item.get("human", "") or "").strip()
        if not out["elsewhere"]:
            verdict = HUMAN
            out["task"] = out["task"] or out["human"]
    if re.match(r"(ничего|нет|не требуется|—|-|n/?a)(\W|$)", out["deferred"], re.I):
        out["deferred"] = ""  # «Ничего — правка закрывает…» — не остаток
    if verdict in (FIX, ANSWER) and str(item.get("mr_title") or "").strip():
        out["mr_title"] = " ".join(str(item["mr_title"]).split())[:255]
    tk = item.get("ticket") if isinstance(item.get("ticket"), dict) else {}
    if verdict in (FIX, ANSWER) and str(tk.get("summary") or "").strip():
        out["ticket"] = {k: str(tk.get(k) or "").strip() for k in ("summary", "description", "where")}
    jira = item.get("jira") if isinstance(item.get("jira"), dict) else {}
    if verdict in (FIX, ANSWER) and jira.get("key") and jira.get("old") and jira.get("new"):
        out["jira"] = {k: str(jira[k]) for k in ("key", "old", "new")}
    edits = out.get("jira") or out.get("mr_title") or out.get("ticket")  # правка тикета / названия — ответ в тред пишет оркестратор
    if (verdict == FIX and not out["task"]) or (verdict == ANSWER and not out["reply"] and not edits):
        verdict = HUMAN
    if verdict == FIX and _git_op(out["task"]):
        verdict, out["why"] = HUMAN, _git_op(out["task"])
    if verdict == HUMAN and not out.get("why"):
        # пояснение модели — в «❗ к тебе» и лог (07.12: tsr!82 — причина в поле human терялась, пришло «решать тебе»)
        out["why"] = str(item.get("human", "") or "").strip()
    return Verdict.of({"verdict": verdict, **out})


def policy(ctx, mr, v: Verdict) -> Verdict:
    """Вердикт триажа треда → общая политика (agents/shared/act: мой MR, рамки автономии core/autonomy). Чья просьба —
    по последней реплике треда (я / другие). Таблица по умолчанию вердикты не меняет (правка в моём MR и ответ —
    сами); «ask» в рамках — тред уходит ко мне с причиной, «off» — пропуск. Ревьюер-ассистент — тоже я."""
    from orchestrator.agents.shared import act

    if v.verdict not in (FIX, ANSWER, SPLIT):
        return v
    as_fix = FIX if v.verdict == SPLIT else v.verdict  # разделение — правка моего MR, рамки те же
    task = v.task or v.title or "разделить MR"
    d = act.normalize({"verdict": as_fix, "reply": v.reply, "task": task})
    # замечание нашего ревьюера (ai:review) к моему MR — моя просьба: ревью запускаю я (19.11: треды mr-review в
    # adcu!2930 уходили ко мне «по рамкам автономии», как чужие)
    d = act.policy(ctx, d, owner=v.thread.get("last_voice") in ("me", "ai:review"), mr=mr, ticket="")
    verdict = {"fix": FIX, "answer": ANSWER, "ignore": IGNORE}.get(d["verdict"], HUMAN)
    if verdict == FIX and v.verdict == SPLIT:
        verdict = SPLIT
    return v.but(verdict=verdict, why=d.get("why", "") if verdict == HUMAN else "")


VERDICT_TTL = 24 * 3600  # решение триажа по треду живёт сутки (тред не менялся)


def _verdict_key(mr, t) -> str:
    return f"fc.verdict.{seen_key(mr, t)}"  # тред + его последняя реплика: новая реплика — новый триаж


def cached_verdicts(ctx, mr, threads):
    """Решения прошлого триажа по всем тредам (если тредов не трогали и не протухло) или None."""
    if any(t.get("head_moved") for t in threads):  # новый коммит после «human» — вердикт пересматриваем
        return None
    out = []
    for t in threads:
        try:
            d = json.loads(ctx.ledger.get_state(_verdict_key(mr, t), "") or "")
        except (ValueError, TypeError):
            return None
        if not isinstance(d, dict) or time.time() - d.get("at", 0) > VERDICT_TTL:
            return None
        out.append(Verdict.of(d["v"], t, len(out) + 1))
    return out


def store_verdicts(ctx, mr, verdicts) -> None:
    if ctx.dry_run:
        return
    for v in verdicts:
        ctx.ledger.set_state(
            _verdict_key(mr, v.thread), json.dumps({"at": time.time(), "v": v.to_json()}, ensure_ascii=False)
        )


def triage_turn(ctx, mr, threads, repo, sid, eng=None):
    """Ход 1: вердикт по каждому треду → ([Verdict по порядку тредов], sid); нет пункта по треду — human."""
    eng = eng or ctx.services.engine
    ticket = parent_ticket(mr)
    # карта кода проекта — быстрее ориентироваться
    runbook, sent = prompts.runbooks_once(ctx, sid, [ctx.services.runbooks.item(mr["project"])])
    rules, sent2 = prompts.rules(ctx, sid, "gitlab_comments.triage_rules", "Правила триажа тредов")
    decisions, sent3 = prompts.decisions_once(
        ctx, sid, mr.get("resolved_log") or [], [t.get("path", "") for t in threads]
    )
    prompt = prompts.render(
        "gitlab_comments.triage",
        context=delta_note(ctx, session_key(mr), mr) if sid else handoff_note(ctx, session_key(mr)),
        runbook=runbook,
        rules=rules,
        decisions=decisions,
        mr=mr["id"],
        ticket=f" (задача {ticket})" if ticket else "",
        branch=mr.get("branch", ""),
        repo=repo,
        resume=" " + prompts.text("session.tools_resume") if resumed(eng, sid) else "",
        title=mr.get("title", ""),
        description=desc_for_triage(ctx, mr, sid),
        threads=render_threads(threads, os.path.join(workspace(ctx), repo) if repo else ""),
    )
    # одна роль на сессию: триаж и правка в одной сессии под orc-dev — opencode при смене агента заново вставляет
    # каталог инструментов (12–16% истории) и первый MCP-вызов падает «Unknown tool» (аудит сессий 21.11).
    # Триаж только читает: промпт «ничего не правь», грязный клон откатывается, ручные чекауты сторожит guard
    agent = DEV if ctx.settings.get("gitlab_comments.one_role", True) else READER
    sid0 = sid
    data, sid = turn(ctx, prompt, sid=sid, agent=agent, tag="triage", eng=eng)
    if data:
        desc_sent(ctx, sid0, sid)
    else:
        DESC_PENDING.pop(sid0, None)
    if data and not isinstance(data.get("items"), list) and sid and not ctx.dry_run:  # пустой — уже просили в turn
        # ответ есть, но без items (битый JSON → взят вложенный пункт): без этого все треды молча уходили человеку
        ctx.log.info(f"триаж {mr['id']}: в ответе нет items")
        again, sid = land.finish(ctx, eng or ctx.services.engine, sid, agent, "triage")
        data = again if isinstance(again, dict) and isinstance(again.get("items"), list) else data
        if not isinstance(data.get("items"), list):
            ctx.log.info(f"триаж {mr['id']}: разборного итога нет — треды человеку")
    prompts.mark_sent(ctx, sid, sent + sent2 + sent3)
    by_n = inbox.by_n(data, norm)
    return [(by_n.get(n) or Verdict()).but(thread=t, n=n) for n, t in enumerate(threads, 1)], sid


def triage(ctx, mr, threads, wt, repo, sid0, eng) -> tuple[list[Verdict], str]:
    """Вердикт на каждый тред → (вердикты, сессия). Из прошлой попытки, если треды не менялись (сорвалось не на модели:
    push / прокси / сборка), иначе ход reader; затем рамки автономии — модель решает «что», код — «можно ли».
    Триаж только читает: защищённые пути тронул — стоп, чекаут после него грязный — откат."""
    cached = cached_verdicts(ctx, mr, threads) if sid0 else None
    if cached:
        verdicts, sid = cached, sid0
        ctx.log.info(f"{mr['id']}: триаж из прошлой попытки (новых реплик нет) — сразу к правке")
    else:
        from orchestrator.agents.shared.session import protected_check, protected_snapshot

        guard = protected_snapshot(ctx)
        verdicts, sid = triage_turn(ctx, mr, threads, repo, sid0, eng)
        protected_check(ctx, guard, f"триаж {mr['id']}", allow=wt.path if wt else "")
        store_verdicts(ctx, mr, verdicts)
    verdicts = [policy(ctx, mr, v) for v in verdicts]  # рамки автономии (agents/shared/act)
    if wt and ctx.services.git.dirty(wt.path):
        ctx.log.info(f"{mr['id']}: после триажа чекаут грязный — откатываю")
        discard(wt.path, "HEAD")
    for v in verdicts:
        ctx.log.info(f"триаж {origin(mr, v.thread['id'])}: {v.verdict} {(v.task or v.why)[:100]}")
    return verdicts, sid
