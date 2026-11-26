"""mr_review — ревью чужих MR по схеме orchestra: одно настоящее ревью, дальше сопровождение и апрув.

Первый проход (head ещё не ревьюили): исчерпывающее ревью моделью в чекауте MR (Claude — `/code-review
high`, opencode — тот же наказ текстом) → безжалостный фильтр (critical + ≤3 nit, привязка к строкам
диффа, без дублей уже написанного) → комментарии на строки.

Дальше (MR уже ревьюили): только мои открытые треды и то, что автор поменял с прошлого раза. Один ход
модели решает судьбу каждого треда — resolved («Ок, вижу — поправлено.» и закрыть), clarified (принято,
закрыть), withdraw (сам ошибся, снять), reply (ответить, тред открыт), handoff (к владельцу аккаунта —
строка в канал), wait — и смотрит новые коммиты (только критичное, через тот же фильтр).
Без изменений и без новых реплик в моих тредах модель не зовём — только проверка апрува.

Апрув — от моего имени, поэтому условие конъюнктивное и по полям GitLab, а не по мнению модели:
ревью было, в этом проходе замечаний нет, мои треды закрыты, все блокирующие обсуждения решены, пайплайн
зелёный на текущем head, не черновик, без конфликтов, GitLab разрешает и я ещё не апрувил; после
rebase с неизвестным содержанием — не апрувим. Вместе с апрувом — общий комментарий (с пометкой ИИ).
Выключатель — `review.approve`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re

from orchestrator.core import ForEach, Produce, registry
from orchestrator.core.errors import SkipItem
from orchestrator.services.vcs.repo import ensure_repo, repo_lock
from orchestrator.services.engines.opencode import _extract_json
from orchestrator.agents import prompts
from orchestrator.agents.taskctx import READER, engine, lockdir
from orchestrator.services.vcs.repo import git as _git

CLOSERS = ("resolved", "clarified", "withdraw")
CLOSING = {"resolved": "Ок, вижу — поправлено.", "clarified": "Ок, принято.", "withdraw": "Согласен, снимаю."}
CLOSED_TAG = "<!--orc-review-closed-->"
CLEAN = "Посмотрел — замечаний нет, пайплайн зелёный. Апрувлю."
THREADS_CLOSED = "Все мои замечания закрыты, пайплайн зелёный. Апрувлю."


# --- состояние ревью по MR ------------------------------------------------------------------------
def _state(ctx, mr) -> dict:
    raw = ctx.ledger.get_state(f"review.state.{mr['id']}", "") if hasattr(ctx.ledger, "get_state") else ""
    return json.loads(raw) if raw else {}


def _remember(ctx, mr, **kw):
    if ctx.dry_run:
        return
    st = {**_state(ctx, mr), **kw}
    ctx.ledger.set_state(f"review.state.{mr['id']}", json.dumps(st))


# --- дифф: строки, к которым можно привязать комментарий ------------------------------------------
def anchors(diff: str) -> dict[str, list[int]]:
    """Добавленные строки по файлам (номера новой версии) из unified diff."""
    out: dict[str, list[int]] = {}
    path, n = "", 0
    for line in (diff or "").splitlines():
        if line.startswith("+++ "):
            path = line[4:].removeprefix("b/").strip()
            continue
        m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if m:
            n = int(m.group(1))
            continue
        if not path or line.startswith("---"):
            continue
        if line.startswith("+"):
            out.setdefault(path, []).append(n)
            n += 1
        elif line.startswith("-"):
            continue
        else:
            n += 1
    return out


def _render_anchors(a: dict[str, list[int]]) -> str:
    def ranges(xs):
        out, start, prev = [], None, None
        for x in xs:
            if start is None:
                start = prev = x
            elif x == prev + 1:
                prev = x
            else:
                out.append(f"{start}-{prev}" if start != prev else str(start))
                start = prev = x
        if start is not None:
            out.append(f"{start}-{prev}" if start != prev else str(start))
        return ", ".join(out)

    return "\n".join(f"{p}: {ranges(xs)}" for p, xs in a.items()) or "(добавленных строк нет — line: null)"


def _existing(mr, skip=()) -> str:
    """Уже написанное в MR; skip — id тредов, которые и так идут в промпт целиком (мои открытые в сопровождении):
    дубль `existing` и `threads` (аудит сессий 21.11)."""
    rows = []
    for t in mr.get("threads", []) + mr.get("my_threads", []):
        if t.get("id") in skip:
            continue
        body = t.get("text") or ((t.get("notes") or [{}])[0].get("body", ""))
        where = f"{t.get('path', '')}:{t.get('line', '')}" if t.get("path") else "общий"
        rows.append(f"- [{where}] {'(закрыт) ' if t.get('resolved') else ''}{body[:300]}")
    return "\n".join(rows) or "(пока пусто — комментариев нет)"


def _context(mr) -> str:
    return f"## Описание MR (написал автор)\n{(mr.get('description') or '(описания нет)')[:6000]}"


def _task(ctx, gl, mr) -> str:
    """Задача MR (ключ в ветке/заголовке): описание тикета, для моей задачи — план демона, другие MR задачи.
    Ревью сверяет MR с задачей: описание MR пишет автор, «не сделал X» оттуда не видно (21.11: соответствие
    задаче проверял отдельный task-review в обход MR — без следа в тредах)."""
    from orchestrator.services import units
    from orchestrator.agents.taskctx import parent_ticket

    key = parent_ticket(mr)
    jira = getattr(ctx.services, "jira", None)
    if not key or not hasattr(jira, "search"):
        return ""
    try:
        rows = jira.search(f"key = {key}", limit=1, desc_max=4000)
    except Exception:  # noqa: BLE001 — без Jira ревью идёт по коду
        return ""
    if not rows:
        return ""
    tk = rows[0]
    parts = [
        f"## Задача {key} «{tk.get('summary', '')}» [{tk.get('status', '')}]\n"
        + ((tk.get("description") or "").strip() or "(описания нет)")
    ]
    plan = units.get(ctx.ledger, key, "plan") or {}
    if mr.get("mine") and plan.get("steps"):
        from orchestrator.agents.task import plan_text

        parts.append("## План задачи (по репам)\n" + plan_text(plan["steps"])[:2500])
    try:
        sib = [m for m in gl.mrs_for_ticket(key, state="all") if m["id"] != mr["id"] and m.get("state") != "closed"]
    except Exception:  # noqa: BLE001
        sib = []
    if sib:
        parts.append(
            "## Другие MR этой задачи\n" + "\n".join(f"- {m['id']} [{m.get('state', '')}] — {m.get('title', '')[:100]}" for m in sib)
        )
    return "\n\n" + "\n\n".join(parts)


def _stat(wt, base) -> str:
    """Оглавление изменений на старт хода: модель не ищет сама, какие файлы трогал MR."""
    st = _git(wt, "diff", "--stat=160", f"{base}...HEAD").stdout.strip()
    return f"\n\n## Файлы MR (git diff --stat)\n{st[:4000]}" if st else ""


# --- модель ----------------------------------------------------------------------------------------
def _run(ctx, eng, prompt, wt, tag, box: dict | None = None):
    """Ход модели в чекауте MR. Пустой ответ (обрыв соединения с qwen — ECONNRESET, таймаут) — одна
    повторная попытка; снова пусто — '' (ревью не засчитывается, см. review_one). box["sid"] ← сессия хода."""
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    for attempt in (1, 2):
        final, _sid = eng.run(
            prompt,
            cwd=wt,
            agent=READER,
            stream_path=os.path.join(tracedir, f"oc-review-{tag}-{ctx.run_id}-{attempt}.jsonl"),
        )
        if box is not None and _sid:
            box["sid"] = _sid
        if (final or "").strip():
            return final
        ctx.log.warn(f"ревью {tag}: пустой ответ модели (попытка {attempt})")
    return ""


def _suggestion(f: dict, rep) -> str:
    """Правка из форка → блок suggestion GitLab (автор применяет кнопкой): только строки вокруг якоря, ≤ 20."""
    if not isinstance(rep, dict) or not f.get("line"):
        return ""
    try:
        a, b, line = int(rep.get("from")), int(rep.get("to")), int(f["line"])
    except (TypeError, ValueError):
        return ""
    code = str(rep.get("code") or "").rstrip("\n")
    if not (a <= line <= b) or b - a > 20 or "```" in code:
        return ""
    return f"\n\n```suggestion:-{line - a}+{b - line}\n{code}\n```"


_ASIDE = re.compile(r'(:\s*(?:null|"(?:[^"\\]|\\.)*"))\s*\(')


def _strip_asides(text: str) -> str:
    """`"code": null (пояснение (с) скобками)` → `"code": null`: пояснение после значения ломает JSON."""
    out, pos = [], 0
    for m in _ASIDE.finditer(text):
        if m.start() < pos:
            continue
        i, depth = m.end(), 1
        while i < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        if m.group(1).rstrip().endswith("null") and text[i : i + 1] == '"':
            i += 1  # «null (…)"» — модель закрыла кавычкой, как строку
        out.append(text[pos : m.start()] + m.group(1))
        pos = i
    out.append(text[pos:])
    return "".join(out)


def _verify(ctx, eng, wt, sid: str, mr, findings: list[dict]) -> list[dict]:
    """Критичные замечания — один ход в форке сессии ревью (код уже прочитан, основная сессия не растёт): по каждому
    проверка «подтверди или опровергни по коду», причина и правка. Опровергнутое не публикуется; подтверждённое
    уходит текстом «проблема → почему → как исправить» и, если правка — несколько строк у якоря, блоком suggestion.
    Пачкой в один ход, как триаж → правка тредов: на локальной модели запуск на каждое замечание дорог.

    21.11 adcu!2949: «флаг до легаси-ноды не доходит» — вывод из имени класса, mqtt_client.cpp модель не открывала;
    переспрошенная, за один ход нашла цепочку mqtt_subscibe → AccessibleMqttSubscribe → CreateSubscription(MQTT)."""
    crit = [f for f in findings if f["severity"] == "critical"]
    if not ctx.settings.get("review.verify", True) or not sid or not crit:
        return findings
    lines = []
    for n, f in enumerate(crit, 1):
        where = f"{f['file']}:{f['line']}" if f.get("line") else (f.get("file") or "общее")
        lines.append(f"### #{n} ({where})\n{f['comment']}")
    try:
        final, fork_id = eng.run(
            prompts.render("review.verify", findings="\n\n".join(lines), style=prompts.text("review.style")),
            cwd=wt,
            agent=READER,
            resume=sid,
            fork=True,
            timeout=int(ctx.settings.get("review.verify_timeout_s", 1800)),
            stream_path=os.path.join(os.path.dirname(ctx.ledger.path), "traces", f"oc-review-verify-{ctx.run_id}.jsonl"),
        )
    except Exception as e:  # noqa: BLE001 — проверка не состоялась: замечания остаются как есть
        ctx.log.info(f"{mr['id']}: проверка замечаний не состоялась ({type(e).__name__})")
        return findings
    if fork_id and fork_id != sid and hasattr(eng, "delete_session"):
        eng.delete_session(fork_id, wt)  # одноразовый форк: 26.11 форки — 25% базы opencode, не удалялись
    data = _extract_json(final) if final else None
    if not (isinstance(data, dict) and isinstance(data.get("findings"), list)) and final:
        # 22.11 eval adcu!2949: «"code": null (факт ОС: …)» — невалидный JSON, разбор падал, и все замечания, в т.ч.
        # опровергнутое по коду, уходили как есть; пояснение после null/строки — выкидываем и разбираем снова
        fixed = _strip_asides(final)
        data = _extract_json(fixed) if fixed != final else data
    raw = data.get("findings") if isinstance(data, dict) else data
    by_n = {}
    for d in raw if isinstance(raw, list) else []:
        try:
            by_n[int(d.get("n"))] = d
        except (AttributeError, TypeError, ValueError):
            continue
    if not by_n:
        ctx.log.info(f"{mr['id']}: проверка замечаний без разбираемого ответа — публикую как есть")
    out, n = [], 0
    for f in findings:
        if f["severity"] != "critical":
            out.append(f)
            continue
        n += 1
        d = by_n.get(n, {})
        verdict = str(d.get("verdict") or "").lower()
        prem = d.get("premises") if isinstance(d.get("premises"), list) else []
        if verdict == "confirmed" and any(isinstance(p, dict) and not p.get("code") for p in prem):
            verdict = "refuted"  # предпосылка без решающего звена path:line — замечание не доказано (правило промпта)
            d = {**d, "why": "предпосылка без path:line: " + "; ".join(
                str(p.get("claim"))[:80] for p in prem if isinstance(p, dict) and not p.get("code"))}
        if verdict == "refuted":
            ctx.log.info(f"{mr['id']}: замечание {f['file']}:{f['line']} опровергнуто проверкой — "
                         f"{str(d.get('why') or d.get('evidence'))[:200]}")
            continue
        if verdict == "confirmed" and str(d.get("comment") or "").strip():
            f = {**f, "comment": str(d["comment"]).strip()[:3000] + _suggestion(f, d.get("replace"))}
        out.append(f)
    return out


def _norm(t: str) -> str:
    return " ".join(re.sub(r"[«»\"'`*_]", "", t or "").lower().split())


def _filter(ctx, eng, report: str, mr, diff_anchors, *, follow_up=False, task: str = "") -> list[dict]:
    st = ctx.settings
    max_comments = int(st.get("review.max_comments_per_mr", 6))
    max_nits = 0 if follow_up else int(st.get("review.max_nits_per_mr", 3))
    prompt = prompts.render(
        "review.filter",
        mode=prompts.text("review.filter_followup_mode") if follow_up else "",
        max_nits=max_nits,
        style=prompts.text("review.style"),
        anchors=_render_anchors(diff_anchors),
        context=_context(mr) + task,
        existing=_existing(mr),
        report=report[:60000],
        max_comments=max_comments,
    )
    data = _extract_json(eng.ask(prompt))
    if not (isinstance(data, list) or (isinstance(data, dict) and "findings" in data)):
        _again(ctx, mr)
        raise SkipItem(f"{mr['id']}: фильтр ревью не ответил JSON — повторю в следующий раз")
    raw = data.get("findings") if isinstance(data, dict) else data
    out = []
    for f in raw if isinstance(raw, list) else []:
        if not isinstance(f, dict) or not str(f.get("comment") or "").strip():
            continue
        line = f.get("line") if isinstance(f.get("line"), int) else 0
        path = str(f.get("file") or "")
        if line and line not in diff_anchors.get(path, []):
            line = 0  # строка не из диффа — общим комментом с файлом
        sev = f.get("severity")
        if sev == "task":
            # «по задаче не сделано» — только с дословной цитатой требования (защита от придумок, как в task_review)
            quote = _norm(str(f.get("quote") or ""))
            if len(quote) < 12 or quote not in _norm(task):
                continue
        out.append(
            {
                "severity": "critical" if sev in ("critical", "task") else "nit",
                "file": path,
                "line": line,
                "comment": str(f["comment"]).strip(),
            }
        )
    crit = [f for f in out if f["severity"] == "critical"]
    nits = [f for f in out if f["severity"] != "critical"][:max_nits]
    return (crit + nits)[:max_comments]


# --- публикация ------------------------------------------------------------------------------------
def _post(ctx, gl, mr, findings, st, ids=None) -> int:
    budget = int(ctx.settings.get("review.max_comments_per_mr", 6)) - int(st.get("comments", 0))
    seen = {(t.get("path"), t.get("line")) for t in mr.get("my_threads", [])}
    posted = 0
    for f in findings:
        if posted >= budget or (f["file"], f["line"]) in seen and f["line"]:
            continue
        if ctx.dry_run:  # dry — намерение в журнал (ревью «вхолостую» смотрят по audit)
            ctx.ledger.audit("review.comment", mr["id"], "dry", f["comment"][:60], run_id=ctx.run_id)
        nid = ctx.effect(
            "post review comment",
            f"{mr['id']} {f['file']}:{f['line']}",
            lambda f=f: gl.post_comment(mr["id"], f["line"], f["comment"], path=f["file"]) or "",
            audit="review.comment",
            audit_target=mr["id"],
            detail=f["comment"][:60],
        )
        if nid is not None:
            posted += 1
            if ids is not None:
                ids.append(nid)
    return posted


def _delta(wt, old: str, target: str) -> tuple[str, str]:
    """→ (вид: none|commits|unknown, текст для промпта)."""
    head = _git(wt, "rev-parse", "HEAD").stdout.strip()
    if not old or old == head:
        return "none", "(новых изменений нет)"
    if _git(wt, "merge-base", "--is-ancestor", old, "HEAD").returncode == 0:
        stat = _git(wt, "diff", "--stat", f"{old}..HEAD").stdout[-4000:]
        diff = _git(wt, "diff", f"{old}..HEAD").stdout[:40000]
        return "commits", f"Коммиты после прошлого ревью ({old[:10]}..{head[:10]}):\n{stat}\n{diff}"
    return "unknown", (
        f"Ветку переписали (rebase): прошлый ревьюенный head {old[:10]} не предок текущего. "
        f"Сравни сам: `git range-diff origin/{target}...{old} origin/{target}...HEAD` "
        "(если коммит доступен) — и смотри только изменения автора, не target."
    )


# --- треды -----------------------------------------------------------------------------------------
def _is_mine(n: dict, me: str, mr: dict | None = None) -> bool:
    """Реплика ассистента ревью (или моя ручная — в чужом MR, где я ревьюер)."""
    v = n.get("voice")
    if v is None:  # без разметки голосов (фейки, старые данные) — по автору
        return n.get("author") == me
    return v == "ai:review" or (v == "me" and not (mr or {}).get("mine"))


def _render_threads(threads, me: str, mr: dict | None = None) -> str:
    if not threads:
        return "(открытых тредов нет — только посмотри новые изменения)"
    out = []
    for t in threads:
        mine = sum(1 for n in t["notes"][1:] if _is_mine(n, me, mr))
        talk = "\n".join(f"  [{_who(n, me, mr)}] {n['body'][:800]}" for n in t["notes"])
        out.append(
            f"### тред {t['id']}  [{t.get('path') or 'общий'}:{t.get('line') or ''}]  — моих ответов: {mine}\n{talk}"
        )
    return "\n\n".join(out)


def _who(n: dict, me: str, mr: dict | None) -> str:
    if _is_mine(n, me, mr):
        return "я (ревью)"
    v = n.get("voice") or n.get("author", "?")
    return {"me": "автор MR (владелец аккаунта, сам)", "ai:fix_comments": "автор MR (ассистент правок)"}.get(v, v)


def _apply_threads(ctx, gl, mr, data, threads, me, links=None) -> dict:
    by_id = {t["id"]: t for t in threads}
    max_rounds = int(ctx.settings.get("review.max_rounds", 1))
    counts = {"closed": 0, "replied": 0, "handed": 0}
    for v in (data.get("threads") or []) if isinstance(data, dict) else []:
        t = by_id.get(str(v.get("id") or ""))
        if not t:
            continue
        verdict = str(v.get("verdict") or "wait")
        reply = str(v.get("reply") or "").strip()
        mine = sum(1 for n in t["notes"][1:] if _is_mine(n, me, mr))
        if verdict == "reply" and (not reply or _is_mine(t["notes"][-1] if t.get("notes") else {}, me, mr)):
            verdict = "wait"  # без текста или два моих подряд — не пишем
        # своё замечание снимаем только после ответа автора: без чужой реплики после моего замечания
        # clarified/withdraw — это я сам себя убедил (lmb!151: cut-in-гейт снят по доке, без автора)
        if verdict in ("clarified", "withdraw") and not any(not _is_mine(n, me, mr) for n in t["notes"][1:]):
            verdict = "wait"
        if verdict == "reply" and mine >= max_rounds:
            verdict, v["why"] = "handoff", v.get("why") or "автор не согласен, а я уже отвечал"
        if verdict in CLOSERS:

            def _close(t=t, verdict=verdict, reply=reply):
                nid = t.get("note_id", "")
                if not any(CLOSED_TAG in n["body"] for n in t["notes"] if _is_mine(n, me, mr)):
                    nid = (
                        gl.reply_thread(mr["id"], t["id"], f"{reply or CLOSING[verdict]}\n{CLOSED_TAG}", role="review")
                        or nid
                    )
                gl.resolve_thread(mr["id"], t["id"])
                return nid

            nid = ctx.effect(
                f"close thread [{verdict}]",
                f"{mr['id']} {t['id']}",
                _close,
                audit="review.close",
                audit_target=mr["id"],
                detail=f"{verdict}: {t['id'][:8]}",
            )
            if nid is None:
                continue
            counts["closed"] += 1
            if links is not None:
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
                counts["replied"] += 1
                if links is not None:
                    links["replied"].append(nid)
        elif verdict == "handoff":
            where = f"тред ревью {t.get('path') or ''}:{t.get('line') or ''}"
            if mr.get("web_url") and t.get("note_id"):
                where = f"[{where}]({mr['web_url']}#note_{t['note_id']})"
            ctx.report(
                mr,
                f"❗ к тебе: {where} — " f"{str(v.get('why') or '')[:150]}",
                once=f"review-handoff:{mr['id']}:{t['id']}",
            )
            counts["handed"] += 1
    return counts


# --- апрув -----------------------------------------------------------------------------------------
def blockers(ctx, gl, mr, *, findings: int, delta_kind: str) -> list[str]:
    if not ctx.settings.get("review.approve", True):
        return ["апрув выключен (review.approve)"]
    out = []
    if findings:
        out.append(f"в этом проходе {findings} замечаний")
    if delta_kind == "unknown":
        out.append("rebase, что поменялось — неизвестно")
    if mr.get("draft"):
        out.append("черновик")
    if mr.get("has_conflicts"):
        out.append("конфликты с target")
    if not mr.get("blocking_resolved", True):
        out.append("есть нерешённые обсуждения")
    open_mine = [t for t in mr.get("my_threads", []) if not t.get("resolved")]
    if open_mine:
        out.append(f"моих открытых тредов: {len(open_mine)}")
    pl = mr.get("pipeline") or {}
    if pl.get("status") != "success":
        out.append(f"пайплайн {pl.get('status') or 'нет'}")
    elif pl.get("sha") and mr.get("sha") and pl["sha"] != mr["sha"]:
        out.append("пайплайн зелёный не на текущем head")
    a = gl.approvals(mr["id"]) if hasattr(gl, "approvals") else {}
    if not a:
        out.append("не прочитал состояние апрувов")
    elif a.get("user_has_approved"):
        out.append("уже апрувил")
    elif a.get("user_can_approve") is False:
        out.append("GitLab не даёт мне апрувить")
    return out


def _approve(ctx, gl, mr, *, findings: int, delta_kind: str, first: bool) -> str:
    if mr.get("mine"):
        return ""  # свой MR не апрувим — ревью ассистента для автора, замечания разбирает ассистент правок
    fresh = gl.get_mr(mr["id"]) or mr  # пайплайн и треды двигаются, пока идёт ревью
    reviewed = mr.get("sha", "")  # head, который смотрело ревью (ход — десятки минут)
    stop = blockers(ctx, gl, fresh, findings=findings, delta_kind=delta_kind)
    if reviewed and fresh.get("sha") and fresh["sha"] != reviewed:
        # аудит ponytail 15.11: автор запушил во время ревью, CI успел позеленеть — апрув ушёл бы на непросмотренный код
        stop.append(f"head сдвинулся после ревью ({reviewed[:8]} → {fresh['sha'][:8]})")
    if stop:
        ctx.log.info(f"{mr['id']}: не апрувлю — {'; '.join(stop)}")
        return ""
    if ctx.dry_run:
        ctx.acting("approve", mr["id"])
        return "dry"

    def _approve():
        if not gl.approve(mr["id"], reviewed or fresh.get("sha", "")):  # GitLab отклонит, если head уже другой
            return False
        gl.post_note(mr["id"], CLEAN if first else THREADS_CLOSED, role="review")
        return True

    if not ctx.effect(
        "approve", mr["id"], _approve, audit="review.approve", detail=lambda ok: "" if ok else "GitLab не принял апрув"
    ):
        ctx.log.warn(f"{mr['id']}: GitLab не принял апрув")
        return ""
    return "approved"


# --- один MR ---------------------------------------------------------------------------------------
@registry.agent("review.select_queue")
def select_queue(ctx, _params):
    gl = ctx.services.gitlab
    projects = ctx.settings.get("review.projects", [])
    queue = getattr(gl, "review_queue", gl.open_mrs)  # прод: MR где я ревьюер; fake: все
    from orchestrator.agents.inbox import hold
    from orchestrator.agents.inbox.gitlab import _by_id
    from orchestrator.agents.care.events import wake

    if getattr(gl, "targets", None):
        found = queue(projects or None)
    else:
        # полный обход очереди раз в 3 ч; между ними — MR с новым head / репликой (watch: mr.review)
        g = wake.gate(ctx, "mr-review")
        if g is None:
            return []
        full, keys = g
        found = queue(projects or None) if full else _by_id(ctx, gl, keys)
    mrs = [m for m in found if not (m.get("mine") and hold.active(ctx, m))]  # мой MR на паузе
    ctx.log.info(f"очередь ревью: {len(mrs)} MR")
    return mrs


_BUDGET: dict[str, list[int]] = {}  # run_id → [ревью ходом модели в этом прогоне]


def _again(ctx, mr) -> None:
    """Ревью MR не состоялось/отложено — следующим прогоном (не ждать полного обхода очереди). Не больше 3 раз на
    head: 25.11 adcu!2970 после мержа (ветки нет) — 16 прогонов подряд с «couldn't find remote ref» (ревью 26.11)."""
    from orchestrator.agents.care.events import wake

    key = f"review.again.{mr.get('id', '')}@{str(mr.get('sha', ''))[:12]}"
    n = int(ctx.ledger.get_state(key, "0") or 0)
    if n >= 3:
        ctx.log.info(f"mr-review {mr.get('id', '')}: отложено уже {n} раз на этом head — жду новый head или обход")
        return
    if not ctx.dry_run:
        ctx.ledger.set_state(key, str(n + 1))
    wake.poke(ctx, "mr-review", mr.get("id", ""))


def _cap(ctx):
    return ctx.settings.get("review.max_mrs_per_run", 3)


@registry.agent("review.one_mr")
def review_one(ctx, mr):
    gl = ctx.services.gitlab
    me = gl.me() if hasattr(gl, "me") else "me"
    st = _state(ctx, mr)
    sha = mr.get("sha", "")
    open_mine = [t for t in mr.get("my_threads", []) if not t.get("resolved")]
    talked = [t for t in open_mine if t.get("notes") and not _is_mine(t["notes"][-1], me, mr)]
    if not st.get("head") and sha and ctx.ledger.done("reviewed", f"{mr['id']}@{sha}"):
        st = {"head": sha, "comments": len(mr.get("my_threads", []))}  # отревьюен прежней схемой
    first = not st.get("head")
    if not first and st["head"] == sha and not talked:
        # нового ничего: ни коммитов, ни ответов в моих тредах — модель не нужна, только апрув
        res = _approve(ctx, gl, mr, findings=0, delta_kind="none", first=False)
        if res == "approved":
            ctx.report(mr, "ревью: апрув")
        raise SkipItem(f"{mr['id']}: без изменений @{sha[:8]}" + (" — апрув" if res == "approved" else ""))

    # лимит — на ревью ходом модели, а не на MR очереди (аудит ponytail 15.11: Limit до ForEach съедал
    # места MR «без изменений», и последние 6 из 16 не смотрелись никогда)
    run = f"{ctx.run_id}:{id(ctx.ledger)}"
    if run not in _BUDGET:
        _BUDGET.clear()  # прошлые прогоны не копим
    used = _BUDGET.setdefault(run, [0])
    if used[0] >= _cap(ctx):
        _again(ctx, mr)
        raise SkipItem(f"{mr['id']}: лимит ревью за прогон ({_cap(ctx)}) — в следующий прогон")
    used[0] += 1

    # чекаут демона общий с gitlab-comments/fix-pipeline (джобы параллельны): ensure_repo переключает
    # ветку и чистит дерево — не посреди чужой правки/сборки; ждём, пока репу отпустят
    try:
        with repo_lock(lockdir(ctx), mr["project"]):
            return _review_at(ctx, gl, mr, me=me, st=st, sha=sha, first=first, open_mine=open_mine, talked=bool(talked))
    except _NoTurn:
        # до хода модели не дошло (дифф автора тот же, MR занят, нет дерева) — место в бюджете не тратим (ревью
        # 26.11: три перебазированных MR съедали лимит, MR с изменениями ждали следующего прогона)
        used[0] -= 1
        raise


_PIN = re.compile(r"""["'][\w.+-]+/[^"'@\s]+@[\w./-]+(?:#[0-9a-f]+)?["']""")


class _NoTurn(SkipItem):
    """Пропуск ревью ДО хода модели — место в бюджете прогона возвращается."""


def fingerprint(wt: str, target: str) -> str:
    """Отпечаток изменений автора MR: дифф от merge-base с target без conan.lock, без строк с пинами пакетов
    и без номеров строк. Ребейз на свежий target и бамп пина его не меняют — повторное ревью моделью не нужно
    (неделя 16–20.11: mr-review — 21 ч модели, заметная часть — на такие сдвиги head)."""
    diff = _git(
        wt, "diff", "--unified=0", f"origin/{target}...HEAD", "--", ".", ":(exclude,glob)**/conan.lock"
    ).stdout
    keep = [
        ln
        for ln in diff.splitlines()
        if not ln.startswith(("@@", "index ", "diff --git", "--- ", "+++ ", "new file", "deleted file", "similarity"))
        and not (ln[:1] in "+-" and _PIN.search(ln))
    ]
    return hashlib.sha1("\n".join(keep).encode()).hexdigest()[:16]


def _review_at(ctx, gl, mr, *, me, st, sha, first, open_mine, talked=False):
    """Ревью в чекауте демона (под repo_lock)."""
    from orchestrator.agents.taskctx import work_pending

    busy = work_pending(ctx, mr) if not ctx.dry_run else ""
    if busy:
        _again(ctx, mr)
        raise _NoTurn(f"{mr['id']}: по MR идёт работа ({busy}) — ревью после неё")
    wt = ensure_repo(ctx.settings, gl, mr["project"], mr.get("branch", ""), ctx.log)
    if not wt:
        _again(ctx, mr)
        raise _NoTurn(f"{mr['id']}: не удалось получить рабочее дерево для ревью")
    target = mr.get("target") or "master"
    fp = fingerprint(wt, target)
    if not first and not talked and st.get("fp") == fp:
        _remember(ctx, mr, head=sha, fp=fp)
        raise _NoTurn(f"{mr['id']}: @{sha[:8]} — дифф автора тот же (ребейз/бамп), ревью не нужно")
    eng = engine(ctx, "review")
    # рунбук юзкейса mr_review («только подтверждённое») — правила ФИЛЬТРА; проходу ревью («лучше лишнее») он
    # противоречил (аудит сессий 21.11) — сюда только рунбук репы
    runbook, _sent = prompts.runbooks_once(ctx, "", [ctx.services.runbooks.item(mr["project"])])
    # строки для привязки — из локального диффа чекаута: API /changes обрезает дифф больших файлов,
    # и замечания по ним уходили общими комментариями (lmb!151: ekf_lane_estimator.cpp:0)
    local = _git(wt, "diff", "--unified=0", f"origin/{target}...HEAD").stdout
    diff_anchors = anchors(local) if local.strip() else anchors(gl.diff(mr["id"]))
    out = {"mr": mr["id"], "mode": "review" if first else "followup", "findings": [], "posted": 0}
    links = {"posted": [], "closed": [], "replied": []}  # id нот — ссылки в уведомлении

    if first:
        task = _task(ctx, gl, mr)
        base = _git(wt, "merge-base", f"origin/{target}", "HEAD").stdout.strip()[:12] or f"origin/{target}"
        slash = (
            f"/code-review {ctx.settings.get('review.effort', 'high')}\n\n"
            if getattr(eng, "name", "") == "claude"
            else ""
        )
        rbox: dict = {}
        report = _run(
            ctx,
            eng,
            prompts.render(
                "review.review",
                clone=wt,
                head=_git(wt, "rev-parse", "--short=12", "HEAD").stdout.strip(),
                slash=slash,
                runbook=runbook,
                mr=mr["id"],
                title=mr.get("title", ""),
                target=target,
                base=base,
                context=_context(mr) + _stat(wt, base) + task,
            ),
            wt,
            "full",
            rbox,
        )
        if not report.strip():
            # таймаут/сбой модели — это не «замечаний нет»: не помечаем ревьюенным и не апрувим
            _again(ctx, mr)
            raise SkipItem(f"{mr['id']}: ревью не получилось (пустой ответ модели) — повторю в следующий раз")
        out["findings"] = _verify(
            ctx, eng, wt, rbox.get("sid", ""), mr, _filter(ctx, eng, report, mr, diff_anchors, task=task)
        )
        out["posted"] = _post(ctx, gl, mr, out["findings"], st, links["posted"])
        _remember(ctx, mr, head=sha, fp=fp, comments=int(st.get("comments", 0)) + out["posted"])
        delta_kind = "none"
    else:
        delta_kind, delta = _delta(wt, st["head"], target)
        fbox: dict = {}
        data = _extract_json(
            _run(
                ctx,
                eng,
                prompts.render(
                    "review.followup",
                    clone=wt,
                    head=_git(wt, "rev-parse", "--short=12", "HEAD").stdout.strip(),
                    runbook=runbook,
                    mr=mr["id"],
                    title=mr.get("title", ""),
                    context=_context(mr),
                    delta=delta,
                    existing=_existing(mr, {t.get("id") for t in open_mine}),
                    threads=_render_threads(open_mine, me, mr),
                    max_rounds=int(ctx.settings.get("review.max_rounds", 1)),
                    style=prompts.text("review.style"),
                ),
                wt,
                "followup",
                fbox,
            )
        )
        if not isinstance(data, dict) or not ("threads" in data or "findings" in data):
            _again(ctx, mr)
            raise SkipItem(f"{mr['id']}: сопровождение не получилось (ответ модели не разобран) — повторю")
        out.update(_apply_threads(ctx, gl, mr, data, open_mine, me, links))
        raw = data.get("findings") if isinstance(data, dict) and delta_kind != "none" else []
        if raw:
            report = "\n".join(
                f"- [{f.get('severity', 'critical')}] {f.get('file', '')}:{f.get('line', '')} "
                f"{f.get('comment', '')}"
                for f in raw
                if isinstance(f, dict)
            )
            out["findings"] = _verify(
                ctx, eng, wt, fbox.get("sid", ""), mr, _filter(ctx, eng, report, mr, diff_anchors, follow_up=True)
            )
            out["posted"] = _post(ctx, gl, mr, out["findings"], st, links["posted"])
        _remember(ctx, mr, head=sha, fp=fp, comments=int(st.get("comments", 0)) + out["posted"])

    # блокирует апрув то, что НАЙДЕНО, а не только опубликовано: при исчерпанном лимите комментариев или
    # дубле строки posted=0, а critical есть — иначе апрув «замечаний нет» от имени владельца (ревью кода, H3)
    critical = sum(
        1 for f in out["findings"] if isinstance(f, dict) and str(f.get("severity", "critical")).lower() == "critical"
    )
    out["approval"] = _approve(ctx, gl, mr, findings=max(out["posted"], critical), delta_kind=delta_kind, first=first)
    parts = []
    if out["posted"]:
        parts.append(ctx.links(mr, links["posted"], "замечаний"))
    if out.get("closed"):
        parts.append(ctx.links(mr, links["closed"], "закрыл тредов"))
    if out.get("replied"):
        parts.append(ctx.links(mr, links["replied"], "ответил"))
    if out["approval"] == "approved":
        parts.append("апрув")
    if not parts and first and not ctx.dry_run:
        parts.append("замечаний нет")
    if parts:
        ctx.report(mr, "ревью: " + "; ".join(parts))
    ctx.ledger.audit(
        "review.run",
        mr["id"],
        "ok",
        json.dumps({k: v for k, v in out.items() if k != "findings"}, ensure_ascii=False)[:200],
        run_id=ctx.run_id,
    )
    return out


@registry.agent("review.report")
def report(ctx, results):
    results = [r for r in results if r]
    total = sum(len(r["findings"]) for r in results)
    posted = sum(r["posted"] for r in results)
    ctx.log.info(f"ревью готово: MR={len(results)} findings={total} posted={posted}")
    return {"reviewed": len(results), "findings": total, "posted": posted, "details": results}


mr_review = registry.pipeline(
    "mr_review",
    [
        Produce(lambda ctx: None),  # источник: игнорируем job-params
        select_queue,
        ForEach(review_one, on_error="collect"),  # лимит ходов модели — внутри review_one (_BUDGET)
        report,
    ],
)
