"""task — задача из Jira → план → решение по плану → ответ в тикет (и MR, если это правка).

Два хода ОДНОЙ сессии задачи (ledger opencode.session.<тикет>; дальше по ней же идут ревью и CI):
1. ПЛАН (orc-reader: read/grep, git на чтение, MCP gitlab/jira/bags, рунбуки) — вся подготовка:
   type (analysis/bugfix/feature), deliverable, context (опорные факты, проверенные по источнику:
   сборки бэгов, версии, окна, path:line), steps [{do, done_when, repo/title/test для правки}], needs.
   Граница: «что, где и с чем сравнивать» — здесь; метрики и выводы — во втором ходе.
   Начать нельзя — steps пустой, jira_comment о том, чего не хватает.
2. РЕШЕНИЕ по плану:
   - analysis → solve (orc-reader): {steps: [{n, result, evidence}], verdict, jira_comment}. Шаги без
     result/evidence — реплика «доделай» той же сессией (task.max_nudges, по умолчанию 1); не закрылось —
     в ответ строкой «Не сделано».
   - bugfix/feature → implement (orc-dev) — ОДИН ход на все шаги с репой: чекауты готовы до хода →
     {addressed, skipped, jira_comment}; приземление — по каждой репе отдельно.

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
import time
from contextlib import ExitStack

from ..core import Filter, ForEach, Limit, Produce, registry
from ..services import units
from ..services.disclosure import role_of
from orchestrator.services.vcs.repo import (
    discard,
    dry_patch,
    land_check,
    last_build_log,
    last_build_log_path,
    save_patch,
    stage_all,
)
from ..services import ensure_repo, fresh_worktree, identity, repo_lock
from . import prompts, work

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # корень оркестратора (config/…)
from .taskctx import (
    handoff_note,
    DEV,
    READER,
    engine,
    lockdir,
    repo_dir,
    repo_dir_for,
    resumed,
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
        return {"key": key, "_unread": f"{type(e).__name__}: {e}"[:160]}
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


def _task_sig(tk: dict) -> str:
    """Что задаёт задачу: заголовок, описание и комментарии людей (подписанные ответы ассистента — нет, автор не важен:
    бот пишет от имени исполнителя). Не изменилось — прошлый план годится для продолжения."""
    human = [c.get("body") or "" for c in tk.get("comments") or [] if not role_of(c.get("body") or "")]
    raw = "\x1f".join([tk.get("summary", "") or "", tk.get("description", "") or "", *human])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


_PATCH = re.compile(r"патч правки: (\S+\.patch)")


def _landed(r: dict) -> bool:
    return bool(r.get("mr")) or str(r.get("status", "")).startswith("запушено")


def continuation(ctx, key: str, sig: str, change: bool = False) -> dict | None:
    """Продолжение без нового плана: прошлый план задачи с незапушенными шагами, задача с тех пор не менялась
    (_task_sig), просьба не меняет задачу (чат: «change»). → план только из незапушенных шагов: у шага — итог
    прошлого прогона (last) и сохранённый патч правки, если был; иначе None — планировать заново.
    26.11 ADAS-55566: «я инициализировал репу, пробуй» и «продолжи» — два новых плана по 3–4 мин на одну и ту же
    задачу; третий план вывел ровно «примени сохранённый патч»."""
    prev = units.get(ctx.ledger, key, "plan") or {}
    results = prev.get("results") or []
    steps = prev.get("steps") or []
    if change or prev.get("sig") != sig or prev.get("type") == "analysis" or len(results) != len(steps):
        return None
    pending = []
    for i, (st, r) in enumerate(zip(steps, results)):
        if st.get("repo") and not _landed(r):
            last = str(r.get("status") or "")
            m = _PATCH.search(last)
            patch = m.group(1) if m and os.path.exists(m.group(1)) else ""
            pending.append({**st, "i": i, "last": last, "patch": patch, "summary": r.get("summary", "")})
    if not pending:
        return None
    return {**prev, "steps": pending, "continued": True}


def _remember_plan(ctx, key: str, plan: dict, results: list[dict], sig: str) -> None:
    """План задачи и итог каждого шага (статус с патчем правки, MR) — для продолжения (continuation). Продолжение
    обновляет итог только своих шагов (i — место шага в полном плане)."""
    slim = [{k: r.get(k) for k in ("repo", "status", "mr", "summary") if r.get(k)} for r in results]
    if plan.get("continued"):
        prev = units.get(ctx.ledger, key, "plan") or {}
        full = list(prev.get("results") or [])
        for r, row in zip(results, slim):
            if isinstance(r.get("i"), int) and r["i"] < len(full):
                full[r["i"]] = row
        units.put(ctx.ledger, key, "plan", {**prev, "results": full, "sig": sig})
        return
    keep = {k: plan[k] for k in ("type", "deliverable", "context", "steps", "needs", "verdict") if k in plan}
    units.put(ctx.ledger, key, "plan", {**keep, "results": slim if len(slim) == len(plan["steps"]) else [], "sig": sig})


def still_blocked(ctx, step: dict) -> str:
    """Блокер прошлого прогона, который проверяется без модели и всё ещё на месте → причина; снят / не проверяется → ''."""
    from orchestrator.services.vcs.repo import build_configured

    if "нет verify" in step.get("last", "") and not build_configured(ctx.settings, step["repo"], _plan_path(ctx, step["repo"])):
        return f"всё ещё нет verify для {step['repo']} (config/verify) — не правлю"
    return ""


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


_BLOCK_HEAD = re.compile(r"^#{1,3} \S.*$", re.M)


def _dedupe_blocks(body: str, seen: str) -> str:
    """Блоки «# Заголовок … до следующего # того же уровня», уже целиком есть в `seen` (описание задачи), — ссылкой.
    21.11 ADAS-55323: паспорт ноды (~2 тыс. знаков) шёл в промпт дважды — в описании и в запросе-комментарии."""
    heads = [m for m in _BLOCK_HEAD.finditer(body) if m.group(0).startswith("# ")]
    if not heads or not seen:
        return body
    out, pos = [], 0
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(body)
        block = body[m.start() : end]
        norm = " ".join(block.split())
        if len(norm) >= 300 and norm[:300] in " ".join(seen.split()):
            out.append(body[pos : m.start()] + f"({m.group(0).lstrip('# ').strip()} — см. описание задачи выше)\n")
            pos = end
    out.append(body[pos:])
    return "".join(out)


_SHA = re.compile(r"@\s*[0-9a-f]{7,40}\b|\b[0-9a-f]{9,40}\b")


def _title_key(head: str) -> str:
    return _SHA.sub("", head.lstrip("# ")).strip().lower()


def _stale_blocks(bodies: list[str]) -> list[str]:
    """Один и тот же блок («# Паспорт ноды … @ <sha>») в нескольких комментариях — оставить последний, ранние —
    ссылкой. 22.11 (ревью сессий ADAS-55324): паспорт дважды с разными sha — модель сверяла, какой верный."""
    last: dict[str, int] = {}
    for i, b in enumerate(bodies):
        for m in _BLOCK_HEAD.finditer(b):
            if m.group(0).startswith("# "):
                last[_title_key(m.group(0))] = i
    out = []
    for i, b in enumerate(bodies):
        heads = [m for m in _BLOCK_HEAD.finditer(b) if m.group(0).startswith("# ")]
        res, pos = [], 0
        for j, m in enumerate(heads):
            end = heads[j + 1].start() if j + 1 < len(heads) else len(b)
            if last.get(_title_key(m.group(0)), i) > i:
                res.append(b[pos : m.start()] + f"({m.group(0).lstrip('# ').strip()} — устарел, новее ниже)\n")
                pos = end
        res.append(b[pos:])
        out.append("".join(res))
    return out


def _comments(tk: dict, limit: int = 15) -> str:
    out = []
    desc = tk.get("description") or ""
    cs = (tk.get("comments") or [])[-limit:]
    bodies = _stale_blocks([re.sub(r"\n{3,}", "\n\n", (c.get("body") or "").strip()) for c in cs])
    for c, body in zip(cs, bodies):
        body = _dedupe_blocks(body, desc)
        out.append(f"--- {c.get('author', '?')}:\n{body[:6000]}")
    return "\n\n".join(out) or "(нет)"


def _turn(ctx, prompt, *, sid, agent, tag, eng):
    """Ход в сессии задачи (agents/work.turn); неразобранный ответ — {}."""
    data, new = work.turn(ctx, eng, prompt, sid, agent, tag)
    if not data and new:
        # ход оборвался без итогового JSON (ADAS-52487: 47 мин, 115 вызовов, затем модель выдала битые
        # аргументы инструмента → 400 provider.invalid-request, ход прерван) — собранное уже в сессии:
        # один короткий ход «выдай итог сейчас», без новых поисков, вместо потери всей работы
        ctx.log.info(f"{tag}: ход без итога — прошу итог по собранному в той же сессии")
        data, new = work.turn(ctx, eng, prompts.text("task.finish_now"), new, agent, f"{tag}-finish")
    return data or {}, new or sid


def _runbook_index(ctx) -> str:
    """Список рунбуков реп с путями от cwd сессии — модель читает нужный сама. Текстом в промпт их
    не вставляем: репа задачи заранее неизвестна, чужие рунбуки — шум (6 КБ LMB в каждой задаче)."""
    ws = workspace(ctx)
    seen, items = set(), []
    for project, rel in (ctx.settings.get("runbooks", {}) or {}).items():
        if "/" not in project:
            continue  # короткие алиасы (local_map_builder: …) — дубли
        path = os.path.realpath(rel if os.path.isabs(rel) else os.path.join(_ROOT, rel))
        if path in seen or not os.path.exists(path):
            continue
        seen.add(path)
        skill = os.path.basename(os.path.dirname(path)) if path.endswith("/SKILL.md") else ""
        items.append(f"- {project}: скилл `{skill}`" if skill else f"- {project}: {os.path.relpath(path, ws)}")
    return prompts.render("task.runbooks", items="\n".join(items)) + "\n\n" if items else ""


_BAG = re.compile(r"BAG_\d{4}(?:_\d\d){5}")


def _prefetch_bags(ctx, tk: dict) -> list[str]:
    """Бэги из тикета — индекс tar + meta параллельно ДО хода модели (первое обращение к бэгу ~10 мин:
    обход индекса 3-ГБ архива; модель иначе ждёт их по одному)."""
    text = " ".join(
        [
            tk.get("summary", ""),
            tk.get("description", "") or "",
            *[(c.get("body") or "") for c in tk.get("comments") or []],
        ]
    )
    bags = sorted(set(_BAG.findall(text)))
    if not bags or not ctx.settings.get("task.prefetch_bags", True):
        return []
    try:
        from concurrent.futures import ThreadPoolExecutor

        from orchestrator.services.bags.read import env_root
        from ..services.bags import BagStore
    except Exception:  # noqa: BLE001 — нет зависимостей бэгов — модель сделает сама
        return []
    store = BagStore(env_root())

    def one(b):
        try:
            store.fetch(b, [])
            return b
        except Exception as e:  # noqa: BLE001
            ctx.log.info(f"prefetch {b}: {type(e).__name__}: {str(e)[:120]}")
            return ""

    with ThreadPoolExecutor(max_workers=min(4, len(bags))) as ex:
        done = [b for b in ex.map(one, bags) if b]
    ctx.log.info(f"task {tk.get('key', '')}: бэги проиндексированы заранее: {', '.join(done) or '—'}")
    return done


def _bag_passports(ctx, bags: list[str]) -> str:
    """Паспорта бэгов задачи (сборка по meta с доказательствами + пины пакетов из conan.lock коммита) — фактом
    в план: подпись версии в тикете бывает неверной (ADAS-54813: «2.6.5» оказался 2.7.0-rc.2, у бэга AW мета —
    от следующей прошивки). Кэш — в каталоге бэга (services/bags.passport)."""
    if not bags:
        return ""
    try:
        from orchestrator.services.bags.read import env_root
        from ..services.bags import BagStore, passport
    except Exception:  # noqa: BLE001
        return ""
    store, repo, out = (
        BagStore(env_root()),
        os.path.expanduser(
            (ctx.settings.get("checkouts", {}) or {}).get("adas/mw/adcu/adcu_soc_sw", "~/atom/adcu_soc_sw")
        ),
        [],
    )
    for b in bags[: int(ctx.settings.get("task.max_passports", 8))]:
        try:
            out.append(passport(store, b, repo))
        except Exception as e:  # noqa: BLE001
            ctx.log.info(f"паспорт {b}: {type(e).__name__}: {str(e)[:120]}")
    return compact_passports(out)


# В промпт — только то, на чём стоит план: сборка, пины пакетов, режим DA; одинаковые сборки — одной записью.
# 25.11 (ревью сессий ADAS-55322): четыре полных паспорта (снимки versions_adas, топики, все ноды) — 5,6 тыс.
# знаков, 23% промпта плана; доказательства целиком — инструментом bag_build по бэгу.
_PASSPORT_KEEP = ("СБОРКА", "пакеты", "режим DA", "ближайший тег")


def compact_passports(texts: list[str]) -> str:
    groups: dict[str, list] = {}
    for t in texts:
        lines = t.strip().splitlines()
        if not lines:
            continue
        bag = lines[0].split(":", 1)[0].strip()
        keep = [ln for ln in lines[1:] if ln.startswith(_PASSPORT_KEEP)]
        key = "\n".join(keep)
        groups.setdefault(key, []).append(bag)
    out = []
    for keep, bags in groups.items():
        out.append(f"{', '.join(bags)}:\n" + ("\n".join("  " + ln for ln in keep.splitlines()) or "  (сборка не определена)"))
    if out:
        out.append("Доказательства (снимки versions_adas, топики, ноды) — bag_build по бэгу, если сборка под сомнением.")
    return "\n".join(out)


def _ctx_text(context) -> str:
    """context плана (dict фактов или текст) → строки «- факт: значение»."""
    if isinstance(context, dict):
        return "\n".join(f"- {k}: {v}" for k, v in context.items())
    return str(context or "").strip()


def _where(ctx, project: str) -> str:
    """« (ветка X @ sha)» чекаута — факт на старт хода плана, чтобы модель не выясняла его git'ом."""
    path = _plan_path(ctx, project)
    try:
        out = subprocess.run(
            ["git", "-C", path, "log", "-1", "--format=%h %D"], capture_output=True, text=True, timeout=10
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    if not out:
        return ""
    sha, _, refs = out.partition(" ")
    br = next((r.split(" -> ")[-1] for r in refs.split(", ") if r.startswith("HEAD")), "") or "detached"
    return f" (ветка {br.removeprefix('HEAD -> ')} @ {sha})"


def _plan_path(ctx, project: str) -> str:
    """Чекаут репы для плана: клон демона `.orc/<репа>`, если есть, иначе ручной. 22.11 (ревью сессий lmb!151):
    план показывал ручные ~/atom/<репа> — а instructions.md говорит, что ручные копии не этот MR."""
    from orchestrator.services.vcs.repo import checkout_path, daemon_path

    d = daemon_path(ctx.settings, project)
    return d if os.path.isdir(os.path.join(d, ".git")) else checkout_path(ctx.settings, project)


def plan_turn(ctx, tk: dict, sid: str, eng) -> tuple[dict, str]:
    """Ход 1 (orc-reader): подготовка — тип, опорные факты, шаги с done_when.
    → ({type, deliverable, context, analysis, steps, needs, jira_comment}, sid)."""
    checkouts = ctx.settings.get("checkouts", {}) or {}
    repos = "\n".join(f"- {p} → {repo_dir(ctx, _plan_path(ctx, p))}/{_where(ctx, p)}" for p in checkouts)
    # блок про проезды — только задачам с бэгами (имя бэга или слово «бэг/проезд» в тикете): задаче про код
    # он лишний шум для локальной модели
    txt = " ".join(
        [
            tk.get("summary", ""),
            tk.get("description", "") or "",
            *[(c.get("body") or "") for c in tk.get("comments") or []],
        ]
    )
    bagged = bool(_BAG.search(txt) or re.search(r"(?i)\bbag|бэг|проезд", txt))
    data, sid = _turn(
        ctx,
        prompts.render(
            "task.plan",
            tools=(handoff_note(ctx, session_key(ticket=tk['key'])) if not sid else "")
            + prompts.tools_note(resumed(eng, sid)),
            runbook=_runbook_index(ctx),
            key=tk["key"],
            status=tk.get("status", "?"),
            summary=tk.get("summary", ""),
            description=(tk.get("description") or "(пусто)").strip(),
            comments=_comments(tk),
            ws=workspace(ctx),
            repos=repos or "- (см. каталоги cwd)",
            bags=(prompts.text("task.plan_bags") if bagged else "")
            + (prompts.render("task.plan_passports", passports=tk["bag_passports"]) if tk.get("bag_passports") else ""),
            bags_facts=prompts.text("task.plan_bags_facts") + "\n" if bagged else "",
            open_mrs=open_mrs_block(ctx, tk["key"], txt),
        ),
        sid=sid,
        agent=READER,
        tag="plan",
        eng=eng,
    )
    if not isinstance(data, dict) or not (
        data.get("steps") or data.get("jira_comment") or data.get("needs") or data.get("deliverable")
    ):
        # пустой ответ хода (таймаут, сбой, неразобранный JSON) — не «шагов нет»: раньше в тред уходило «итог в
        # комментарии тикета», а комментария не было (ADAS-52487). Ошибка → очередь work повторит / ❗ к тебе
        raise RuntimeError(f"{tk['key']}: план не получился — ответ модели пуст или не разобран")
    steps = []
    for s in data.get("steps") or []:
        if not isinstance(s, dict):
            continue
        base = {k: str(s.get(k, "") or "").strip() for k in ("repo", "title", "test", "done_when", "base")}
        base["new_mr"] = str(s.get("new_mr", "")).lower() in ("true", "1", "yes", "да")
        items = (
            [str(x).strip() for x in (s.get("items") or []) if str(x).strip()]
            if isinstance(s.get("items"), list)
            else []
        )
        # шаг правки = репа с подпунктами items: внутри — по шагу на подпункт (по ним отчитывается кодер);
        # do/action — шаг анализа или старая схема (do — новое имя, action — старое)
        for action in items or [str(s.get("do") or s.get("action") or "").strip()]:
            if action:
                steps.append({**base, "action": action, "n": len(steps) + 1})
    context = _ctx_text(data.get("context")) or str(data.get("analysis", "") or "").strip()
    kind = str(data.get("type", "") or "").strip().lower()
    if kind not in ("analysis", "bugfix", "feature"):  # не сказал — по шагам: есть репа → правка
        kind = "bugfix" if any(s["repo"] for s in steps) else "analysis"
    plan = {
        "type": kind,
        "deliverable": str(data.get("deliverable", "") or "").strip(),
        "context": context,
        "analysis": context,  # тело MR (_land)
        "steps": steps,
        "needs": str(data.get("needs", "") or "").strip(),
        "jira_comment": str(data.get("jira_comment", "") or "").strip(),
        "verdict": "",
    }
    return plan, sid


def _unclosed(steps: list[dict], got: dict) -> list[int]:
    """Номера шагов без result или evidence (или «не сделано» без причины)."""
    out = []
    for s in steps:
        r = got.get(s["n"]) or {}
        if not r.get("result") or not r.get("evidence"):
            out.append(s["n"])
    return out


def _solve_parse(data: dict) -> dict:
    got = {}
    for it in data.get("steps") or []:
        try:
            n = int(str(it.get("n", "")).lstrip("#"))
        except (ValueError, AttributeError):
            continue
        got[n] = {k: str(it.get(k, "") or "").strip() for k in ("result", "evidence")}
    return got


def solve_turn(ctx, key: str, plan: dict, sid: str, eng) -> tuple[list[dict], str]:
    """Ход 2 для analysis (orc-reader, та же сессия): шаги плана → результаты, вердикт, ответ в тикет.
    Незакрытые шаги — до task.max_nudges реплик «доделай» той же сессией; не закрылось — в ответ честно."""
    steps = plan["steps"]
    lines = "\n".join(
        f"#{s['n']} {s['action']}" + (f" — готово, когда: {s['done_when']}" if s["done_when"] else "") for s in steps
    )
    data, sid = _turn(
        ctx,
        prompts.render(
            "task.solve",
            tools=prompts.tools_note(resumed(eng, sid)),
            key=key,
            context=plan["context"] or "(см. первый ход)",
            steps=lines,
        ),
        sid=sid,
        agent=READER,
        tag="solve",
        eng=eng,
    )
    got = _solve_parse(data)
    for i in range(int(ctx.settings.get("task.max_nudges", 1))):
        missing = _unclosed(steps, got)
        if not missing:
            break
        why = "; ".join(
            f"#{n}: {'нет evidence' if (got.get(n) or {}).get('result') else 'нет результата'}" for n in missing
        )
        ctx.log.info(f"task {key}: шаги {missing} не закрыты — доводка ({i + 1})")
        more, sid = _turn(
            ctx,
            prompts.render("task.nudge", missing=", ".join(f"#{n}" for n in missing), why=why),
            sid=sid,
            agent=READER,
            tag=f"nudge{i + 1}",
            eng=eng,
        )
        if more:
            got.update({n: r for n, r in _solve_parse(more).items() if r.get("result")})
            data = {**data, **{k: v for k, v in more.items() if k in ("verdict", "jira_comment") and v}}
    plan["verdict"] = str(data.get("verdict", "") or "").strip()
    comment = str(data.get("jira_comment", "") or "").strip()
    missing = _unclosed(steps, got)
    if missing and comment:
        comment += "\n\nНе сделано: " + "; ".join(
            f"шаг {n} — {next(s['action'] for s in steps if s['n'] == n)}" for n in missing
        )
    plan["jira_comment"] = comment
    results = [
        {
            "repo": "",
            "title": s["action"][:60],
            "action": s["action"],
            "test": "",
            "status": "сделано" if s["n"] not in missing else "не закрыт",
            **(got.get(s["n"]) or {}),
        }
        for s in steps
    ]
    return results, sid


def stack_base(ctx, repo: str, steps: list[dict]) -> dict:
    """База цепочки для репы: шаг плана с base="group/proj!N" — мой открытый MR той же репы → {id, branch, web_url};
    иначе {} (ветка от дефолтной, как раньше). Задачи одной цепочки (ADAS-54815…18) — веткой поверх ветки."""
    ref = next((st.get("base") for st in steps if st.get("repo") == repo and st.get("base")), "")
    if not ref:
        return {}
    gl = ctx.services.gitlab
    try:
        m = gl.get_mr(ref) if hasattr(gl, "get_mr") else None
    except Exception:  # noqa: BLE001
        m = None
    if not m or m.get("project") != repo or not m.get("mine", True) or m.get("state", "opened") != "opened":
        ctx.log.info(f"{repo}: база {ref} не годится (не открыт / не мой / другая репа) — ветка от дефолтной")
        return {}
    return {"id": m["id"], "branch": m.get("branch", ""), "web_url": m.get("web_url", "")}


def _checkout(ctx, key: str, repo: str, base_branch: str = "", new_mr: str = ""):
    """Ветка шага: MR задачи в репе → его ветка; иначе новая orc/<тикет> от base_branch (цепочка поверх открытого
    MR) или от дефолтной. new_mr (заголовок) — просят отдельный MR: новая ветка от дефолтной, открытый MR задачи
    не трогаем. MR задачи на ручной паузе — не правим: → (None, "", "hold:<id>"). → (wt, branch, mr_ref)."""
    from .inbox import hold as holds

    gl = ctx.services.gitlab
    # только МОЙ открытый MR задачи: MR коллеги с тем же ключом — не наша ветка, правка туда не идёт
    # (docs/safety.md; ревью кода, H5) — тогда своя ветка orc/<тикет>
    existing = [
        m
        for m in (gl.mrs_for_ticket(key, repo) if hasattr(gl, "mrs_for_ticket") else [])
        if m.get("mine", True) and m.get("state", "opened") == "opened"
    ]
    if existing and not new_mr:
        # 23.11 appware!376: «отдельный MR» ушёл коммитом в открытый MR задачи, стоявший на ручной паузе
        if holds.get(ctx, existing[0]["id"]):
            return None, "", f"hold:{existing[0]['id']}"
        branch = existing[0]["branch"]
        return ensure_repo(ctx.settings, gl, repo, branch, ctx.log), branch, existing[0]["id"]
    tail = ("-" + re.sub(r"[^a-z0-9]+", "-", new_mr.lower()).strip("-")[:24]) if new_mr else ""
    branch = ("orc/" + re.sub(r"[^A-Za-z0-9._-]+", "-", key).strip("-") + tail)[:64].rstrip("-")
    if new_mr:
        base_branch = ""  # отдельный MR — от дефолтной ветки, не поверх открытого MR задачи
    wt = fresh_worktree(ctx.settings, gl, repo, base_branch or gl.default_branch(repo), branch, ctx.log)
    return wt, branch, ""


def _git(wt, *a):
    return subprocess.run(["git", "-C", wt, *a], capture_output=True, text=True).stdout


def _discard(wt):
    discard(wt, "HEAD")


def _pick(data: dict, key: str, field: str) -> dict[int, str]:
    out = {}
    for it in data.get(key) or []:
        try:
            out[int(str(it.get("n", "")).lstrip("#"))] = str(it.get(field, "") or "").strip()
        except (ValueError, AttributeError):
            continue
    return out


def _apply_saved(steps: list[dict], co: dict) -> dict[str, str]:
    """Продолжение: сохранённый патч правки прошлого прогона (шаги репы с одним патчем) — на чистый чекаут, без модели.
    → {репа: патч} для легших; не лёг — чекаут как был, шаг уйдёт модели с подсказкой."""
    applied = {}
    for repo in {st["repo"] for st in steps}:
        patches = {st.get("patch") for st in steps if st["repo"] == repo}
        wt = co[repo][0]
        if len(patches) != 1 or not next(iter(patches)) or not wt or _git(wt, "status", "--porcelain").strip():
            continue
        patch = next(iter(patches))
        r = subprocess.run(["git", "-C", wt, "apply", "--index", patch], capture_output=True, text=True)
        if r.returncode == 0:
            applied[repo] = patch
        else:
            _discard(wt)
    return applied


def implement(ctx, key: str, plan: dict, sid: str, eng) -> tuple[list[dict], str]:
    """Ход 2 — ОДИН на все шаги (как фикс в gitlab_comments): чекауты всех реп до хода, правка, затем
    по каждой репе отдельно стиль → сборка → push+MR (live) | патч (dry). → (итог по шагам, sid)."""
    steps = plan["steps"]
    repos = sorted({s["repo"] for s in steps})  # сортировка — один порядок локов у всех процессов
    results = [dict(s) for s in steps]
    with ExitStack() as stack:
        for repo in repos:
            stack.enter_context(repo_lock(lockdir(ctx), repo))
        bases = {repo: stack_base(ctx, repo, steps) for repo in repos}
        co = {
            repo: _checkout(
                ctx, key, repo, bases[repo].get("branch", ""),
                next((s.get("title") or "new" for s in steps if s["repo"] == repo and s.get("new_mr")), ""),
            )
            for repo in repos
        }
        labels = step_labels(steps)
        applied = _apply_saved(steps, co)  # продолжение: правка прошлого прогона — без модели
        lines = []
        for n, st in enumerate(steps, 1):
            wt, branch, ref = co[st["repo"]]
            if not wt:
                results[n - 1]["status"] = (
                    f"MR {ref[5:].rsplit('/', 1)[-1]} на паузе — не правлю (сними паузу или попроси отдельный MR)"
                    if ref.startswith("hold:")
                    else "нет чекаута"
                )
                continue
            if st["repo"] in applied:
                continue
            hint = f" (правка прошлого хода — в патче {st['patch']}: он не лёг, перенеси её)" if st.get("patch") else ""
            lines.append(
                f"#{n} ({labels[n]}) [{repo_dir(ctx, wt)}/, ветка {branch}] {st['action']}{hint}"
                f" | Тест: {st['test'] or '(подбери сам)'}"
            )
        if not lines and not applied:
            return results, sid
        clash = overlaps(ctx, key, steps, bases)
        if clash:
            lines += [
                "",
                "ПЕРЕСЕЧЕНИЕ С МОИМИ ОТКРЫТЫМИ MR (эти файлы уже меняет другой невлитый MR — не делай его работу "
                "заново и не перетирай: нужное там уже есть — используй/дополни по нему; спорное — в skipped с "
                "причиной «пересекается с !N»):",
                *clash,
            ]
            ctx.report(
                key,
                "пересечение плана с моими открытыми MR: " + "; ".join(c.lstrip("- ") for c in clash),
                once=f"task-overlap:{key}:{'|'.join(clash)}",
            )
        data: dict = {}
        if lines:
            data, sid = _turn(
                ctx,
                prompts.render(
                    "task.implement",
                    tools=prompts.tools_note(resumed(eng, sid)),
                    key=key,
                    steps="\n".join(lines),
                    # 22.11 (ревью сессий): ход правки заново исследовал то, что план уже нашёл (история могла уйти
                    # в ротацию/сжатие) — опорные факты плана (файлы, строки) — прямо в задание
                    context=prompts.block(
                        "ОПОРНЫЕ ФАКТЫ ПЛАНА (файлы и строки уже найдены — целиком не перечитывай):\n"
                        + str(plan.get("context") or "")[:6000]
                    )
                    if plan.get("context")
                    else "",
                ),
                sid=sid,
                agent=DEV,
                tag="implement",
                eng=eng,
            )
        # 25.11 (ревью сессий ADAS-55515): dev сказал «Готово» без единой сборки — следующий ход целиком ушёл на две
        # ошибки компиляции. Правка есть, build_check не звали — сборка в этом же ходе, пока контекст правки горячий.
        # Правку из сохранённого патча собирает _land — модель для неё не зовём.
        changed = [
            r for r in repos if r not in applied and co[r][0] and _git(co[r][0], "status", "--porcelain").strip()
        ]
        streams = [os.path.join(tracedir(ctx), f"oc-implement{t}-{ctx.run_id}.jsonl") for t in ("", "-finish")]
        if changed and not ctx.dry_run and not any(work.called_tool(p, "build_check") for p in streams):
            ctx.log.info(f"task {key}: правка в {', '.join(changed)} без build_check — ход «собери и почини»")
            again, sid = _turn(
                ctx,
                prompts.render("task.build_first", repos=", ".join(repo_dir(ctx, co[r][0]) for r in changed)),
                sid=sid,
                agent=DEV,
                tag="buildfirst",
                eng=eng,
            )
            if again.get("addressed") or again.get("skipped"):
                data = again
        addressed, skipped = _pick(data, "addressed", "summary"), _pick(data, "skipped", "reason")
        for n, st in enumerate(steps, 1):
            if st["repo"] in applied:
                addressed[n] = st.get("summary") or f"правка прошлого хода из {applied[st['repo']]}"
        if str(data.get("jira_comment", "") or "").strip():
            plan["jira_comment"] = str(data["jira_comment"]).strip()

        def fix_red(repo, wt, why):
            """Красная сборка → один ход «почини» в той же сессии: упавшие тесты и вывод из лога."""
            nonlocal sid
            excerpt = red_excerpt(last_build_log(repo))
            _, sid = _turn(
                ctx,
                prompts.render(
                    "task.fix_red",
                    repo=repo_dir(ctx, wt),
                    repo_abs=wt,
                    why=why,
                    log=excerpt,
                    log_path=last_build_log_path(repo) or "(нет)",
                ),
                sid=sid,
                agent=DEV,
                tag="fixred",
                eng=eng,
            )

        def fix_gate(repo, wt, why):
            """Гейт формулы AW до push красный → один ход «доделай» в той же сессии (config/prompts/aw.md fix_gate)."""
            nonlocal sid
            _, sid = _turn(
                ctx,
                prompts.render("aw.fix_gate", repo=repo_dir(ctx, wt), why=why),
                sid=sid,
                agent=DEV,
                tag="fixgate",
                eng=eng,
            )

        # пакеты задачи — первыми (локи выше — в общем порядке): 26.11 ревью — adcu (по алфавиту раньше rc) садился
        # до rc и пинился на старую сборку rc или уходил в «инфраструктуру»
        from ..services.facts import packages

        pkgs = set(packages().values())
        for repo in sorted(repos, key=lambda r: r not in pkgs):
            wt, branch, mr_ref = co[repo]
            if wt:
                _land(
                    ctx,
                    key,
                    plan,
                    repo,
                    wt,
                    branch,
                    mr_ref,
                    results,
                    addressed,
                    skipped,
                    bases[repo],
                    fix=fix_red,
                    fix_gate=fix_gate,
                )
    return results, sid


def red_excerpt(log: str, limit: int = 120) -> str:
    """Из лога красной сборки — то, что нужно кодеру: блоки упавших gtest ([ RUN ] … [  FAILED  ]), строки
    error:/Failure/Expected, итог CTest. Не весь лог (тысячи строк конфигурации conan)."""
    lines = log.splitlines()
    keep, block = [], False
    for ln in lines:
        if "[ RUN      ]" in ln:
            block, cur = True, [ln]
            continue
        if block:
            cur.append(ln)
            if "[       OK ]" in ln:
                block = False
            elif "[  FAILED  ]" in ln:
                keep += cur[-40:]
                block = False
            continue
        if re.search(r"error:|Failure|Expected|tests FAILED|\(Failed\)|\(Timeout\)|CMake Error", ln):
            keep.append(ln)
    out = list(dict.fromkeys(keep))
    return "\n".join(out[-limit:]) or "\n".join(lines[-40:])


# Сбой инфраструктуры, не модели: lock/экспорт пакетов, песочница хода (ADAS-54976: две из трёх попыток ступени 2
# ушли на lock — гейт формулы чуть не написал «не выходит» про кодера, который был ни при чём)
INFRA = re.compile(
    r"lock не перегенерировался|Lockfile check failed|not in lockfile|песочниц|conan export|"
    r"сборка не прошла \(инфраструктура\)",
    re.I,
)


def infra(ctx, key: str, why: str) -> None:
    """Сбой инфраструктуры по задаче → units.infra (гейт формулы не засчитывает попытку) и мне с причиной."""
    units.put(ctx.ledger, key, "infra", {"why": why[:400], "at": time.time()}, dry=ctx.dry_run)
    ctx.report(key, f"❗ к тебе: {key} — инфраструктура, не модель: {why[:300]}", once=f"infra:{key}:{why[:80]}")


# пункты гейта формулы AW, которые видны по самой правке — проверяются до push (дешевле нового задания после)
GATE_LOCAL = ("contract_bus", "criterion", "aw_param", "drift", "test_split")
STAGE_GATE = {"contract": ("contract", "contract_bus")}  # ступень → пункты гейта до push (нет ступени — все)


def aw_gate_local(ctx, key: str, repo: str, wt: str) -> str:
    """AW-задача: гейт формулы по локальной правке (снимок рабочего дерева коммитом без HEAD) → красное или ''."""
    from orchestrator.services.aw import migration as aw_migration

    card = units.get(ctx.ledger, key, "aw") or {}
    if repo != aw_migration.PROJECT or not card.get("node"):
        return ""
    try:
        stage_all(wt)
        tree = subprocess.run(["git", "-C", wt, "write-tree"], capture_output=True, text=True).stdout.strip()
        snap = subprocess.run(
            ["git", "-C", wt, "commit-tree", tree, "-p", "HEAD", "-m", "aw gate snapshot"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(["git", "-C", wt, "reset", "-q"], capture_output=True)
        src = aw_migration.Src(wt, snap)
        pas = aw_migration.passport(src, card["node"]) if snap else None
        items = aw_migration.formula_gate(src, pas, card) if pas else []
    except Exception as e:  # noqa: BLE001 — гейт до push вспомогательный: после push его повторит open_items
        ctx.log.info(f"task {key}: гейт до push не посчитан ({type(e).__name__}: {e})")
        return ""
    # ступень задачи: на «contract» (ступень 1 — только тест паритета) пункты переезда (criterion, aw_param…) красные по
    # определению; 21.11 ADAS-55323 гейт их требовал, fix_gate «доделай сейчас» сделал ступень 2 — и сломал сборку
    allowed = STAGE_GATE.get(card.get("stage", ""), GATE_LOCAL)
    return "; ".join(f"{i['id']}: {i['detail'][:200]}" for i in items if not i["ok"] and i["id"] in allowed)


def _land(ctx, key, plan, repo, wt, branch, mr_ref, results, addressed, skipped, base=None, fix=None, fix_gate=None):
    """Правка одной репы → стиль → сборка → коммит+push+MR (live) | патч (dry). Пишет статусы в results."""
    mine = [n for n, r in enumerate(results, 1) if r["repo"] == repo]
    done = [n for n in mine if n in addressed]

    def mark(status, ns=mine, **extra):
        for n in ns:
            results[n - 1].update(status=status, **extra)

    for n in mine:
        if n in skipped:
            results[n - 1]["status"] = f"пропущен: {skipped[n]}"
            if INFRA.search(str(skipped[n])):
                infra(ctx, key, f"{repo}: пропущен пункт — {skipped[n]}")
        elif n not in addressed:
            results[n - 1]["status"] = "кодер не отчитался"
    if not done:
        _discard(wt)
        return
    for n in done:
        results[n - 1]["summary"] = addressed[n]
    if not _git(wt, "status", "--porcelain").strip():
        mark("кодер отчитался, но файлы не изменены", done)
        return
    # патч — до land_check: он сам откатывает чекаут на красном lock (ADAS-54976: патч правки пустой, работа пропала)
    red = os.path.join(tracedir(ctx), f"oc-taskred-{key}-{ctx.run_id}-{repo.rsplit('/', 1)[-1]}.patch")
    try:
        save_patch(wt, red)
    except Exception:  # noqa: BLE001 — патч вспомогательный
        red = ""
    if not ctx.dry_run:
        # пакет из соседнего шага задачи: stable ещё не выпущен — пин на сборку его MR, нет сборки — ждём её
        from .care import dep_pin, open_items

        # пакет этой задачи запушен в ЭТОМ прогоне — любая найденная сборка его MR старая: ждём новую
        fresh = {r["repo"] for r in results if r.get("repo") != repo and str(r.get("status", "")).startswith("запушено")}
        try:
            repinned, waiting = dep_pin.repin(ctx, key, wt, fresh=fresh)
        except Exception as e:  # noqa: BLE001 — 502/таймаут GitLab: правка цела, сборка решит как раньше (ревью 26.11)
            ctx.log.warn(f"task {key} / {repo}: перепин пакетов не проверен ({type(e).__name__}: {e}) — как есть")
            repinned, waiting = [], []
        if waiting:
            for u, src in waiting:
                open_items.add(
                    ctx, key, "build", f"{u.name}@{u.project}", f"сборка {u.name} в MR задачи ({src or u.project})",
                    src="task", blocks=True,
                )
            _discard(wt)
            what = "; ".join(f"{u.name}/{u.ver}@{u.chan} не выпущен, сборки MR {src or u.project} ещё нет" for u, src in waiting)
            mark(f"ждём сборку пакета: {what} — не собираю" + (f"; патч правки: {red}" if red else ""), done)
            return
        if repinned:
            ctx.log.info(f"task {key} / {repo}: " + "; ".join(repinned))
            for n in done:
                results[n - 1]["summary"] = f"{results[n - 1].get('summary', '')} ({'; '.join(repinned)})".strip()
    why = land_check(ctx.settings, repo, wt, ctx.log)  # lock-файлы → стиль → сборка
    if why.startswith("кодер правил lock"):
        mark(why, done)
        return
    if ctx.dry_run:
        dest = os.path.join(tracedir(ctx), f"oc-taskdiff-{ctx.run_id}-{repo.rsplit('/', 1)[-1]}.patch")
        dry_patch(wt, dest)
        ctx.log.info(f"[dry] {repo}: правка → {dest}; сборка {'КРАСНАЯ' if why else 'зелёная'}")
        mark("dry: сборка красная" if why else "dry: сборка зелёная", done)
        return
    if not why and fix_gate is not None:
        gate = aw_gate_local(ctx, key, repo, wt)
        if gate:  # один ход починки по гейту формулы — до push, в той же сессии
            ctx.log.info(f"task {key} / {repo}: гейт формулы до push красный — {gate[:300]} — ход починки")
            fix_gate(repo, wt, gate)
            why = land_check(ctx.settings, repo, wt, ctx.log)
            left = "" if why else aw_gate_local(ctx, key, repo, wt)
            if left:
                ctx.log.info(
                    f"task {key} / {repo}: гейт до push всё ещё красный ({left[:200]}) — пушу, рецепт поставит гейт"
                )
    if why.startswith("сборка красная") and fix is not None:
        # один ход починки: ADAS-52713 — упали тесты, которые кодер сам же дописал; это чинится, а не к человеку
        ctx.log.info(f"task {key} / {repo}: {why} — ход починки")
        fix(repo, wt, why)
        again = land_check(ctx.settings, repo, wt, ctx.log)
        why = again if not again else f"{again} (после хода починки)"
    if why:
        # правка не теряется: патч — в трассы до отката (ADAS-52713: navigation красная, дифф пропал)
        dest = red
        if dest and _git(wt, "status", "--porcelain").strip():  # после хода починки — свежая правка
            try:
                save_patch(wt, dest)
            except Exception:  # noqa: BLE001 — патч вспомогательный, откат важнее
                pass
        _discard(wt)
        if INFRA.search(why):
            infra(ctx, key, f"{repo}: {why}")
        why = why if "не пушу" in why else f"{why} — не пушу"
        mark(why + (f"; патч правки: {dest}" if dest else ""), done)
        return
    if red and os.path.exists(red):
        os.remove(red)  # зелёная — патч не нужен
    title = (
        results[done[0] - 1]["title"] or results[done[0] - 1]["action"][:60]
        if len(done) == 1
        else plan.get("summary") or key
    )
    # ключ — один раз: модель часто сама начинает заголовок с «ADAS-N: »
    title = re.sub(rf"^\s*(?:{re.escape(key)}\s*[:\-—]\s*)+", "", title).strip() or title
    how, mr_ref = work.push_branch_mr(
        ctx,
        repo,
        wt,
        branch,
        f"{key}: {title}",
        ref=f"{repo} ({key})",
        mr_ref=mr_ref,
        mr_title=f"{key}: {title}",
        mr_body=mr_body(key, results, mine, done, base or {}),
        seen=session_key(ticket=key),
        target=(base or {}).get("branch", ""),
    )
    if how == "dry":
        mark("не запушено", done)
        return
    if how == "failed":
        mark("push не удался", done)
        return
    if how == "empty":
        mark("правка не попала в коммит (только сабмодуль или исключённые пути) — не запушено", done)
        return
    mark("запушено", done, mr=mr_ref)


_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z]{1,5})\b")


def overlaps(ctx, key: str, steps: list[dict], bases: dict | None = None) -> list[str]:
    """Файлы из шагов плана, которые уже меняет мой открытый MR той же репы (кроме MR этой задачи и базы, поверх
    которой задача и так строится) — кодом, не надеясь на модель: ADAS-52713 и LMB !150 оба переписывали
    ToPodHostLane в cpp/node/src/convert.cpp, хотя !150 был в блоке «ОТКРЫТЫЕ MR» промпта плана."""
    gl = getattr(getattr(ctx, "services", None), "gitlab", None)
    try:
        mrs = gl.open_mrs() if gl is not None and hasattr(gl, "open_mrs") else []
    except Exception:  # noqa: BLE001 — без списка правка идёт как раньше
        return []
    out = []
    for repo in sorted({s.get("repo") for s in steps if s.get("repo")}):
        text = " ".join(
            f"{s.get('action', '')} {' '.join(map(str, s.get('items') or []))}" for s in steps if s.get("repo") == repo
        )
        want = {m.group(1).lstrip("./") for m in _PATH.finditer(text)}
        if not want:
            continue
        base = ((bases or {}).get(repo) or {}).get("id", "")
        for m in mrs or []:
            mid = str(m.get("id", ""))
            if (
                not mid.startswith(f"{repo}!")
                or mid == base
                or not m.get("mine", True)
                or key in f"{m.get('title', '')} {m.get('branch', '')}"
            ):
                continue
            try:
                files = set(gl.changed_files(mid)) if hasattr(gl, "changed_files") else set()
            except Exception:  # noqa: BLE001
                files = set()
            both = sorted(f for f in files if f in want or any(f.endswith("/" + w) for w in want))
            if both:
                out.append(f"- {mid} «{str(m.get('title', ''))[:80]}»: {', '.join(both[:6])}")
    return out


def open_mrs_block(ctx, key: str, text: str = "", files_max: int = 8) -> str:
    """Мои открытые MR (кроме MR этой задачи): ключ, заголовок, ветка, изменённые файлы — чтобы план не делал
    заново то, что уже лежит в невлитом MR (ADAS-54818 создавал scripts/build_with.sh, а он в replay!68)."""
    gl = getattr(getattr(ctx, "services", None), "gitlab", None)
    try:
        mrs = gl.open_mrs() if hasattr(gl, "open_mrs") else []
    except Exception as e:  # noqa: BLE001 — без списка план всё равно строится
        ctx.log.info(f"task {key}: открытые MR не прочитаны ({type(e).__name__})")
        return "(не удалось прочитать)"
    mrs = [m for m in mrs or [] if m.get("mine", True) and key not in f"{m.get('title', '')} {m.get('branch', '')}"]
    # только репы, о которых задача (имя репы в тексте тикета): 21.11 ADAS-55323 (GNSS в adcu) получил 7,7 тыс.
    # знаков MR appware/adas-spec/replay/navigation/LMB. Ни одна репа не названа — все, как раньше
    # имя репы в тексте — без разницы «-»/«_» (motion-planning ↔ motion_planning: 25.11 ADAS-55322 не совпало, и в
    # промпт ушли все MR с файлами — 7,4 тыс. знаков). Ни одна не названа — только список без файлов
    norm = lambda x: re.sub(r"[-_\s]", "", x.lower())  # noqa: E731
    low = norm(text or "")
    named = [m for m in mrs if norm(str(m["id"]).rsplit("!", 1)[0].rsplit("/", 1)[-1]) in low]
    if text and named:
        mrs = named
    elif text:
        brief = [f"- {m['id']} «{str(m.get('title', ''))[:80]}»" for m in mrs[:12]]
        more = f"\n… ещё {len(mrs) - 12}" if len(mrs) > 12 else ""
        return (
            ("\n".join(brief) + more + "\n(репы задачи в тикете не названы — список без файлов; файлы MR — mr_diff)")
            if brief
            else "(нет)"
        )
    lines = []
    for m in mrs:
        try:
            files = gl.changed_files(m["id"]) if hasattr(gl, "changed_files") else []
        except Exception:  # noqa: BLE001
            files = []
        more = f" (+{len(files) - files_max})" if len(files) > files_max else ""
        lines.append(
            f"- {m['id']} «{str(m.get('title', ''))[:100]}» (ветка {m.get('branch', '?')} → "
            f"{m.get('target', '?')}): {', '.join(files[:files_max]) or '—'}{more}"
        )
    return "\n".join(lines) or "(нет)"


def step_labels(steps: list[dict]) -> dict[int, str]:
    """n → «репа.подпункт» (1.1, 1.2, 2.1 — по порядку первого появления репы); шаг без репы (анализ) — «N»."""
    order, sub, out, plain = [], {}, {}, 0
    for i, st in enumerate(steps, 1):
        n = st.get("n", i)  # без n (старые итоги) — по позиции
        repo = st.get("repo") or ""
        if not repo:
            plain += 1
            out[n] = str(plain)
            continue
        if repo not in order:
            order.append(repo)
        sub[repo] = sub.get(repo, 0) + 1
        out[n] = f"{order.index(repo) + 1}.{sub[repo]}"
    return out


def plan_text(steps: list[dict]) -> str:
    """План для лога: строка на репу (заголовок MR) и её подпункты 1.1, 1.2…; шаги анализа — номерами."""
    labels, lines, seen = step_labels(steps), [], set()
    for st in steps:
        repo = st.get("repo") or ""
        if repo and repo not in seen:
            seen.add(repo)
            lines.append(f"  {labels[st['n']].split('.')[0]}. {repo} — {st.get('title') or ''}".rstrip(" —"))
        pad = "     " if repo else "  "
        lines.append(f"{pad}{labels[st['n']]} {' '.join(st['action'].split())[:140]}")
    return "\n".join(lines)


def mr_body(key: str, results: list[dict], mine: list[int], done: list[int], base: dict | None = None) -> str:
    """Описание MR задачи для ревьюера: что сделано (итоги кодера), что пропущено и почему, как проверено.
    Раньше — тексты шагов плана с «Тест:» и 3000 символов анализа (adas/replay!67, 15.11: «нейрослоп»)."""

    def _one(text: str) -> str:
        return " ".join(str(text or "").split())

    lines = ["**Что сделано**"] + [f"- {_one(results[n - 1].get('summary') or results[n - 1]['action'])}" for n in done]
    skipped = [n for n in mine if str(results[n - 1].get("status", "")).startswith("пропущен")]
    if skipped:
        lines += ["", "**Не сделано по задаче**"] + [
            f"- {_one(results[n - 1]['title'] or results[n - 1]['action'])[:120]} — "
            f"{_one(results[n - 1]['status']).removeprefix('пропущен:').strip()}"
            for n in skipped
        ]
    if base:
        lines += [
            "",
            f"**Поверх {base['id'].rsplit('/', 1)[-1]}** ({base.get('web_url') or base['id']}): ветка от его ветки, "
            "MR — в неё; после его мержа GitLab перенаправит этот MR в дефолтную ветку.",
        ]
    lines += [
        "",
        "**Как проверено**",
        "- сборка: verify-скрипт репы (config/verify) — зелёный перед push",
        "",
        f"Задача: {identity.jira_url().rstrip('/')}/browse/{key}",
    ]
    return "\n".join(lines)


def own_last_comment(ctx, key: str) -> str:
    """id последнего комментария тикета, если он — наш итог задачи (подпись ассистента задачи): тогда итог
    повторного прогона обновляет его, а не плодит новые. После него кто-то писал — пишем новым (ответ на
    новое — новым сообщением)."""
    jira = ctx.services.jira
    try:
        cs = jira.comments_full(key) if hasattr(jira, "comments_full") else []
    except Exception:  # noqa: BLE001
        return ""
    last = (cs or [{}])[-1] if cs else {}
    return str(last.get("id") or "") if role_of(str(last.get("body") or "")) == "task" else ""


def recap(ctx, key: str, plan: dict, results: list[dict], sid, eng) -> str:
    """Черновик ответа модель пишет до сборки и push. Если часть шагов в MR не попала — короткий ход в той же
    сессии: переписать ответ по фактам приземления (ADAS-52713: «DA читает host_lane.valid», а navigation
    красная и не запушена). Нечего переписывать или ход не удался — черновик как есть (раздел «Не сделано»
    код всё равно добавит)."""
    draft = str(plan.get("jira_comment") or "").strip()
    labels = step_labels(plan.get("steps") or results)
    landed, missed = [], []
    for n, r in enumerate(results, 1):
        if not r.get("repo"):
            continue
        lab = labels.get(r.get("n", n), n)
        if r.get("mr"):
            landed.append(f"- {r['repo']} — {r['mr']} — {lab}: {str(r.get('summary') or r.get('action') or '')[:200]}")
        elif not str(r.get("status", "")).startswith("dry:"):
            missed.append(f"- {r['repo']} — {lab}: {r.get('status') or 'не сделан'}")
    if not draft or not missed or not sid or ctx.dry_run:
        return draft
    # чистая сессия: черновик и факты приземления — в промпте; история задачи для пересказа не нужна (аудит 21.11)
    data, _ = _turn(
        ctx,
        prompts.render("task.recap", draft=draft, landed="\n".join(landed) or "(ничего)", missed="\n".join(missed)),
        sid="",
        agent=READER,
        tag="recap",
        eng=eng,
    )
    text = str(data.get("jira_comment") or "").strip()
    if text:
        ctx.log.info(f"task {key}: ответ в тикет переписан по фактам приземления ({len(missed)} не попало)")
    return text or draft


_OWN_INFRA = re.compile(r"нет чекаута|нет verify|config/verify|lock|инфраструктур|на паузе|ждём сборку", re.I)


def _public_status(item: str) -> str:
    """«3 — нет чекаута» → «3 — техническая причина на стороне оркестратора (разбирается)» для публичного тикета."""
    label, _, st = item.partition(" — ")
    return f"{label} — техническая причина на стороне оркестратора (разбирается)" if _OWN_INFRA.search(st) else item


def jira_comment(plan: dict, results: list[dict]) -> str:
    """Ответ в тикет: текст модели + ссылки на MR, реально открытые/обновлённые в этом прогоне."""
    body = plan.get("jira_comment") or ""
    # продолжение без хода модели (все шаги отсеяны still_blocked) — не «нужно уточнить»: задача уже начата
    if not plan.get("steps") and plan.get("needs") and not plan.get("continued"):
        # начать нельзя: явно «нужно уточнить» + вывод + что нужно — владелец доуточнит комментарием в тикете,
        # jira-comments подхватит и продолжит (ADAS-52487)
        head = "*В нынешнем виде задачу не начать — нужно уточнить.*"
        verdict = (plan.get("verdict") or plan.get("deliverable") or "").strip()
        body = "\n\n".join(
            x
            for x in (
                head,
                verdict if verdict and verdict not in body else "",
                body,
                f"*Нужно от владельца:* {plan['needs']}" if plan["needs"] not in body else "",
                "Доуточни комментарием здесь — продолжу с ним.",
            )
            if x
        )
    # Факты — из статусов шагов, не из текста модели: текст пишется до сборки и пуша и может описывать
    # то, что в итоге не попало ни в один MR (ADAS-52713: «DA читает host_lane.valid», а navigation красная).
    labels = step_labels(plan.get("steps") or results)
    missed: dict[str, list[str]] = {}
    for n, r in enumerate(results, 1):
        st = str(r.get("status", "") or "")
        if r.get("repo") and not r.get("mr") and st not in ("запушено", "сделано") and not st.startswith("dry:"):
            missed.setdefault(r["repo"], []).append(f"{labels.get(r.get('n', n), n)} — {st or 'не сделан'}")
    said = body.strip()  # текст модели (или «нужно уточнить»)
    if missed and said:
        # причины окружения оркестратора (чекаут, verify, lock) — владельцу в канал, в тикет — без деталей
        body += "\n\n*Не сделано (в MR не попало):*\n" + "\n".join(
            f"- {repo.rsplit('/', 1)[-1]}: " + "; ".join(_public_status(x) for x in items) for repo, items in missed.items()
        )
    mrs, seen = [], set()
    for r in results:
        if r.get("mr") and r["mr"] not in seen:  # подпункты одной репы — один MR, одна строка
            seen.add(r["mr"])
            mrs.append(f"- {r['mr']} — {r['title'] or r['action'][:60]}")
    if mrs:
        body += "\n\nMR:\n" + "\n".join(mrs)
    if not said and not mrs:
        # 26.11 (ревью сессий ADAS-55322/52774): модель ничего не сказала и в MR ничего не попало (все шаги «нет
        # чекаута») — в тикет уходило одно «Ждём: …», будто работа идёт. Тикет не трогаем; владельцу — ❗ в канал
        return ""
    if results and plan.get("needs"):  # шаг отложен до зависимости (MR/тег) — чего ждём
        body += f"\n\nЖдём: {plan['needs']}"
    return body.strip()


@registry.agent("task.run")
def task_one(ctx, ticket):
    """Тикет → анализ и план → правка по шагам → MR → ответ в тикет (под acting-гейтом). Цепочка ходов —
    под локом сессии задачи (архитектура c)."""
    from ..core.slots import session_chain

    key = (ticket.get("key") or ticket.get("id")) if isinstance(ticket, dict) else str(ticket)
    with session_chain(session_key(ticket=key), lockdir(ctx)):
        return _task_one(ctx, ticket)


def _task_one(ctx, ticket):
    if isinstance(ticket, dict):
        key = ticket.get("key") or ticket.get("id")
        tk = ticket if "comments" in ticket else _ticket(ctx, key)
    else:
        key, tk = str(ticket), _ticket(ctx, str(ticket))
    if tk.get("_unread"):
        # 26.11 (ревью сессий ADAS-55324 21.11): Jira лежала — два плана по 14–22 мин вслепую, оба в мусор на URLError.
        # Сеть — не попытка задачи: очередь вернёт задачу без счёта (inbox/queue._network)
        raise ConnectionError(f"{key}: тикет не прочитан ({tk['_unread']}) — задачу не планирую вслепую")
    request = (ticket.get("request") or "").strip() if isinstance(ticket, dict) else ""
    change = bool(ticket.get("change")) if isinstance(ticket, dict) else False
    # 26.11 (ревью сессий ADAS-55515): авто-шаг и «дождались» подавались как слова владельца — модель сузила объём
    # тикета «по указанию владельца», которого не было
    auto = isinstance(ticket, dict) and ticket.get("source") == "auto"
    author = "оркестратор (авто-шаг, НЕ слова владельца; объём тикета не меняет)" if auto else (
        "владелец задачи (Mattermost, сейчас)")
    sig = _task_sig(tk)  # до просьбы из чата: она — повод продолжить, а не изменение задачи
    if request:  # просьба из чата («тег выпустил — продолжай») — свежее всех комментариев тикета
        tk = {
            **tk,
            "comments": [
                *(tk.get("comments") or []),
                {"author": author, "body": request},
            ],
        }
    skey = session_key(ticket=key)
    eng = engine(ctx, "task")
    tk = {**tk, "bag_passports": _bag_passports(ctx, _prefetch_bags(ctx, tk))}
    plan = continuation(ctx, key, sig, change)
    blocked: list[dict] = []
    if plan:
        sid = task_session(ctx, skey, eng)
        todo = []
        for st in plan["steps"]:
            why = still_blocked(ctx, st)
            if why:
                # путь к патчу — в статус: иначе следующий прогон (verify добавили) делал правку заново (ревью 26.11)
                blocked.append({**st, "status": why + (f"; патч правки: {st['patch']}" if st.get("patch") else "")})
            else:
                todo.append(st)
        plan["steps"] = todo
        if request:
            who = "Авто-шаг оркестратора (не просьба владельца)" if auto else "Просьба владельца сейчас"
            plan["context"] = f"{plan.get('context') or ''}\n{who}: {request}".strip()
        ctx.log.info(
            f"task {key}: продолжение без нового плана — шагов {len(plan['steps'])}"
            + (f", заблокировано {len(blocked)}: {blocked[0]['status']}" if blocked else "")
        )
    else:
        plan, sid = plan_turn(ctx, tk, task_session(ctx, skey, eng), eng)
    plan["summary"] = tk.get("summary", "")
    code = [s for s in plan["steps"] if s["repo"]]
    if plan["type"] != "analysis" and code:
        # правка: шаг без репы — в репе соседнего шага (предыдущего, для первых — первого с репой), а не
        # выброшен: планировщик часто ставит repo только первому шагу (ADAS-54796: доки туториала
        # и user guide в той же appware не дошли до кодера — в MR только пример)
        last = code[0]["repo"]
        for st in plan["steps"]:
            if st["repo"]:
                last = st["repo"]
            else:
                st["repo"] = last
    ctx.log.info(f"task {key}: {plan['type']}, шагов {len(plan['steps'])}\n" + plan_text(plan["steps"]))
    if plan["type"] != "analysis" and code:
        results, sid = implement(ctx, key, plan, sid, eng)
    elif plan["steps"] and not plan.get("continued"):
        results, sid = solve_turn(ctx, key, plan, sid, eng)
    else:
        results = []
    results += blocked
    for r in results:
        ctx.log.info(f"task {key} / {r['repo']}: {r.get('status', '?')}")
    if sid:
        if ctx.dry_run:  # сессию с откатанной правкой в ledger не пишем — только транскрипт
            eng.dump_session(sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-task-{ctx.run_id}.md"))
            ctx.log.info(f"[dry] сессия {getattr(eng, 'name', 'opencode')} {sid}")
        else:
            save_session(ctx, skey, sid, "task", eng)
    if not ctx.dry_run and (sid or plan.get("continued")):
        _remember_plan(ctx, key, plan, results, sig)
    plan["jira_comment"] = recap(ctx, key, plan, results, sid, eng)
    comment = jira_comment(plan, results)
    commented = False
    if comment:
        if ctx.dry_run:
            dest = os.path.join(tracedir(ctx), f"oc-taskjira-{ctx.run_id}.md")
            with open(dest, "w", encoding="utf-8") as f:
                f.write(comment + "\n")
            ctx.log.info(f"[dry] комментарий в {key} → {dest}:\n{comment}")
        prev = own_last_comment(ctx, key)
        jira = ctx.services.jira

        def post():
            # продолжение без хода модели — новым комментарием: update затирал развёрнутый итог прошлого прогона
            # голым списком MR (ревью 26.11)
            bare = plan.get("continued") and not str(plan.get("jira_comment") or "").strip()
            if prev and hasattr(jira, "update_comment") and not bare:
                jira.update_comment(key, prev, comment)  # итог — на месте прошлого своего, а не новым
            else:
                jira.add_comment(key, comment)
            return True

        if ctx.effect(
            "comment jira",
            key,
            post,
            audit="jira.comment",
            detail=lambda _r: ("обновлён итог задачи: " if prev else "итог задачи: ") + comment[:120],
        ):
            commented = True
    # одна строка в канал на задачу: MR — по разу (подпункты одной репы — один MR), несделанное — по репе один
    # раз, в той же строке (15.11: «!182, !182, !182…» и отдельное «❗ к тебе» на каждый подпункт — спам)
    done_mrs = list(dict.fromkeys(str(r["mr"]) for r in results if r.get("mr")))
    failed: dict[str, str] = {}
    for r in results:
        st = str(r.get("status", ""))
        # 22.11 (ревью сессий ADAS-55324): «кодер не отчитался» / «пропущен» молча закрывались как сделанные
        if r.get("repo") and any(
            w in st
            for w in (
                "красн", "не удался", "не запушено", "нет чекаута", "не отчитался", "пропущен", "на паузе", "всё ещё",
                "ждём сборку",
            )
        ):
            failed.setdefault(r["repo"].rsplit("/", 1)[-1], st)
    if not ctx.dry_run and (commented or failed):
        line = (
            (f"вердикт: {plan['verdict'][:200]}; " if plan.get("verdict") else "")
            + ("комментарий в задаче" if commented else "в задачу не писал")
            + (f"; MR: {', '.join(done_mrs)}" if done_mrs else "")
        )
        if failed:
            line = "❗ к тебе: " + line + "; не сделано: " + "; ".join(f"{repo} — {st}" for repo, st in failed.items())
        ctx.report(key, line, once=f"task:{key}:{'|'.join(done_mrs)}:{'|'.join(failed)}")
    if not ctx.dry_run:  # разобрано на этом состоянии тикета — до новых комментов/статуса не трогаем
        ctx.ledger.mark("task_seen", _seen_key(tk))
        from .care.task_wait import remember

        remember(ctx, key, plan.get("needs") or "")  # needs с MR → продолжить, когда их вольют (task_wait)
    if plan.get("verdict"):
        ctx.log.info(f"task {key}: вердикт — {plan['verdict']}")
    return {
        "ticket": key,
        "type": plan["type"],
        "verdict": plan.get("verdict", ""),
        "steps": len(plan["steps"]),
        "opened": len({str(r["mr"]) for r in results if r.get("mr")}),  # несколько шагов → один MR
        "needs": plan["needs"],
        "deliverable": plan.get("deliverable", ""),
        "commented": commented,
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
