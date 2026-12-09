"""Правка задачи: чекауты всех реп → ОДИН ход dev на все шаги → посадка по репе (land); пересечение с моими MR."""

from __future__ import annotations
import re
from contextlib import ExitStack
from orchestrator.core.services.vcs.repo import last_build_log, last_build_log_path
from orchestrator.core.services.vcs.repo import repo_lock
from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import DEV, lockdir, repo_dir, resumed
from orchestrator.core.services.vcs.repo import red_excerpt  # noqa: F401 — разбор лога сборки (общий с MCP)
from orchestrator.agents.task.checkout import apply_saved, repo_checkout, stack_base
from orchestrator.agents.task.land import land_repo
from orchestrator.agents.task.plan import turn
from orchestrator.agents.task.render import step_labels


def _pick(data: dict, key: str, field: str) -> dict[int, str]:
    out = {}
    for it in data.get(key) or []:
        try:
            out[int(str(it.get("n", "")).lstrip("#"))] = str(it.get(field, "") or "").strip()
        except (ValueError, AttributeError):
            continue
    return out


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
        co = {repo: repo_checkout(ctx, key, repo, steps, bases[repo]) for repo in repos}
        applied = apply_saved(steps, co)  # продолжение: правка прошлого прогона — без модели
        lines = _step_lines(ctx, steps, co, applied, results)
        if not lines and not applied:
            return results, sid
        lines += _overlap_lines(ctx, key, steps, bases)
        box = {"sid": sid}
        data = _implement_turn(ctx, key, plan, lines, box, eng) if lines else {}
        # 28.11 (ревью сессий 25–27.11, 7 из 21): правка без build_check — оркестратор больше не тратит отдельный ход
        # модели «ты ни разу не вызвал build_check» (ход-упрёк, после которого модель всё равно собирала). Сборку
        # делает сам land_repo (land_check → стиль → сборка и тесты); зелёная — модель не зовём, красная — один ход
        # «почини» (fix_red) с упавшими тестами и выдержкой лога, той же сессией.
        addressed, skipped = _pick(data, "addressed", "summary"), _pick(data, "skipped", "reason")
        for n, st in enumerate(steps, 1):
            if st["repo"] in applied:
                addressed[n] = st.get("summary") or f"правка прошлого хода из {applied[st['repo']]}"
        for k in ("jira_comment", "mr_notes"):
            if str(data.get(k, "") or "").strip():
                plan[k] = str(data[k]).strip()
        fix_red, fix_gate = _repair_turns(ctx, box, eng)
        # пакеты задачи — первыми (локи выше — в общем порядке): 26.11 ревью — adcu (по алфавиту раньше rc) садился
        # до rc и пинился на старую сборку rc или уходил в «инфраструктуру»
        from orchestrator.core.services.facts import packages

        pkgs = set(packages().values())
        for repo in sorted(repos, key=lambda r: r not in pkgs):
            wt, branch, mr_ref = co[repo]
            if wt:
                land_repo(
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
    return results, box["sid"]


def _step_lines(ctx, steps: list[dict], co: dict, applied: dict, results: list[dict]) -> list[str]:
    """Шаги для хода правки: «#n (метка) [каталог/, ветка] что сделать | Тест». Нет чекаута / MR на паузе —
    статус в итог, шаг не в ход; правка прошлого прогона уже наложена — не в ход."""
    labels, lines = step_labels(steps), []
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
            f"#{n} ({labels.get(st.get('n', n), n)}) [{repo_dir(ctx, wt)}/, ветка {branch}] {st['action']}{hint}"
            f" | Тест: {st['test'] or '(подбери сам)'}"
        )
    return lines


def _overlap_lines(ctx, key: str, steps: list[dict], bases: dict) -> list[str]:
    """Файлы плана уже меняет другой мой невлитый MR — предупреждение в ход правки и строка мне."""
    clash = overlaps(ctx, key, steps, bases)
    if not clash:
        return []
    ctx.report(
        key,
        "пересечение плана с моими открытыми MR: " + "; ".join(c.lstrip("- ") for c in clash),
        once=f"task-overlap:{key}:{'|'.join(clash)}",
    )
    return [
        "",
        "ПЕРЕСЕЧЕНИЕ С МОИМИ ОТКРЫТЫМИ MR (эти файлы уже меняет другой невлитый MR — не делай его работу "
        "заново и не перетирай: нужное там уже есть — используй/дополни по нему; спорное — в skipped с "
        "причиной «пересекается с !N»):",
        *clash,
    ]


def _implement_turn(ctx, key: str, plan: dict, lines: list[str], box: dict, eng) -> dict:
    """Ход правки по всем шагам; box["sid"] ← сессия хода. → отчёт модели."""
    # 22.11 (ревью сессий): ход правки заново исследовал то, что план уже нашёл (история могла уйти в ротацию/
    # сжатие) — опорные факты плана (файлы, строки) — прямо в задание
    context = (
        prompts.block(
            "ОПОРНЫЕ ФАКТЫ ПЛАНА (файлы и строки уже найдены — целиком не перечитывай):\n"
            + str(plan.get("context") or "")[:6000]
        )
        if plan.get("context")
        else ""
    )
    data, box["sid"] = turn(
        ctx,
        prompts.render(
            "task.implement",
            tools=prompts.tools_note(resumed(eng, box["sid"])),
            key=key,
            steps="\n".join(lines),
            context=context,
        ),
        sid=box["sid"],
        agent=DEV,
        tag="implement",
        eng=eng,
    )
    return data


def _repair_turns(ctx, box: dict, eng):
    """→ (fix_red, fix_gate) для land_repo: один ход той же сессии (box["sid"]) на красную сборку / красный гейт AW."""

    def fix_red(repo, wt, why):
        """Красная сборка → ход «почини»: упавшие тесты и вывод из лога."""
        msg = prompts.render(
            "task.fix_red",
            repo=repo_dir(ctx, wt),
            repo_abs=wt,
            why=why,
            log=red_excerpt(last_build_log(repo)),
            log_path=last_build_log_path(repo) or "(нет)",
        )
        _, box["sid"] = turn(ctx, msg, sid=box["sid"], agent=DEV, tag="fixred", eng=eng)

    def fix_gate(repo, wt, why):
        """Гейт формулы AW до push красный → ход «доделай» (config/prompts/aw.md fix_gate)."""
        msg = prompts.render("aw.fix_gate", repo=repo_dir(ctx, wt), why=why)
        _, box["sid"] = turn(ctx, msg, sid=box["sid"], agent=DEV, tag="fixgate", eng=eng)

    return fix_red, fix_gate


_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z]{1,5})\b")


def overlaps(ctx, key: str, steps: list[dict], bases: dict | None = None) -> list[str]:
    """Файлы из шагов плана, которые уже меняет мой открытый MR той же репы (кроме MR этой задачи и базы, поверх
    которой задача и так строится) — кодом, не надеясь на модель: ADAS-52713 и LMB !150 оба переписывали
    ToPodHostLane в cpp/node/src/convert.cpp, хотя !150 был в блоке «ОТКРЫТЫЕ MR» промпта плана."""
    gl = ctx.services.gitlab
    try:
        mrs = gl.open_mrs()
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
                files = set(gl.changed_files(mid))
            except Exception:  # noqa: BLE001
                files = set()
            both = sorted(f for f in files if f in want or any(f.endswith("/" + w) for w in want))
            if both:
                out.append(f"- {mid} «{str(m.get('title', ''))[:80]}»: {', '.join(both[:6])}")
    return out
