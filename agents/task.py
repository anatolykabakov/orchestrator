"""task — задача из Jira → анализ и план → правка по шагу → MR + ответ в тикет.

Схема как у fix_comments: два коротких хода ОДНОЙ сессии задачи (ledger
opencode.session.<тикет>; дальше по ней же идут ревью и CI):
1. АНАЛИЗ (orc-reader: read/grep, git на чтение, MCP, рунбук проекта) — по тикету с комментариями:
   analysis, steps [{repo, title, action, test}] (может быть пусто — причина не доказана),
   needs, jira_comment.
2. ПРАВКА (orc-dev) — ход на каждый шаг: правка в каталоге репы шага → {done, summary|reason}.

Страховка — в оркестраторе: ветка — MR задачи в репе (если есть) или новая orc/<тикет>; pre-commit
(стиль, не блокирует) → сборка+тесты (без зелёной нет пуша) → коммит, push, MR. Ответ в тикет —
jira_comment + ссылки на MR. dry (--dry-live): правка — патчем в traces, чекаут откатывается,
комментарий и MR — в лог/traces, наружу ничего, сессия в ledger не пишется.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess

from ..core import Filter, ForEach, Limit, Produce, registry
from ..services import (
    build_ok,
    ensure_repo,
    fresh_worktree,
    git_authurl,
    precommit_fix,
    push_branch,
    repo_lock,
)
from . import prompts
from .taskctx import (
    DEV,
    READER,
    lockdir,
    mark_seen,
    repo_dir,
    repo_dir_for,
    save_session,
    session_key,
    task_session,
    tracedir,
    workspace,
)


def _ticket(ctx, key: str) -> dict:
    """Тикет целиком (summary/status/description + комменты с авторами) или {key} без Jira."""
    jira = ctx.services.jira
    try:
        if hasattr(jira, "issue"):
            return {**jira.issue(key), "key": key}
    except Exception as e:  # noqa: BLE001 — без Jira агент сам сходит jira_issue
        ctx.log.info(f"task {key}: jira недоступна ({type(e).__name__})")
    return {"key": key}


DEFAULT_JQL = 'assignee = currentUser() AND status = "In Progress" ORDER BY updated DESC'


def _signature(tk: dict) -> str:
    """Состояние тикета для дедупа: статус + описание + комменты НЕ исполнителя. Свой ответ в тикет
    подпись не меняет — иначе демон гонял бы тикет по кругу."""
    me = tk.get("assignee", "")
    others = [c for c in tk.get("comments") or [] if c.get("author") != me]
    raw = f"{tk.get('status', '')}|{tk.get('description', '')}|{len(others)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _seen_key(tk: dict) -> str:
    return f"{tk['key']}@{_signature(tk)}"


@registry.agent("task.select")
def select_tickets(ctx, _p):
    """Тикеты к работе: явные (--ticket → task.tickets) или по JQL (task.jql; деф. мои In Progress).
    Каждый — целиком (с комментами): по ним дедуп и промпт анализа."""
    explicit = str(ctx.settings.get("task.tickets", "") or "")
    keys = [k for k in explicit.replace(",", " ").split() if k]
    targeted = bool(keys)
    if not targeted:
        try:
            rows = ctx.services.jira.search(ctx.settings.get("task.jql", DEFAULT_JQL), limit=20)
            keys = [r["key"] for r in rows]
        except Exception as e:  # noqa: BLE001
            ctx.log.info(f"task: jira недоступна ({type(e).__name__}) — нечего брать")
            return []
    out = []
    for k in keys:
        tk = _ticket(ctx, k)
        out.append({**tk, "targeted": targeted, "seen": ctx.ledger.done("task_seen", _seen_key(tk))})
    ctx.log.info(f"task: тикетов {len(out)}, новых {sum(1 for t in out if not t['seen'])}")
    return out


def _comments(tk: dict, limit: int = 15) -> str:
    out = []
    for c in (tk.get("comments") or [])[-limit:]:
        body = re.sub(r"\n{3,}", "\n\n", (c.get("body") or "").strip())
        out.append(f"--- {c.get('author', '?')}:\n{body[:6000]}")
    return "\n\n".join(out) or "(нет)"


def _turn(ctx, prompt, *, sid, agent, tag):
    data, new = ctx.services.opencode.run_json(
        prompt,
        cwd=workspace(ctx),
        resume=sid,
        agent=agent,
        stream_path=os.path.join(tracedir(ctx), f"oc-{tag}-{ctx.run_id}.jsonl"),
    )
    return (data if isinstance(data, dict) else {}), (new or sid)


def analyze_turn(ctx, tk: dict, sid: str) -> tuple[dict, str]:
    """Ход 1: анализ и план → ({analysis, steps, needs, jira_comment}, sid)."""
    checkouts = ctx.settings.get("checkouts", {}) or {}
    repos = "\n".join(f"- {p} → {repo_dir_for(ctx, p)}/" for p in checkouts)
    rb = getattr(ctx.services, "runbooks", None)
    runbook = prompts.runbook(*(rb.get(p) for p in checkouts)) if rb else ""
    data, sid = _turn(
        ctx,
        prompts.render(
            "task.analyze",
            tools=prompts.tools_note(sid),
            runbook=runbook,
            key=tk["key"],
            status=tk.get("status", "?"),
            summary=tk.get("summary", ""),
            description=(tk.get("description") or "(пусто)").strip(),
            comments=_comments(tk),
            ws=workspace(ctx),
            repos=repos or "- (см. каталоги cwd)",
        ),
        sid=sid,
        agent=READER,
        tag="analyze",
    )
    steps = [
        {k: str(s.get(k, "") or "").strip() for k in ("repo", "title", "action", "test")}
        for s in (data.get("steps") or [])
        if isinstance(s, dict)
    ]
    plan = {
        "analysis": str(data.get("analysis", "") or "").strip(),
        "steps": [s for s in steps if s["repo"] and s["action"]],
        "needs": str(data.get("needs", "") or "").strip(),
        "jira_comment": str(data.get("jira_comment", "") or "").strip(),
    }
    return plan, sid


def _checkout(ctx, key: str, repo: str):
    """Ветка шага: MR задачи в репе → его ветка; иначе новая orc/<тикет> от дефолтной.
    → (wt, branch, mr_ref); wt=None — чекаута нет."""
    gl = ctx.services.gitlab
    existing = gl.mrs_for_ticket(key, repo) if hasattr(gl, "mrs_for_ticket") else []
    if existing:
        branch = existing[0]["branch"]
        return ensure_repo(ctx.settings, gl, repo, branch, ctx.log), branch, existing[0]["id"]
    branch = ("orc/" + re.sub(r"[^A-Za-z0-9._-]+", "-", key).strip("-"))[:48]
    wt = fresh_worktree(ctx.settings, gl, repo, gl.default_branch(repo), branch, ctx.log)
    return wt, branch, ""


def _git(wt, *a):
    return subprocess.run(["git", "-C", wt, *a], capture_output=True, text=True).stdout


def _discard(wt):
    _git(wt, "add", "-A")
    _git(wt, "reset", "-q", "--hard", "HEAD")  # снимает и новые (staged) файлы


def work(ctx, key: str, step: dict, plan: dict, sid: str) -> tuple[dict, str]:
    """Ход 2 по шагу → правка → стиль → сборка → push+MR (live) | патч (dry). → (итог, sid)."""
    repo = step["repo"]
    title = step["title"] or step["action"][:60]
    with repo_lock(lockdir(ctx), repo):
        wt, branch, mr_ref = _checkout(ctx, key, repo)
        if not wt:
            return {**step, "status": "нет чекаута"}, sid
        data, sid = _turn(
            ctx,
            prompts.render(
                "task.implement",
                tools=prompts.tools_note(sid),
                key=key,
                repo=repo_dir(ctx, wt),
                branch=branch,
                title=title,
                action=step["action"],
                test=step["test"] or "(подбери сам)",
            ),
            sid=sid,
            agent=DEV,
            tag="implement",
        )
        if not data.get("done"):
            _discard(wt)
            reason = str(data.get("reason", "") or "кодер не отчитался")
            return {**step, "status": f"не сделан: {reason}"}, sid
        if not _git(wt, "status", "--porcelain").strip():
            return {**step, "status": "кодер отчитался, но файлы не изменены"}, sid
        summary = str(data.get("summary", "") or "")
        precommit_fix(wt, log=ctx.log)  # стиль репы — до сборки, не блокирует
        green = build_ok(ctx.settings, repo, wt, ctx.log, require=True)
        if ctx.dry_run:
            _git(wt, "add", "-A")
            dest = os.path.join(
                tracedir(ctx), f"oc-taskdiff-{ctx.run_id}-{repo.rsplit('/', 1)[-1]}.patch"
            )
            with open(dest, "w", encoding="utf-8") as f:
                f.write(_git(wt, "diff", "--cached"))
            _discard(wt)
            ctx.log.info(f"[dry] {repo}: правка → {dest}; сборка {'зелёная' if green else 'КРАСНАЯ'}")
            status = "dry: сборка зелёная" if green else "dry: сборка красная"
            return {**step, "status": status, "summary": summary}, sid
        if not green:
            _discard(wt)
            return {**step, "status": "сборка красная — не пушу"}, sid
        _git(wt, "add", "-A")
        _git(wt, "commit", "-q", "-m", f"{key}: {title}", "--no-verify")
        if not ctx.acting("push branch", f"{repo} ({key})"):
            return {**step, "status": "не запушено"}, sid
        gl = ctx.services.gitlab
        if not push_branch(wt, branch, ctx.log, remote=git_authurl(gl, repo)):
            return {**step, "status": "push не удался"}, sid
        if not mr_ref:
            body = f"{step['action']}\n\nТест: {step['test']}\n\n{plan['analysis'][:3000]}"
            mr_ref = gl.create_mr(
                repo, branch, gl.default_branch(repo), f"{key}: {title}", f"{body}\n\nЗадача: {key}"
            ) or ""
        if mr_ref:
            mark_seen(ctx, session_key(ticket=key), mr_ref, _git(wt, "rev-parse", "HEAD").strip())
        return {**step, "status": "запушено", "mr": mr_ref, "summary": summary}, sid


def jira_comment(plan: dict, results: list[dict]) -> str:
    """Ответ в тикет: текст модели + ссылки на MR, реально открытые/обновлённые в этом прогоне."""
    body = plan["jira_comment"]
    mrs = [f"- {r['mr']} — {r['title'] or r['action'][:60]}" for r in results if r.get("mr")]
    if mrs:
        body += "\n\nMR:\n" + "\n".join(mrs)
    return body.strip()


@registry.agent("task.run")
def task_one(ctx, ticket):
    """Тикет → анализ и план → правка по шагам → MR → ответ в тикет (под acting-гейтом)."""
    if isinstance(ticket, dict):
        key = ticket.get("key") or ticket.get("id")
        tk = ticket if "comments" in ticket else _ticket(ctx, key)
    else:
        key, tk = str(ticket), _ticket(ctx, str(ticket))
    skey = session_key(ticket=key)
    plan, sid = analyze_turn(ctx, tk, task_session(ctx, skey))
    ctx.log.info(
        f"task {key}: шагов {len(plan['steps'])}"
        + "".join(f"\n  - {s['repo']}: {s['title'] or s['action'][:80]}" for s in plan["steps"])
    )
    results = []
    for step in plan["steps"]:
        res, sid = work(ctx, key, step, plan, sid)
        results.append(res)
        ctx.log.info(f"task {key} / {step['repo']}: {res['status']}")
    if sid:
        if ctx.dry_run:  # сессию с откатанной правкой в ledger не пишем — только транскрипт
            ctx.services.opencode.dump_session(
                sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-task-{ctx.run_id}.md")
            )
            ctx.log.info(f"[dry] сессия {sid} (opencode -s {sid})")
        else:
            save_session(ctx, skey, sid, "task")
            ctx.ledger.set_state(f"task.{key}.plan", str(plan)[:4000])
    comment = jira_comment(plan, results)
    if comment:
        if ctx.dry_run:
            dest = os.path.join(tracedir(ctx), f"oc-taskjira-{ctx.run_id}.md")
            with open(dest, "w", encoding="utf-8") as f:
                f.write(comment + "\n")
            ctx.log.info(f"[dry] комментарий в {key} → {dest}:\n{comment}")
        if ctx.acting("comment jira", key):
            ctx.services.jira.add_comment(key, comment)
    if not ctx.dry_run:  # разобрано на этом состоянии тикета — до новых комментов/статуса не трогаем
        ctx.ledger.mark("task_seen", _seen_key(tk))
    return {
        "ticket": key,
        "steps": len(plan["steps"]),
        "opened": sum(1 for r in results if r.get("mr")),
        "needs": plan["needs"],
        "details": results,
    }


@registry.agent("task.report")
def report(ctx, results):
    results = [r for r in results if r]
    s = {k: sum(r.get(k, 0) for r in results) for k in ("steps", "opened")}
    ctx.log.info(f"task готово: тикетов={len(results)} шагов={s['steps']} MR={s['opened']}")
    return {"tickets": len(results), **s, "details": results}


task = registry.pipeline(
    "task",
    [
        Produce(lambda ctx: None),
        select_tickets,
        Filter(lambda t: t.get("targeted") or not t.get("seen")),
        Limit(lambda ctx: ctx.settings.get("task.max_per_run", 1)),
        ForEach(task_one, on_error="collect"),
        report,
    ],
)
