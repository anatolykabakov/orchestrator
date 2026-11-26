"""inbox/sessions — каталог моих сессий работы и выбор сессии для события чата (@qwen, упоминание).

Ответ из сессии нужной работы, а не с нуля: «что с !2830» → сессия !2830, где всё уже известно.
Выбор — от дешёвого к дорогому:
1. явная ссылка в сообщении (!N, URL MR, ADAS-N) — из каталога;
2. ссылка выше в треде;
3. привязка треда — сюда уже отвечали из сессии или из треда заводили тикет (mm.thread.<root>.session);
4. ход модели по каталогу (route) — по смыслу; строки каталога с подсказкой «о чём сейчас» (контекст задачи,
   пайплайн, последнее действие демона), иначе по одним заголовкам не угадать;
5. не нашлось — сессия треда.
Каталог собирает код: открытые MR (мои), тикеты в работе, треды @qwen за неделю.
"""

from __future__ import annotations

import json
import os
import re
import time

from orchestrator.services import units
from orchestrator.agents import prompts
from orchestrator.agents.taskctx import READER, parent_ticket, session_key, workspace

_MR_URL = re.compile(r"https?://[^\s)\]]+?/((?:[\w.-]+/)+[\w.-]+)/-/merge_requests/(\d+)")
_MR_FULL = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+)!(\d+)\b")
_MR_SHORT = re.compile(r"(?<![\w/.!-])([\w.-]+)?!(\d+)\b")
_TICKET = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")
_MR_KEYS = ("id", "project", "branch", "target", "title", "web_url", "mine", "sha")
THREAD_DAYS = 7
_PIPE = {
    "success": "CI зелёный",
    "failed": "CI упал",
    "running": "CI идёт",
    "pending": "CI ждёт",
    "manual": "CI ждёт ручного запуска",
    "canceled": "CI отменён",
}


def _thread_state(root: str) -> str:
    return f"mm.thread.{root}"


def remember_thread(ctx, root: str, text: str = "", session: str = "") -> None:
    """Тред @qwen: первая фраза (для каталога) и привязка к сессии (шаг 3 выбора)."""
    if ctx.dry_run or not root:
        return
    key = _thread_state(root)
    try:
        cur = json.loads(ctx.ledger.get_state(key, "") or "{}")
    except ValueError:
        cur = {}
    if text and not cur.get("topic"):
        cur["topic"] = " ".join(text.split())[:120]
    if session:
        cur["session"] = session
    cur["at"] = time.time()
    ctx.ledger.set_state(key, json.dumps(cur, ensure_ascii=False))


def thread_fork(ctx, root: str, *, of: str = "", sid: str = "") -> dict:
    """Форк сессии работы, в котором идёт беседа треда: {of: ключ сессии, sid}. С of/sid — запомнить."""
    key = _thread_state(root)
    try:
        cur = json.loads(ctx.ledger.get_state(key, "") or "{}")
    except ValueError:
        cur = {}
    if of and sid and not ctx.dry_run:
        cur["fork"] = {"of": of, "sid": sid}
        ctx.ledger.set_state(key, json.dumps(cur, ensure_ascii=False))
    return cur.get("fork") or {}


def bound(ctx, root: str) -> str:
    try:
        return json.loads(ctx.ledger.get_state(_thread_state(root), "") or "{}").get("session", "")
    except ValueError:
        return ""


def _last_actions(ctx, targets: set[str]) -> dict[str, str]:
    """Последнее действие демона по MR/тикету за неделю — из audit (подсказка «о чём сейчас»)."""
    out: dict[str, str] = {}
    try:
        rows = ctx.ledger._q(
            "SELECT target, action, detail FROM audit WHERE at > ? ORDER BY at DESC LIMIT 3000",
            (time.time() - THREAD_DAYS * 86400,),
        )
    except Exception:  # noqa: BLE001
        return out
    for target, action, detail in rows:
        if target in targets and target not in out and not str(action).startswith(("mm.", "chat.", "notify")):
            out[target] = f"{action}: {' '.join(str(detail or '').split())[:60]}".rstrip(": ")
    return out


GITLAB_DOWN = "_gitlab_down"  # ключ каталога: GitLab не ответил, список моих MR пуст не по правде


class GitlabDown(RuntimeError):
    """GitLab не ответил (корп-сеть лежит): разбор откладывается до её возврата, это не попытка."""


def catalog(ctx) -> tuple[str, dict]:
    """→ (строки для модели, {ключ: {"mr", "ticket", "thread"}}). Ключи: mr:<id>, task:<KEY>, thread:<root>."""
    index: dict[str, dict] = {}
    gl, jira = ctx.services.gitlab, ctx.services.jira
    try:
        mrs = [
            m for m in (gl.open_mrs() if gl is not None and hasattr(gl, "open_mrs") else []) if m.get("mine") is True
        ]
    except Exception:  # noqa: BLE001
        mrs = []
        # без списка моих MR решение по упоминанию строится на старых копиях реп (20.11: ревью Даниила по шести MR
        # разобрано с выдуманной веткой и кейсами) — пусть адаптер отложит, а не решает вслепую
        index[GITLAB_DOWN] = {}
    try:
        tickets = (
            jira.search("assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC", limit=30)
            if jira is not None and hasattr(jira, "search")
            else []
        )
    except Exception:  # noqa: BLE001
        tickets = []
    last = _last_actions(ctx, {m["id"] for m in mrs} | {t.get("key") or t.get("id") or "" for t in tickets})
    lines = []
    for m in mrs:
        t = parent_ticket(m)
        index[f"mr:{m['id']}"] = {"mr": {k: m[k] for k in _MR_KEYS if k in m}, "ticket": t, "thread": ""}
        hint = [
            x
            for x in (
                _PIPE.get((m.get("pipeline") or {}).get("status", ""), ""),
                f"тикет {t}" if t else "",
                units.hint(ctx.ledger, units.unit(m)) if not t else "",
                last.get(m["id"], ""),
            )
            if x
        ]
        lines.append(
            f"- mr:{m['id']} — {m.get('title', '')[:80]} (ветка {m.get('branch', '')})"
            + (f"; {'; '.join(hint)}" if hint else "")
        )
    for r in tickets:
        key = r.get("key") or r.get("id") or ""
        if not key or f"task:{key}" in index:
            continue
        index[f"task:{key}"] = {"mr": None, "ticket": key, "thread": ""}
        hint = [
            x
            for x in (
                f"[{r.get('status', '')}]" if r.get("status") else "",
                units.hint(ctx.ledger, key),
                last.get(key, ""),
            )
            if x
        ]
        lines.append(
            f"- task:{key} — {str(r.get('summary') or r.get('title') or '')[:80]}"
            + (f"; {'; '.join(hint)}" if hint else "")
        )
    since = time.time() - THREAD_DAYS * 86400
    for skey, val in ctx.ledger.states("mm.thread.").items():
        try:
            d = json.loads(val or "{}")
        except ValueError:
            continue
        if d.get("at", 0) < since or not d.get("topic"):
            continue
        root = skey[len("mm.thread.") :]
        index[f"thread:{root}"] = {"mr": None, "ticket": "", "thread": root}
        lines.append(
            f"- thread:{root} — тред @qwen: «{d['topic']}»"
            + (f" (привязан к {d['session']})" if d.get("session") else "")
        )
    return "\n".join(lines) or "(сессий нет)", index


def match(index: dict, text: str) -> str:
    """Явная ссылка в тексте → ключ каталога; '' — нет или ссылки на РАЗНЫЕ работы (список, сравнение — решит
    ход по смыслу). MR: URL / group/proj!N / proj!N / !N (если однозначно); тикет → task: или MR тикета."""
    text = text or ""
    found: list[str] = []
    for rx in (_MR_URL, _MR_FULL):
        found += [f"mr:{p}!{n}" for p, n in rx.findall(text) if f"mr:{p}!{n}" in index]
    for short, iid in _MR_SHORT.findall(text):
        hits = [
            k
            for k in index
            if k.startswith("mr:")
            and k.endswith(f"!{iid}")
            and (not short or k[3:].rsplit("!", 1)[0].rsplit("/", 1)[-1] == short)
        ]
        if len(hits) == 1:
            found.append(hits[0])
    for t in _TICKET.findall(text):
        hits = [f"task:{t}"] if f"task:{t}" in index else [k for k, v in index.items() if v.get("ticket") == t][:1]
        found += hits
    units = {index[k].get("ticket") or k for k in found}  # MR тикета и сам тикет — одна работа
    if len(units) != 1:
        return ""
    return next((k for k in found if k.startswith("task:")), found[0])


def resolve(ctx, msg: dict, posts: list[dict], index: dict, bind: bool = True) -> str:
    """Шаги 1–3 без модели: ссылка в сообщении → выше в треде (новые первыми) → привязка треда (bind=False —
    без неё: привязку решает ход модели как подсказку, inbox/mm._target)."""
    key = match(index, msg.get("text", ""))
    if key:
        return key
    from orchestrator.services.disclosure import is_ai

    # реплики ассистента (сводки, списки задач) — не про то, о чём тред: в них ссылки на всё подряд
    for p in reversed([p for p in posts if p.get("post_id") != msg.get("post_id") and not is_ai(p.get("text", ""))]):
        key = match(index, p.get("text", ""))
        if key:
            return key
    if not bind:
        return ""
    b = bound(ctx, msg.get("root_id") or msg.get("post_id", ""))
    return b if b in index else ""


def route(ctx, eng, *, who: str, thread: str, query: str, cat: str, owner: bool, bound_to: str = "") -> dict:
    """Шаг 4: ход модели по каталогу → {"session": ключ|'', "help": bool, "why"}. Для меня (owner) help — всегда."""
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    prompt = (
        prompts.render(
            "chat.route_owner",
            thread=thread,
            query=query,
            sessions=cat,
            bound=prompts.render("chat.route_bound", key=bound_to) if bound_to else "",
        )
        if owner
        else prompts.render("chat.mention_route", who=who, thread=thread, query=query, sessions=cat)
    )
    data, _ = eng.run_json(
        prompt, cwd=workspace(ctx), agent=READER, stream_path=os.path.join(tracedir, f"oc-route-{ctx.run_id}.jsonl")
    )
    if not isinstance(data, dict) or (not owner and "help" not in data):
        raise RuntimeError("выбор сессии не разобран (JSON)")
    if owner:
        data["help"] = True
    return data


def target(index: dict, key: str, msg: dict) -> dict:
    """Ключ каталога → {"key", "skey" (ключ сессии в ledger), "mr", "ticket", "label"}; пусто — сессия треда."""
    t = index.get(key) or {}
    mr, ticket, thread = t.get("mr"), t.get("ticket", ""), t.get("thread", "")
    if mr or ticket:
        skey = session_key(mr=mr, ticket=ticket)
        label = mr["id"].rsplit("/", 1)[-1] if mr else ticket
    else:
        root = thread or msg.get("thread") or msg.get("root_id") or msg.get("post_id", "")
        skey, label, key = f"opencode.session.thread-{root}", "", key if thread else ""
    return {"key": key if key in index else "", "skey": skey, "mr": mr, "ticket": ticket, "label": label}
