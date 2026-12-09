"""MR стоял на другом MR (ветка поверх ветки), тот влили squash-ем → в ветке остались его старые коммиты.

09.12 lmb!202: стоял на lmb!201 (fix-pipeline вливал в него ветку !201), !201 влили в master squash-ем, GitLab
перенаправил !202 на master — в ветке исходные коммиты !201 и merge-коммит, в master их squash. GitLab: «Squashing
failed», хотя конфликтов нет; ребейз по коммитам упирался бы в них же. Чинится так: свой дифф ветки (от головы
влитого MR до головы ветки) — одним коммитом поверх свежего target, push с lease. Правила:
  * база — влитый MR той же репы в тот же target, чья голова есть среди коммитов MR и НЕ предок target (squash;
    влитое merge-коммитом ребейз переносит сам);
  * проверка — раз на head MR (ledger), без чекаута: коммиты MR и влитые MR — из API;
  * свой дифф не лёг на target чисто — ничего не пушим, к человеку; своих изменений нет — тоже к человеку;
  * сообщение и автор — первого своего коммита; push — с lease на голову, с которой начали.
"""

from __future__ import annotations

import os
import tempfile

from orchestrator.core.errors import SkipItem
from orchestrator.core.services.vcs.repo import discard, repo_lock
from orchestrator.core.services.vcs.run import git, git_ok
from orchestrator.agents.shared import land
from orchestrator.agents.shared.session import lockdir, session_key
from orchestrator.agents.ci.models import Outcome
from orchestrator.agents.ci.report import journal, to_human


def need_restack(ctx, gl, mr) -> dict:
    """Влитая squash-ем база в ветке MR → {base, tip, target}; нет — {}."""
    head = mr.get("sha", "")
    key = f"restack.checked.{mr['id']}@{head}"
    if not head or ctx.ledger.get_state(key, ""):
        return {}
    target = mr.get("target") or gl.default_branch(mr["project"])
    found = {}
    try:
        ours = set(gl.mr_commits(mr["id"]))
        for m in gl.project_mrs(mr["project"], "merged"):
            if m["target"] != target or not m["sha"] or m["sha"] not in ours or m["ref"] == mr["id"]:
                continue
            if gl.is_ancestor(mr["project"], m["sha"], target):
                continue  # влит merge-коммитом — его коммиты в target, ребейз справится
            found = {"base": m["ref"], "tip": m["sha"], "target": target}
            break
    except Exception as e:  # noqa: BLE001 — API не ответил: проверим на следующем прогоне
        ctx.log.info(f"{mr['id']}: проверка влитой базы не прошла ({type(e).__name__})")
        return {}
    if not found and not ctx.dry_run:
        ctx.ledger.set_state(key, "1")
    return found


def do_restack(ctx, gl, mr, arg: dict):
    from orchestrator.core.slots import session_chain

    ctx.log.info(f"{mr['id']}: база {arg['base']} влита squash-ем — пересобираю ветку на {arg['target']}")
    with session_chain(session_key(mr), lockdir(ctx)), repo_lock(lockdir(ctx), mr["project"]):
        done, note = restack_branch(ctx, mr, arg)
    if not ctx.dry_run:
        ctx.ledger.set_state(f"restack.checked.{mr['id']}@{mr.get('sha', '')}", "1")  # не повторять на этом head
    ctx.ledger.audit("fix_pipeline.restack", mr["id"], "ok" if done else "human", note[:80], run_id=ctx.run_id)
    journal(ctx, mr, "restack", f"{mr['id']}: {note}")
    if not done:
        to_human(ctx, mr, f"ветку после влитой {arg['base']} не пересобрал — {note}")
        raise SkipItem(f"{mr['id']}: {note}")
    ctx.report(mr, f"пересобрал на {arg['target']}: {note}, push")
    _forget_base(ctx, gl, mr, arg)
    return Outcome(mr["id"], "restack", pushed=not ctx.dry_run)


def _forget_base(ctx, gl, mr, arg: dict) -> None:
    """Описание MR после пересборки — без «поверх влитой базы»: 09.12 lmb!202 после ручной пересборки описание ещё
    говорило «MR идёт в ветку открытого !201» и «Поверх local_map_builder!201». Сбой — не беда: ветка уже верная."""
    from orchestrator.agents.autofix.describe import _update_description

    try:
        fresh = gl.get_mr(mr["id"]) or mr
        note = (
            f"{arg['base']} уже влит в {arg['target']}, ветка MR пересобрана прямо на {arg['target']}: убери то, что"
            f" MR идёт поверх / в ветку {arg['base']} (раздел о цепочке MR, «Поверх …», «вливать после …»);"
            " остальное не трогай"
        )
        _update_description(ctx, {**mr, **fresh}, [note], sid="")
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"{mr['id']}: описание после пересборки не поправил ({type(e).__name__})")


def restack_branch(ctx, mr, arg: dict) -> tuple[bool, str]:
    """→ (сделано, что). Свой дифф (tip..head) одним коммитом на target, push с lease."""
    gs = ctx.services.git
    wt = gs.prepared_checkout(mr["project"], mr.get("branch", "")) if gs else None
    if not wt:
        return False, "нет чекаута ветки MR"
    tsha = gs.fetch_ref(wt, arg["target"])
    iid = arg["base"].rsplit("!", 1)[-1]
    if not tsha or not gs.fetch_ref(wt, f"refs/merge-requests/{iid}/head"):  # ветку базы после мержа могли удалить
        return False, f"не зафетчились {arg['target']} / голова {arg['base']}"
    p, tip = wt.path, arg["tip"]
    head = git_ok(p, "rev-parse", "HEAD")
    own = git_ok(p, "rev-list", "--reverse", "--no-merges", f"{tip}..{head}").split()
    patch = git(p, "diff", "--binary", tip, head).stdout
    if not own or not patch.strip():
        return False, f"своих изменений поверх {arg['base']} нет — закрыть MR?"
    msg = git_ok(p, "log", "-1", "--format=%B", own[0]) or f"{mr.get('title', '')}"
    author = git_ok(p, "log", "-1", "--format=%an <%ae>", own[0])
    git(p, "reset", "-q", "--hard", tsha)
    fd, path = tempfile.mkstemp(suffix=".patch")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(patch)
        r = git(p, "apply", "--3way", "--index", path)
    finally:
        os.unlink(path)
    if r.returncode != 0 or git_ok(p, "diff", "--name-only", "--diff-filter=U"):
        git(p, "reset", "-q", "--hard", head)
        return False, f"свой дифф не лёг на {arg['target']} чисто: {(r.stderr or r.stdout).strip()[-200:]}"
    files = len(git_ok(p, "diff", "--cached", "--name-only").splitlines())
    c = git(p, "commit", "-q", "--no-verify", f"--author={author}", "-m", msg)
    if c.returncode != 0:
        git(p, "reset", "-q", "--hard", head)
        return False, f"коммит не прошёл: {(c.stderr or c.stdout).strip()[-200:]}"
    what = f"{len(own)} своих коммитов → один на {tsha[:9]} ({files} файлов); {arg['base']} влит squash-ем"
    res = land.push(ctx, mr, wt, "push restacked branch")
    if res is None:
        discard(p, wt.remote_sha)
        return True, f"(dry) {what}"
    if not res:
        return False, "push с lease отклонён (ветку двигали?)"
    return True, what
