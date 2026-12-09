"""Задача: план и продолжение — ход плана (plan_turn), продолжение без нового плана (continuation), блокеры
без модели, задача-анализ (solve_turn), контекст промпта плана (комментарии, рунбуки, открытые MR)."""

from __future__ import annotations
from orchestrator import paths
import os
import re
import subprocess
from orchestrator.core.services import units
from orchestrator.agents.shared import prompts, land
from orchestrator.agents.shared.session import handoff_note, READER, repo_dir, resumed, session_key, workspace
from orchestrator.core.services.bags.passports import (
    BAG as _BAG,
)  # noqa: F401 — бэги задачи (core/services/bags/passports)
from orchestrator.core.services.vcs.repo import git as run_git

_ROOT = paths.ROOT  # корень оркестратора (config/…)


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
    return {**prev, "steps": pending, "continued": True, "all_steps": steps}


def landable(led, key: str) -> bool:
    """Все незапушенные шаги прошлого плана отложены «ждём сборку пакета» и их правка — в сохранённом патче: доделать
    — механика (патч → перепин → сборка → push/MR), без нового плана и хода модели (джоба land)."""
    prev = units.get(led, key, "plan") or {}
    steps, results = prev.get("steps") or [], prev.get("results") or []
    if prev.get("type") == "analysis" or not steps or len(results) != len(steps):
        return False
    pending = [str(r.get("status") or "") for st, r in zip(steps, results) if st.get("repo") and not _landed(r)]

    def ok(last: str) -> bool:
        m = _PATCH.search(last)
        return last.startswith("ждём сборку пакета") and bool(m) and os.path.exists(m.group(1))

    return bool(pending) and all(ok(s) for s in pending)


def remember_plan(ctx, key: str, plan: dict, results: list[dict], sig: str) -> None:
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
    from orchestrator.core.services.vcs.repo import build_configured

    if "нет verify" in step.get("last", "") and not build_configured(
        ctx.settings, step["repo"], _plan_path(ctx, step["repo"])
    ):
        return f"всё ещё нет verify для {step['repo']} (config/verify) — не правлю"
    return ""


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


def _has_key(key: str, text: str) -> bool:
    """Ключ задачи в заголовке/ветке — целым словом (ревью 28.11: ADAS-5532 подстрокой совпадал с ADAS-55324)."""
    return bool(re.search(rf"(?<![\w-]){re.escape(key)}(?!\d)", text))


def _wiki(s: str) -> str:
    """Моноширинный текст Jira `{{x}}` → `` `x` ``. 28.11 (ревью сессий 27.11, ADAS-53850): в промпте плана
    «{{host_lane}} с явным {{valid}}» ревьюер принял за незаполненные шаблоны, модель — тоже не всегда за код."""
    return re.sub(r"\{\{([^{}\n]{1,200})\}\}", r"`\1`", s or "")


def _comments(tk: dict, limit: int = 15) -> str:
    out = []
    desc = tk.get("description") or ""
    cs = (tk.get("comments") or [])[-limit:]
    bodies = _stale_blocks([re.sub(r"\n{3,}", "\n\n", (c.get("body") or "").strip()) for c in cs])
    for c, body in zip(cs, bodies):
        body = _dedupe_blocks(body, desc)
        out.append(f"--- {c.get('author', '?')}:\n{_wiki(body[:6000])}")
    return "\n\n".join(out) or "(нет)"


def turn(ctx, prompt, *, sid, agent, tag, eng):
    """Ход в сессии задачи (agents/work.turn); неразобранный ответ — {}."""
    data, new = land.turn(ctx, eng, prompt, sid, agent, tag, finish_now=True)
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


def _ctx_text(context) -> str:
    """context плана (dict фактов или текст) → строки «- факт: значение»."""
    if isinstance(context, dict):
        return "\n".join(f"- {k}: {v}" for k, v in context.items())
    return str(context or "").strip()


def _where(ctx, project: str) -> str:
    """« (ветка X @ sha)» чекаута — факт на старт хода плана, чтобы модель не выясняла его git'ом."""
    path = _plan_path(ctx, project)
    try:
        out = run_git(path, "log", "-1", "--format=%h %D", timeout=10).stdout.strip()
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
    from orchestrator.core.services.vcs.repo import checkout_path, daemon_path

    d = daemon_path(ctx.settings, project)
    return d if os.path.isdir(os.path.join(d, ".git")) else checkout_path(ctx.settings, project)


def _mr_branch_note(ctx, key: str, project: str) -> str:
    """Мой открытый MR задачи в этой репе → его ветка подтянута в клон демона без checkout + как её читать.
    28.11 (ревью сессий 27.11, ADAS-51624/53850): клон стоял на ветке другой задачи, и модель читала код MR через
    gitlab_file/gitlab_grep (по 7–11 тыс. знаков). Клон общий — переключать его на время долгого хода нельзя."""
    gl = ctx.services.gitlab
    try:
        mrs = gl.open_mrs()
    except Exception:  # noqa: BLE001 — без заметки план строится как раньше
        return ""
    mr = next(
        (
            m
            for m in mrs or []
            if str(m.get("id", "")).rsplit("!", 1)[0] == project
            and _has_key(key, f"{m.get('title', '')} {m.get('branch', '')}")
            and m.get("branch")
        ),
        None,
    )
    path = _plan_path(ctx, project)
    if not mr or "/.orc/" not in path + "/" or ctx.dry_run:
        return ""
    from orchestrator.agents.shared.session import lockdir
    from orchestrator.core.services.vcs.checkout import RepoBusy
    from orchestrator.core.services.vcs.net import git_authurl, git_net
    from orchestrator.core.services.vcs.repo import repo_lock

    br = mr["branch"]
    remote = git_authurl(gl, project) or "origin"
    refspec = f"+refs/heads/{br}:refs/remotes/origin/{br}"
    not_fetched = f"; MR задачи {mr['id']} — ветка {br} (в клон не подтянута — код MR: mr_diff / gitlab_file)"
    try:
        # без ожидания (ревью 28.11): соседняя задача держит лок всю правку и сборку (до 2 ч) — заметка для удобства,
        # ради неё план не стоит
        with repo_lock(lockdir(ctx), project, wait=False):
            r = git_net(["git", "-C", path, "fetch", "-q", remote, refspec], log=ctx.log, what=f"fetch {br}")
    except RepoBusy:
        return not_fetched
    if r.returncode != 0:
        return not_fetched
    return (
        f"; MR задачи {mr['id']} — ветка {br}, подтянута в клон без checkout: файл — `git show origin/{br}:<путь>`, "
        f"изменения — `git log -p HEAD..origin/{br}` (gitlab_file для неё не нужен)"
    )


_REPO = re.compile(r"\s*`?([\w.-]+(?:/[\w.-]+)+)")


def repo_path(repo: str) -> str:
    """Путь проекта из поля repo шага: модель дописывает к нему пояснение (08.12 ADAS-56112: «adas/software/appware —
    черновик API и дизайн» → GitLab 404, задание дважды упало). Без пути — как есть."""
    m = _REPO.match(repo or "")
    return m.group(1) if m else (repo or "").strip()


def plan_turn(ctx, tk: dict, sid: str, eng) -> tuple[dict, str]:
    """Ход 1 (orc-reader): подготовка — тип, опорные факты, шаги с done_when.
    → ({type, deliverable, context, analysis, steps, needs, jira_comment}, sid)."""
    data, sid = turn(ctx, _plan_prompt(ctx, tk, sid, eng), sid=sid, agent=READER, tag="plan", eng=eng)
    if not isinstance(data, dict) or not (
        data.get("steps") or data.get("jira_comment") or data.get("needs") or data.get("deliverable")
    ):
        # пустой ответ хода (таймаут, сбой, неразобранный JSON) — не «шагов нет»: раньше в тред уходило «итог в
        # комментарии тикета», а комментария не было (ADAS-52487). Ошибка → очередь work повторит / ❗ к тебе
        raise RuntimeError(f"{tk['key']}: план не получился — ответ модели пуст или не разобран")
    return _parse_plan(data), sid


def _plan_prompt(ctx, tk: dict, sid: str, eng) -> str:
    """Промпт хода плана: тикет, комментарии и тред, каталоги реп (с веткой MR задачи), рунбуки, открытые MR,
    блок про проезды — только задачам с бэгами."""
    checkouts = ctx.settings.get("checkouts", {}) or {}
    repos = "\n".join(
        f"- {p} → {repo_dir(ctx, _plan_path(ctx, p))}/{_where(ctx, p)}{_mr_branch_note(ctx, tk['key'], p)}"
        for p in checkouts
    )
    # блок про проезды — только задачам с бэгами (имя бэга или слово «бэг/проезд» в тикете): задаче про код
    # он лишний шум для локальной модели
    txt = " ".join(
        [
            tk.get("summary", ""),
            tk.get("description", "") or "",
            *[(c.get("body") or "") for c in tk.get("comments") or []],
            tk.get("thread", ""),
        ]
    )
    bagged = bool(_BAG.search(txt) or re.search(r"(?i)\bbag|бэг|проезд", txt))
    return prompts.render(
        "task.plan",
        tools=(handoff_note(ctx, session_key(ticket=tk["key"])) if not sid else "")
        + prompts.tools_note(resumed(eng, sid)),
        runbook=_runbook_index(ctx),
        key=tk["key"],
        status=tk.get("status", "?"),
        summary=tk.get("summary", ""),
        description=_wiki((tk.get("description") or "(пусто)").strip()),
        comments=_comments(tk),
        thread=prompts.block(prompts.render("task.thread", thread=tk["thread"])) if tk.get("thread") else "",
        ws=workspace(ctx),
        repos=repos or "- (см. каталоги cwd)",
        bags=(prompts.text("task.plan_bags") if bagged else "")
        + (prompts.render("task.plan_passports", passports=tk["bag_passports"]) if tk.get("bag_passports") else ""),
        bags_facts=prompts.text("task.plan_bags_facts") + "\n" if bagged else "",
        open_mrs=open_mrs_block(ctx, tk["key"], txt),
    )


def _parse_plan(data: dict) -> dict:
    """Ответ хода плана → план: шаг правки с items — по шагу на подпункт; тип не сказан — по шагам."""
    steps = []
    for s in data.get("steps") or []:
        if not isinstance(s, dict):
            continue
        base = {k: str(s.get(k, "") or "").strip() for k in ("repo", "title", "test", "done_when", "base", "base_uses")}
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
    return {
        "type": kind,
        "deliverable": str(data.get("deliverable", "") or "").strip(),
        "context": context,
        "analysis": context,  # тело MR (land_repo)
        "steps": steps,
        "needs": str(data.get("needs", "") or "").strip(),
        "jira_comment": str(data.get("jira_comment", "") or "").strip(),
        "verdict": "",
    }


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
    data, sid = turn(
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
    got, data, sid = _nudge(ctx, key, steps, _solve_parse(data), data, sid, eng)
    plan["verdict"] = str(data.get("verdict", "") or "").strip()
    missing = _unclosed(steps, got)
    comment = str(data.get("jira_comment", "") or "").strip()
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


def _nudge(ctx, key: str, steps: list[dict], got: dict, data: dict, sid: str, eng) -> tuple[dict, dict, str]:
    """Шаги без result / evidence — до task.max_nudges реплик «доделай» той же сессией → (результаты по шагам,
    ответ с последним вердиктом и jira_comment, сессия)."""
    for i in range(int(ctx.settings.get("task.max_nudges", 1))):
        missing = _unclosed(steps, got)
        if not missing:
            break
        why = "; ".join(
            f"#{n}: {'нет evidence' if (got.get(n) or {}).get('result') else 'нет результата'}" for n in missing
        )
        ctx.log.info(f"task {key}: шаги {missing} не закрыты — доводка ({i + 1})")
        more, sid = turn(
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
    return got, data, sid


def open_mrs_block(ctx, key: str, text: str = "", files_max: int = 8) -> str:
    """Мои открытые MR (кроме MR этой задачи): ключ, заголовок, ветка, изменённые файлы — чтобы план не делал
    заново то, что уже лежит в невлитом MR (ADAS-54818 создавал scripts/build_with.sh, а он в replay!68)."""
    gl = ctx.services.gitlab
    try:
        mrs = gl.open_mrs()
    except Exception as e:  # noqa: BLE001 — без списка план всё равно строится
        ctx.log.info(f"task {key}: открытые MR не прочитаны ({type(e).__name__})")
        return "(не удалось прочитать)"
    mrs = [
        m for m in mrs or [] if m.get("mine", True) and not _has_key(key, f"{m.get('title', '')} {m.get('branch', '')}")
    ]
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
    # 28.11 (ревью сессий 27.11, ADAS-55590): репы названы, но у их MR длинные списки файлов — блок 4,2 тыс. знаков,
    # 57% промпта плана. Потолок по объёму; остальные MR — одной строкой, файлы — mr_diff. Файлы спрашиваем только
    # для MR, что влезают (ревью 28.11: changed_files запрашивался у GitLab и для отброшенных)
    out, size = [], 0
    for i, m in enumerate(mrs):
        if out and size >= OPEN_MRS_CAP:
            out.append(f"… ещё {len(mrs) - i} MR: {', '.join(x['id'] for x in mrs[i:])} (файлы — mr_diff)")
            break
        try:
            files = gl.changed_files(m["id"])
        except Exception:  # noqa: BLE001
            files = []
        more = f" (+{len(files) - files_max})" if len(files) > files_max else ""
        line = (
            f"- {m['id']} «{str(m.get('title', ''))[:100]}» (ветка {m.get('branch', '?')} → "
            f"{m.get('target', '?')}): {', '.join(files[:files_max]) or '—'}{more}"
        )
        out.append(line)
        size += len(line)
    return "\n".join(out) or "(нет)"


OPEN_MRS_CAP = 2500  # знаков на блок «ОТКРЫТЫЕ MR» промпта плана
