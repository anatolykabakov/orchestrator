"""Чекауты задачи: ветка шага (MR задачи / новая orc/<тикет> / поверх открытого MR), база цепочки, правила репы,
патч прошлого прогона на чистый чекаут."""

from __future__ import annotations
import re
from orchestrator.core.services.vcs.repo import discard
from orchestrator.core.services.vcs.repo import ensure_repo, fresh_worktree
from orchestrator.core.services.vcs.repo import git_out as _git
from orchestrator.core.services.vcs.repo import git as run_git


def stack_base(ctx, repo: str, steps: list[dict]) -> dict:
    """База цепочки для репы: шаг плана с base="group/proj!N" и base_uses (что берёт из того MR) — мой открытый MR
    той же репы → {id, branch, web_url}; иначе {} (ветка от дефолтной). Задачи одной цепочки (ADAS-54815…18) — веткой
    поверх ветки. Без base_uses — нет: 08.12 ADAS-56112 встала поверх !3047 (ADAS-52487) только из-за тех же строк
    atomApptoCAN_node.cpp, и adcu_soc_sw!3070 ушёл в чужую ветку, хотя ничего из неё не брал."""
    step = next((st for st in steps if st.get("repo") == repo and st.get("base")), None)
    if not step:
        return {}
    ref = step["base"]
    if not str(step.get("base_uses") or "").strip():
        ctx.log.info(f"{repo}: база {ref} без base_uses (что берём из того MR) — ветка от дефолтной")
        return {}
    gl = ctx.services.gitlab
    try:
        m = gl.get_mr(ref)
    except Exception:  # noqa: BLE001
        m = None
    if not m or m.get("project") != repo or not m.get("mine", True) or m.get("state", "opened") != "opened":
        ctx.log.info(f"{repo}: база {ref} не годится (не открыт / не мой / другая репа) — ветка от дефолтной")
        return {}
    return {"id": m["id"], "branch": m.get("branch", ""), "web_url": m.get("web_url", "")}


def repo_style(ctx, repo: str) -> dict:
    """Формат коммита/MR и ветки по правилам репы (settings repo_style.<репа>: commit, branch) — appware требует
    `[ADAS-N]: …` и ветку `ADAS-N/topic` (docs/code-style.md), демон писал всем `ADAS-N: …` и `orc/ADAS-N`."""
    style = (ctx.settings.get("repo_style", {}) or {}).get(repo) or {}
    return {"commit": style.get("commit") or "{key}: {title}", "branch": style.get("branch") or "orc/{key}"}


def _slug(text: str, n: int = 32) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:n].rstrip("-")


def _checkout(ctx, key: str, repo: str, base_branch: str = "", new_mr: str = "", topic: str = ""):
    """Ветка шага: MR задачи в репе → его ветка; иначе новая orc/<тикет> от base_branch (цепочка поверх открытого
    MR) или от дефолтной. new_mr (заголовок) — просят отдельный MR: новая ветка (от base_branch, если план строит
    поверх MR, иначе от дефолтной), открытый MR задачи не трогаем. MR задачи на ручной паузе — не правим: → (None, "", "hold:<id>"). → (wt, branch, mr_ref).
    """
    from orchestrator.agents.shared import hold as holds

    gl = ctx.services.gitlab
    # только МОЙ открытый MR задачи: MR коллеги с тем же ключом — не наша ветка, правка туда не идёт
    # (docs/safety.md; ревью кода, H5) — тогда своя ветка orc/<тикет>
    existing = [
        m for m in (gl.mrs_for_ticket(key, repo)) if m.get("mine", True) and m.get("state", "opened") == "opened"
    ]
    main_branch = repo_style(ctx, repo)["branch"].format(
        key=re.sub(r"[^A-Za-z0-9._-]+", "-", key).strip("-"), topic=_slug(topic) or "change"
    )
    tail = ("-" + re.sub(r"[^a-z0-9]+", "-", new_mr.lower()).strip("-")[:24]) if new_mr else ""
    branch = (main_branch + tail)[:64].rstrip("-")

    def iid(m):
        n = str(m.get("id", "")).rsplit("!", 1)[-1]
        return int(n) if n.isdigit() else 0

    # 27.11 (ревью): отдельный MR (ветка orc/<KEY>-<хвост>) — не MR задачи: GitLab отдаёт новые первыми, и правки
    # задачи уходили в отдельный MR; повторный new_mr — в свой же MR, а не новой веткой от базы (push отклонялся)
    mine = (
        [m for m in existing if m.get("branch") == branch]
        if new_mr
        else (
            sorted(
                [m for m in existing if not str(m.get("branch", "")).startswith(main_branch + "-")] or existing, key=iid
            )
        )
    )
    if mine:
        # 23.11 appware!376: «отдельный MR» ушёл коммитом в открытый MR задачи, стоявший на ручной паузе
        if holds.get(ctx, mine[0]["id"]):
            return None, "", f"hold:{mine[0]['id']}"
        branch = mine[0]["branch"]
        return ensure_repo(ctx.settings, gl, repo, branch, ctx.log), branch, mine[0]["id"]
    # 27.11 ADAS-55590: шаг rc с base rc!1 и new_mr ушёл веткой от пустого master — base плана (stack_base: мой
    # открытый MR той же репы) не сбрасываем; в открытый MR задачи new_mr не коммитит и так (existing выше)
    # аудит 28.11: ветка orc/<KEY> уже есть на GitLab, а открытого MR нет — новая ветка от базы с тем же именем
    # отвергалась push'ем каждый прогон. Ветка без единого MR (push прошёл, create_mr упал) — продолжаем её, MR создаст
    # push_branch_mr; у ветки был MR (влит/закрыт) — её коммиты не наши: новое имя с суффиксом
    if gl.branch_sha(repo, branch):
        history = gl.mrs_of_branch(repo, branch)
        if history == []:
            return ensure_repo(ctx.settings, gl, repo, branch, ctx.log), branch, ""
        base_name = branch
        for n in range(2, 10):
            branch = f"{base_name[:60]}-{n}"
            if not gl.branch_sha(repo, branch):
                break
    wt = fresh_worktree(ctx.settings, gl, repo, base_branch or gl.default_branch(repo), branch, ctx.log)
    return wt, branch, ""


def discard_worktree(wt):
    discard(wt, "HEAD")


def apply_saved(steps: list[dict], co: dict) -> dict[str, str]:
    """Продолжение: сохранённый патч правки прошлого прогона (шаги репы с одним патчем) — на чистый чекаут, без модели.
    → {репа: патч} для легших; не лёг — чекаут как был, шаг уйдёт модели с подсказкой."""
    applied = {}
    for repo in {st["repo"] for st in steps}:
        patches = {st.get("patch") for st in steps if st["repo"] == repo}
        wt = co[repo][0]
        if len(patches) != 1 or not next(iter(patches)) or not wt or _git(wt, "status", "--porcelain").strip():
            continue
        patch = next(iter(patches))
        r = run_git(wt, "apply", "--index", patch)
        if r.returncode == 0:
            applied[repo] = patch
        else:
            discard_worktree(wt)
    return applied


def repo_checkout(ctx, key: str, repo: str, steps: list[dict], base: dict):
    """Чекаут ветки задачи в репе → (wt, ветка, MR | 'hold:<MR>' | '')."""
    mine = [s for s in steps if s["repo"] == repo]
    return _checkout(
        ctx,
        key,
        repo,
        base.get("branch", ""),
        next((s.get("title") or "new" for s in mine if s.get("new_mr")), ""),
        topic=next((s.get("title") or s.get("action", "") for s in mine), ""),
    )
