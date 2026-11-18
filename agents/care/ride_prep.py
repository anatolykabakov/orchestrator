"""Подготовка наката заранее: работа (тикет) → один собранный коммит от master, который потом катится в ветку бота.

Работа — мои открытые MR одного тикета в любых репах (18.11: «пакет в своей репе как LMB, MR в adcu или кросс-репо —
во всех случаях одна ветка adcu со своими пакетами, один коммит»):
- MR adcu — его дифф squash'ем (conan.lock — не из MR: лок перегенерирует скрипт config/lock);
- MR пакета, который adcu пинует в conanfile, — пин опубликованной сборки MR `@atom/mr-N` (+ зависимые пины).

Готова к подготовке: MR не Draft, без конфликтов; adcu — пайплайн зелёный (AW-задача — ещё и гейт формулы);
пакет — сборка MR опубликована. Подготовка (задание ride.prepare): чекаут от master → squash / пины → land_check
(лок скриптом, стиль, сборка adcu + тесты) → один коммит `ADAS-N: <заголовок> (MR…)`, ref refs/orc-ride/prep/<тикет>.
Итог — карточка `ride.prep`: {sig (MR@head набора), sha, base, ok, why}. Пересборка — только когда меняется набор
heads. В ветку бота коммит переносит ride_bot (ride_pin.pick: cherry-pick, лок ветки, «чужое не тронуто», сборка
перед push).
"""

from __future__ import annotations

import re
import subprocess
import time

from ...core import ForEach, Produce, registry
from ...services import units
from ..inbox import queue

KIND = "ride.prepare"
REF = "refs/orc-ride/prep/"
_KEY = re.compile(r"[A-Z][A-Z0-9]+-\d+")


def _git(path: str, *a) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", path, *a], capture_output=True, text=True)


def works(ctx, conanfile: str) -> dict[str, dict]:
    """Мои готовые MR по работам: {тикет: {"adcu": MR|None, "pkgs": [{mr, refs}], "title"}}."""
    from ...services.aw_migration import PROJECT
    from ..inbox import ride_pin

    gl = ctx.services.gitlab
    names = ctx.settings.get("fix_pipeline.publish_jobs", ["publish", "cpp_publish"]) or []
    pinned = ride_pin.pinned(conanfile)
    out: dict[str, dict] = {}
    for m in gl.open_mrs(None) or []:
        if m.get("mine") is not True or m.get("draft") or m.get("has_conflicts"):
            continue
        status = (m.get("pipeline") or {}).get("status", "")
        found = _KEY.search(f"{m.get('title', '')} {m.get('branch', '')}")
        key = found.group(0) if found else m["id"]
        w = out.setdefault(key, {"adcu": None, "pkgs": [], "title": ""})
        if m["project"] == PROJECT:
            aw = units.get(ctx.ledger, key, "aw") or {}
            if status == "success" and (not aw or aw.get("gate") == "green"):
                w["adcu"], w["title"] = m, m.get("title", "")
            else:
                w["blocked"] = f"{m['id'].rsplit('/', 1)[-1]}: " + (
                    "гейт формулы не зелёный" if aw and aw.get("gate") != "green" else f"пайплайн {status or '—'}"
                )
            continue
        if status not in ("success", "manual") or not getattr(gl, "published", None):
            continue
        refs = [p["ref"] for p in gl.published(m["id"], names) if ride_pin._name(p["ref"]) in pinned]
        if refs:
            w["pkgs"].append({"mr": m, "refs": refs})
            w["title"] = w["title"] or m.get("title", "")
    # работа без готового — не работа; MR adcu не готов — вся работа ждёт (пины без кода ноды не катаем)
    return {k: w for k, w in out.items() if (w["adcu"] or w["pkgs"]) and not w.get("blocked")}


def mrs_of(w: dict) -> list[dict]:
    return ([w["adcu"]] if w.get("adcu") else []) + [p["mr"] for p in w.get("pkgs") or []]


def sig(w: dict) -> str:
    """Набор heads работы: подготовка устарела, когда он сменился."""
    return ",".join(sorted(f"{m['id']}@{str(m.get('sha', ''))[:12]}" for m in mrs_of(w)))


def refs_of(w: dict) -> list[str]:
    return [r for p in w.get("pkgs") or [] for r in p["refs"]]


def prepared(ctx, key: str, w: dict) -> dict:
    """Свежая зелёная подготовка работы (sig совпал) → карточка prep, иначе {}."""
    prep = (units.get(ctx.ledger, key, "ride") or {}).get("prep") or {}
    return prep if prep.get("ok") and prep.get("sig") == sig(w) else {}


def clashes(ws: dict[str, dict]) -> dict[str, list[str]]:
    """Один пакет в нескольких работах (LMB !182 в ADAS-52713 и !150 в ADAS-52774): в ветке один пин → {пакет: [тикеты]}."""
    from ..inbox import ride_pin

    by: dict[str, set] = {}
    for key, w in ws.items():
        for r in refs_of(w):
            by.setdefault(ride_pin._name(r), set()).add(key)
    return {n: sorted(ks) for n, ks in by.items() if len(ks) > 1}


def queue_prepare(ctx, key: str, w: dict) -> int | None:
    return queue.enqueue(ctx, KIND, f"{key}@{sig(w)}", {"key": key, "work": w})


def _save(ctx, key: str, prep: dict) -> None:
    card = units.get(ctx.ledger, key, "ride") or {}
    units.put(ctx.ledger, key, "ride", {**card, "prep": {**prep, "at": time.time()}}, dry=ctx.dry_run)


@queue.handler(KIND)
def run_prepare(ctx, p: dict) -> dict:
    """Ветка подготовки от master: squash MR adcu + пины пакетов → land_check (лок, стиль, сборка) → один коммит."""
    from ...services.aw_migration import PROJECT
    from ...services.repo import git_authurl, git_net, land_check, repo_lock
    from ..inbox import ride_pin
    from ..taskctx import lockdir

    key, w = p["key"], p["work"]
    s, mrs = sig(w), [m["id"].rsplit("/", 1)[-1] for m in mrs_of(w)]
    git = ctx.services.git
    if not git:
        return {"refused": "нет git-сервиса"}

    def fail(why: str) -> dict:
        _save(ctx, key, {"ok": False, "sig": s, "why": why, "mrs": mrs})
        ctx.report(key, f"❗ к тебе: подготовка наката {key} ({', '.join(mrs)}) красная: {why[:300]}", once=f"prep:{key}:{s}")
        return {"refused": why}

    with repo_lock(lockdir(ctx), PROJECT):
        wt = git.worktree_at_branch(PROJECT, "master", "master", name=f"ride-prep-{key}")
        if not wt:
            return fail("чекаут master не получился")
        with git.temporary(wt):
            base = _git(wt.path, "rev-parse", "HEAD").stdout.strip()
            if w.get("adcu"):
                iid = w["adcu"]["iid"]
                remote = git_authurl(ctx.services.gitlab, PROJECT) or "origin"
                spec = f"+refs/merge-requests/{iid}/head:refs/orc-ride/mr-{iid}"
                f = git_net(["git", "-C", wt.path, "fetch", "-q", remote, spec], log=ctx.log, what=f"fetch !{iid}")
                if f.returncode != 0:
                    return fail(f"ветку MR !{iid} не получил")
                if _git(wt.path, "merge", "--squash", f"refs/orc-ride/mr-{iid}").returncode != 0:
                    _git(wt.path, "reset", "-q", "--hard", base)
                    return fail(f"!{iid} не сливается с master без конфликтов — сначала ребейз MR")
                _git(wt.path, "checkout", base, "--", ride_pin.LOCK)  # лок — скриптом (land_check), не из MR
            if refs_of(w):
                r = ride_pin.apply_pins(wt.path, refs_of(w))
                if "refused" in r:
                    _git(wt.path, "reset", "-q", "--hard", base)
                    return fail("пины: " + r["refused"])
            why = land_check(ctx.settings, PROJECT, wt.path, ctx.log)  # лок скриптом → стиль → сборка + тесты
            if why:
                return fail(why)
            _git(wt.path, "add", "-A")
            title = re.sub(rf"^\s*{re.escape(key)}\s*[:\-—]\s*", "", w.get("title", "")).strip() or key
            msg = f"{key}: {title} ({', '.join(mrs)})"
            if refs_of(w):
                msg += "\n\nПины: " + ", ".join(refs_of(w))
            c = _git(wt.path, "commit", "--no-verify", "-q", "-m", msg)
            if c.returncode != 0:
                return fail("коммит не прошёл: " + (c.stderr or c.stdout)[:200])
            sha = _git(wt.path, "rev-parse", "HEAD").stdout.strip()
            _git(wt.path, "update-ref", REF + key, sha)  # коммит живёт после удаления worktree
    _save(ctx, key, {"ok": True, "sig": s, "sha": sha, "base": base, "mrs": mrs, "refs": refs_of(w), "msg": msg})
    ctx.report(key, f"накат {key}: подготовлено и собрано от master — {', '.join(mrs)} ({sha[:9]}), ждёт поста бота")
    return {"ok": True, "sha": sha}


# --- джоба ride-prep: готовые работы — подготовить заранее, пока нет поста ---------------------------------------


@registry.agent("ride_prep.poll")
def poll(ctx, _p):
    from . import ride_bot

    ws = works(ctx, ride_bot.master_conanfile(ctx))
    busy = {w["key"] for st in ("queued", "running") for w in ctx.ledger.work_items(st) if w["kind"] == KIND}
    out = []
    for key, w in ws.items():
        prep = (units.get(ctx.ledger, key, "ride") or {}).get("prep") or {}
        if prep.get("sig") == sig(w) or any(b.startswith(key + "@") for b in busy):
            continue  # этот набор heads уже готовили (зелёный или красный — красный ждёт новых коммитов)
        out.append({"key": key, "work": w})
    return out


@registry.agent("ride_prep.one")
def one(ctx, item: dict) -> dict:
    wid = queue_prepare(ctx, item["key"], item["work"])
    return {"key": item["key"], "queued": bool(wid)}


@registry.agent("ride_prep.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"ride_prep: работ к подготовке {len(results)}")
    return {"queued": [r["key"] for r in results if r.get("queued")]}


ride_prep = registry.pipeline("ride_prep", [Produce(lambda ctx: None), poll, ForEach(one, on_error="collect"), report])
