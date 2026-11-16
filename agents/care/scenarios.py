"""Сценарии рутины по событиям, без чата (docs/assistant_plan.md, этап 3) — то, что 16.11 делалось руками.

1. Откат пина сабмодуля (пайплайн scenarios, по моим MR с новым head): MR меняет gitlink сабмодуля, и новый коммит
   СТАРШЕ, чем в target (линт-коммит в !2830 откатил fusa 8a186d918 → 15c4dec8a и снял хотфикс ADAS-54781).
   scenarios.pin_rollback: report (по умолч.) — «❗ к тебе» с командой; fix — сам вернуть gitlink как в target
   (коммит + push в ветку моего MR; значение — то, что уже в target, CI проверит).
2. «Падает у всех» (зовётся из fix_pipeline перед починкой красного CI): та же джоба красная в ≥ N других MR
   проекта (других авторов) — это не код этого MR (SysMetrics после a1b7817d: !2889, !2835, !2830). Кодер и
   перезапуски не нужны: одна сводка мне (раз в сутки на проект+джобу) и событие в карточку.
"""

from __future__ import annotations

import fnmatch
import json
import subprocess
import time

from ...core import ForEach, Produce, registry
from .. import work

COMMON_TTL = 30 * 60


# --- 2. падает у всех ----------------------------------------------------------------------------------------
def failing_elsewhere(ctx, gl, mr: dict, names: list[str]) -> dict[str, list[str]]:
    """Джобы из names, красные в последних пайплайнах других открытых MR проекта (не моих) → {джоба: [MR]}.
    Снимок по проекту кешируется в ledger на COMMON_TTL (на тик fix_pipeline — не десятки запросов)."""
    if not names or not hasattr(gl, "project_mrs") or not hasattr(gl, "jobs"):
        return {}
    key = f"ci.failing.{mr['project']}"
    try:
        snap = json.loads(ctx.ledger.get_state(key, "") or "{}")
    except ValueError:
        snap = {}
    if time.time() - snap.get("at", 0) > COMMON_TTL:
        failed: dict[str, list[list[str]]] = {}
        try:
            others = gl.project_mrs(mr["project"])[: int(ctx.settings.get("scenarios.common_scan_mrs", 20))]
        except Exception:  # noqa: BLE001
            others = []
        for m in others:
            try:
                jobs = gl.jobs(m["ref"])
            except Exception:  # noqa: BLE001
                continue
            for j in jobs:
                if j.get("status") == "failed" and not j.get("allow_failure"):
                    failed.setdefault(j["name"], []).append([m["ref"], m.get("author", "")])
        snap = {"at": time.time(), "failed": failed}
        if not ctx.dry_run:
            ctx.ledger.set_state(key, json.dumps(snap, ensure_ascii=False))
    out = {}
    me = mr.get("author", "")
    for name in names:
        refs = [ref for ref, author in snap.get("failed", {}).get(name, []) if ref != mr["id"] and author != me]
        if refs:
            out[name] = refs
    return out


def common_failure(ctx, gl, mr: dict, failed: list[str]) -> str:
    """Красные джобы MR, которые падают и у других (≥ scenarios.common_min других MR) → текст сводки; '' — нет."""
    need = int(ctx.settings.get("scenarios.common_min", 2))
    hits = {n: refs for n, refs in failing_elsewhere(ctx, gl, mr, failed).items() if len(refs) >= need}
    if not hits:
        return ""
    lines = [f"«{n}» красная ещё в {len(refs)} MR: {', '.join(r.rsplit('/', 1)[-1] for r in refs[:6])}"
             for n, refs in hits.items()]
    text = "падает у всех — не код этого MR: " + "; ".join(lines)
    day = time.strftime("%Y%m%d")
    for n in hits:
        ctx.report(mr, text, once=f"common:{mr['project']}:{n}:{day}")
    return text  # событие в карточку пишет ctx.report


# --- 1. откат пина сабмодуля ----------------------------------------------------------------------------------
def pin_rollbacks(ctx, gl, mr: dict) -> list[dict]:
    """Сабмодули, gitlink которых MR меняет на коммит СТАРШЕ, чем в target → [{path, project, mr_sha, target_sha}]."""
    if not hasattr(gl, "submodules") or not hasattr(gl, "changed_files"):
        return []
    try:
        changed = set(gl.changed_files(mr["id"]))
        if not changed:
            return []
        head = {s["path"]: s for s in gl.submodules(mr["project"], mr.get("sha") or mr["branch"])}
        base = {s["path"]: s for s in gl.submodules(mr["project"], mr.get("target") or "master")}
    except Exception:  # noqa: BLE001
        return []
    out = []
    for path, s in head.items():
        t = base.get(path)
        if path not in changed or not t or not s.get("sha") or s["sha"] == t.get("sha"):
            continue
        try:
            older = gl.is_ancestor(s.get("project") or t.get("project"), s["sha"], t["sha"])
        except Exception:  # noqa: BLE001
            continue
        if older:
            out.append({"path": path, "project": s.get("project", ""), "mr_sha": s["sha"], "target_sha": t["sha"]})
    return out


def _restore(ctx, mr: dict, rolls: list[dict]) -> bool:
    """Вернуть gitlink как в target: update-index → коммит → push в ветку моего MR (work.push)."""
    git = ctx.services.git
    wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
    if wt is None:
        return False
    for r in rolls:
        subprocess.run(["git", "-C", wt.path, "update-index", "--cacheinfo", f"160000,{r['target_sha']},{r['path']}"],
                       check=True, capture_output=True)
    paths = ", ".join(f"{r['path']} → {r['target_sha'][:9]}" for r in rolls)
    work.commit(ctx, wt, f"Restore submodule pins as in {mr.get('target') or 'master'}: {paths}\n\n"
                         "A later commit moved them back to older commits (dropping fixes that are in the target).")
    return bool(work.push(ctx, mr, wt, "restore submodule pins"))


@registry.agent("scenarios.select")
def select(ctx, _p):
    """Мои открытые MR с новым head (по сценарию — раз на head)."""
    gl = ctx.services.gitlab
    try:
        mrs = [m for m in (gl.open_mrs() if gl is not None else []) if m.get("mine")]
    except Exception:  # noqa: BLE001
        return []
    out = [m for m in mrs if m.get("sha") and not ctx.ledger.done("scenario.pins", f"{m['id']}@{m['sha']}")]
    ctx.log.info(f"scenarios: моих MR с новым head — {len(out)}")
    return out


@registry.agent("scenarios.check")
def check(ctx, mr: dict) -> dict:
    gl = ctx.services.gitlab
    rolls = pin_rollbacks(ctx, gl, mr)
    if not ctx.dry_run:
        ctx.ledger.mark("scenario.pins", f"{mr['id']}@{mr['sha']}")
    if not rolls:
        return {"mr": mr["id"], "rollbacks": 0}
    what = "; ".join(f"{r['path']}: {r['target_sha'][:9]} → {r['mr_sha'][:9]} (старше target)" for r in rolls)
    from ...core import autonomy

    # явная настройка scenarios.pin_rollback (report / fix) — как раньше; иначе рамки автономии (pin_rollback)
    mode = str(ctx.settings.get("scenarios.pin_rollback", "") or
               ("fix" if autonomy.does(ctx, "pin_rollback", owner=False) else "report"))
    allowed = [p for p in ctx.settings.get("scenarios.pin_rollback_fix_projects", ["*"]) or []]
    if mode == "fix" and any(fnmatch.fnmatch(mr["project"], p) for p in allowed):
        ok = _restore(ctx, mr, rolls)
        ctx.report(mr, f"вернул пины сабмодулей как в target: {what}" if ok else f"❗ к тебе: откат пина — {what}; "
                   "вернуть сам не смог (чекаут/push)", once=f"pins:{mr['id']}@{mr['sha']}")
        return {"mr": mr["id"], "rollbacks": len(rolls), "fixed": bool(ok)}
    cmd = " && ".join(f"git update-index --cacheinfo 160000,{r['target_sha']},{r['path']}" for r in rolls)
    ctx.report(mr, f"❗ к тебе: MR откатывает сабмодуль на коммит старше target — {what}. Вернуть: `{cmd}` и коммит",
               once=f"pins:{mr['id']}@{mr['sha']}")
    return {"mr": mr["id"], "rollbacks": len(rolls), "fixed": False}


@registry.agent("scenarios.report")
def report(ctx, results):
    results = [r for r in results if isinstance(r, dict)]
    n = sum(r.get("rollbacks", 0) for r in results)
    ctx.log.info(f"scenarios готово: MR {len(results)}, откатов пинов {n}")
    return {"mrs": len(results), "rollbacks": n}


scenarios = registry.pipeline(
    "scenarios",
    [Produce(lambda ctx: None), select, ForEach(check, on_error="collect"), report],
)
