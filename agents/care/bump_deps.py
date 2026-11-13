"""bump_deps — шаг fix_pipeline: свежий пакет из моего MR → обновить пин в связанных MR.

Источник: мои открытые MR, у которых в последнем пайплайне прошла джоба публикации
(`fix_pipeline.publish_jobs`, деф. publish / cpp_publish) — ссылка на пакет из лога conan upload
(`ldw/0.2.0-4-g01f9150@atom/mr-29`). Читается один раз на head MR (кэш в ledger).

Пин на сборку MR (`navigation/…@atom/mr-254`) ведётся по самому каналу, кто бы ни был автором MR-источника
(проект — `fix_pipeline.packages`): открыт → его последняя публикация на head, новее пина — поднять;
влит → стабильный пакет тега (тег и пайплайн тега — человек), пока его нет — строка в канал и ждём.

Связь моего MR-источника с потребителем (свежая сборка ещё не в пине):
- по пину — в conanfile.py уже стоит канал этого MR (`navigation/…@atom/mr-254`);
- по тикету — тот же ADAS-NNNNN в ветке/заголовке и пакет есть в conanfile.py (stable → сборка MR);
  выключается `fix_pipeline.bump_by_ticket: false`.
Только вперёд по версии (тег, затем число коммитов после тега); одна попытка на (MR, пакет).

Применение — без модели: замена пина в conanfile.py → перегенерация lock (config/lock/<repo>.sh) →
коммит «Bump …» → push. Сборку проверяет CI нового head; fix_pipeline дальше ведёт MR как обычно.
"""

from __future__ import annotations

import json
import os
import re

from ...core.errors import SkipItem
from ...services import lock_update
from ...services.repo import discard
from ...services.bump import drop_from_lock, is_forward, pins, replace_pin, split_ref, version_key
from ...core.context import mr_short as _short
from .. import work
from ..taskctx import parent_ticket

CONANFILES = ("conan/conanfile.py", "conanfile.py")
_RUN_CACHE: dict[str, list[dict]] = {}




def fresh_packages(ctx) -> list[dict]:
    """Пакеты, опубликованные моими открытыми MR (на их текущем head). Раз на прогон."""
    if ctx.run_id in _RUN_CACHE:
        return _RUN_CACHE[ctx.run_id]
    gl = ctx.services.gitlab
    names = ctx.settings.get("fix_pipeline.publish_jobs", ["publish", "cpp_publish"]) or []
    out = []
    if getattr(gl, "published", None):
        for m in gl.open_mrs(None):
            if not m.get("mine", True):
                continue
            key = f"bump.pub.{m['id']}@{m.get('sha', '')[:12]}"
            cached = ctx.ledger.get_state(key, "") if hasattr(ctx.ledger, "get_state") else ""
            pubs = json.loads(cached) if cached else gl.published(m["id"], names)
            if pubs and not cached and not ctx.dry_run:
                ctx.ledger.set_state(key, json.dumps(pubs))
            for p in pubs:
                out.append({**p, "producer": m})
    _RUN_CACHE.clear()
    _RUN_CACHE[ctx.run_id] = out
    return out


def _conanfile(ctx, mr) -> tuple[str, str]:
    gl = ctx.services.gitlab
    for path in CONANFILES:
        txt = gl.raw_file(mr["project"], path, mr.get("branch", "")) if getattr(gl, "raw_file", None) else ""
        if txt:
            return path, txt
    return "", ""


def _source_pubs(ctx, src: str, sha: str, names) -> list[dict]:
    """Публикации MR-источника на его head (из лога conan upload). Лог читается раз на head (ledger)."""
    key = f"bump.pub.{src}@{sha[:12]}"
    cached = ctx.ledger.get_state(key, "") if sha and hasattr(ctx.ledger, "get_state") else ""
    if cached:
        return json.loads(cached)
    pubs = ctx.services.gitlab.published(src, names)
    if pubs and sha and not ctx.dry_run:
        ctx.ledger.set_state(key, json.dumps(pubs))
    return pubs


def _pinned(ctx, mr, path: str, text: str, changed: set) -> list[dict]:
    """Пины на сборку MR (`@atom/mr-N`) — по MR-источнику, любой автор. Открыт: его свежая публикация
    (новее пина, тот же канал) → поднять. Влит: стабильный пакет из тега, если вышел; тег ставит и
    пайплайн тега запускает человек — пока пакета нет, одна строка в канал и ждём."""
    gl = ctx.services.gitlab
    packages = ctx.settings.get("fix_pipeline.packages", {}) or {}
    if not getattr(gl, "mr_state", None):
        return []
    names = ctx.settings.get("fix_pipeline.publish_jobs", ["publish", "cpp_publish"]) or []
    out = []
    for name, project in packages.items():
        for old_ver, old_chan in pins(text, name):
            m = re.fullmatch(r"atom/mr-(\d+)", old_chan)
            if not m:
                continue
            src = f"{project}!{m.group(1)}"
            st = gl.mr_state(project, int(m.group(1)))
            if st["state"] == "closed":
                ctx.report(mr, f"❗ к тебе: {name} пинится на сборку закрытого без мержа {_short(src)}",
                           once=f"bump-closed:{mr['id']}:{src}")
                continue
            if st["state"] == "opened":
                pub = next((p for p in _source_pubs(ctx, src, st.get("sha", ""), names)
                            if split_ref(p["ref"])[0] == name and split_ref(p["ref"])[2] == old_chan), None)
                if not pub:
                    continue  # публикации на head ещё нет (пайплайн идёт / упал) — ждём
                _, new_ver, new_chan = split_ref(pub["ref"])
                if (new_ver, new_chan) == (old_ver, old_chan):
                    continue  # уже стоит
                if not is_forward(old_ver, new_ver):
                    ctx.log.info(f"{mr['id']}: {name} {old_ver}@{old_chan} → {pub['ref']} не вперёд — не трогаю")
                    continue
                if ctx.ledger.done("bump", f"{mr['id']}:{pub['ref']}"):
                    continue
                out.append({"name": name, "old_ver": old_ver, "old_chan": old_chan, "ref": pub["ref"],
                            "new_ver": new_ver, "new_chan": new_chan, "why": f"новая сборка {_short(src)}",
                            "path": path, "producer": src, "job_url": pub.get("job_url", "")})
                break
            if st["state"] != "merged" or not st["merge_sha"]:
                continue
            if name not in changed:  # пин не из этого MR — его ведёт тот, кто поставил
                continue
            b = _to_release(ctx, mr, name, project, old_ver, old_chan, path, src, [st["merge_sha"]], names,
                            notag=True)
            if b:
                out.append(b)
                break
    return out



_BUILD_SHA = re.compile(r"(?:-g|^\d+(?:\.\d+)*-)([0-9a-f]{7,40})$")


def _changed(ctx, mr, path: str, text: str) -> set:
    """Пакеты, чьи пины этот MR поменял в conanfile — относительно точки ответвления от target (как дифф
    MR в GitLab), а не текущего target: отставший MR иначе «меняет» всё, что ушло вперёд в target (!2751)."""
    gl = ctx.services.gitlab
    ref = (gl.mr_base_sha(mr["id"]) if getattr(gl, "mr_base_sha", None) else "") or mr.get("target") or ""
    base = gl.raw_file(mr["project"], path, ref) if ref and getattr(gl, "raw_file", None) else ""
    packages = ctx.settings.get("fix_pipeline.packages", {}) or {}
    return {n for n in packages if pins(text, n) != pins(base or "", n)}


def _to_release(ctx, mr, name, project, old_ver, old_chan, path, src, shas, names, notag=False):
    """Сборка (коммиты shas) вошла в вышедший тег пакета → бамп на самый новый опубликованный тег.
    Самый новый ещё публикуется — ждём его; без публикации/упала — строка в канал, берём предыдущий."""
    gl = ctx.services.gitlab
    found = set()
    for sha in shas:
        found.update(gl.tags_containing(project, sha) if sha else [])
    tags = sorted(found, key=lambda t: version_key(t.lstrip("v")) or ((-1,), 0), reverse=True)
    if not tags:
        if notag:
            ctx.report(mr, f"{_short(src)} влит, стабильного тега с ним ещё нет — {name} стоит на сборке MR",
                       once=f"bump-notag:{mr['id']}:{src}")
        return None
    tag, pub, ref = "", {}, ""
    for i, t in enumerate(tags):
        p = gl.tag_published(project, t, names)
        r = next((x for x in p.get("refs") or [] if split_ref(x)[0] == name), "")
        if p["status"] == "success" and r:
            tag, pub, ref = t, p, r
            break
        if p["status"] == "running" and i == 0:
            return None  # пайплайн самого нового тега идёт — ждём его
        if p["status"] == "failed":
            ctx.report(mr, f"❗ к тебе: публикация {name} по тегу {t} упала {p.get('job_url', '')}",
                       once=f"bump-tagfail:{mr['id']}:{src}:{t}")
        elif p["status"] == "none" and i == 0:
            ctx.report(mr, f"тег {t} с {_short(src)} есть, но пакет {name} не опубликован — "
                           f"запусти пайплайн тега", once=f"bump-notpub:{mr['id']}:{src}:{t}")
    if not ref:
        return None
    _, new_ver, new_chan = split_ref(ref)
    # тег содержит сборку — это вперёд, даже если её версию не разобрать («0.0.0-c49da6ad»)
    if version_key(old_ver) is not None and not is_forward(old_ver, new_ver):
        return None
    if ctx.ledger.done("bump", f"{mr['id']}:{ref}"):
        return None
    return {"name": name, "old_ver": old_ver, "old_chan": old_chan, "ref": ref, "new_ver": new_ver,
            "new_chan": new_chan, "why": f"{_short(src)} вошёл в тег {tag}" if "!" not in src
            else f"{_short(src)} влит, тег {tag}", "path": path, "producer": src, "job_url": pub.get("job_url", "")}


def _released_builds(ctx, mr, path: str, text: str, changed: set, taken: set) -> list[dict]:
    """Пины этого MR на сборки не из канала MR (atom/temp, atom/dev, …): коммит сборки из версии
    (`…-g<hash>`, `0.0.0-<hash>`) вошёл в вышедший тег пакета → самый новый опубликованный тег."""
    gl = ctx.services.gitlab
    packages = ctx.settings.get("fix_pipeline.packages", {}) or {}
    names = ctx.settings.get("fix_pipeline.publish_jobs", ["publish", "cpp_publish"]) or []
    out = []
    for name in sorted(changed - taken):
        project = packages.get(name)
        for old_ver, old_chan in pins(text, name):
            if old_chan == "atom/stable" or re.fullmatch(r"atom/mr-\d+", old_chan):
                continue  # релиз уже / канал MR ведёт _pinned
            m = _BUILD_SHA.search(old_ver)
            if not (project and m):
                continue
            shas = [m.group(1)]
            # ветку MR переписали перед вливанием (navigation!394): коммита сборки в теге нет — берём
            # merge-коммит влитого MR, в который сборка входила
            if not any(gl.tags_containing(project, x) for x in shas) and getattr(gl, "commit_mrs", None):
                shas += [c["merge_sha"] for c in gl.commit_mrs(project, m.group(1))
                         if c["state"] == "merged" and c["merge_sha"]]
            b = _to_release(ctx, mr, name, project, old_ver, old_chan, path, f"{name} {old_ver}@{old_chan}",
                            shas, names)
            if b:
                out.append(b)
                taken.add(name)
                break
    return out


_RC = re.compile(r"^(\d+(?:\.\d+)+)-rc[.\-]?\d+$")


def _release(ctx, mr, path: str, text: str, taken: set) -> list[dict]:
    """Пин на релиз-кандидат (`appware/2.7.0-rc.2@atom/stable`) → финальный релиз, когда его тег
    (`v2.7.0` / `2.7.0`) вышел и пайплайн тега опубликовал `<пакет>/2.7.0@<тот же канал>`. Тег и его
    пайплайн — человек; пока пакета нет — ждём молча, упала публикация — одна строка в канал."""
    gl = ctx.services.gitlab
    if not getattr(gl, "tag_published", None):
        return []
    packages = ctx.settings.get("fix_pipeline.packages", {}) or {}
    names = ctx.settings.get("fix_pipeline.publish_jobs", ["publish", "cpp_publish"]) or []
    out = []
    for name, project in packages.items():
        if name in taken:
            continue
        for old_ver, old_chan in pins(text, name):
            m = _RC.match(old_ver)
            if not m or re.fullmatch(r"atom/mr-\d+", old_chan):
                continue
            final = m.group(1)
            want = f"{name}/{final}@{old_chan}"
            if ctx.ledger.done("bump", f"{mr['id']}:{want}"):
                continue
            for tag in (f"v{final}", final):
                pub = gl.tag_published(project, tag, names)
                if pub["status"] == "success" and want in pub["refs"]:
                    out.append({"name": name, "old_ver": old_ver, "old_chan": old_chan, "ref": want,
                                "new_ver": final, "new_chan": old_chan, "why": f"вышел релиз {name} {tag}",
                                "path": path, "producer": f"{project}@{tag}", "job_url": pub.get("job_url", "")})
                    taken.add(name)
                    out += _requires(ctx, mr, path, text, name, final, project, tag, taken)
                    break
                if pub["status"] == "failed":
                    ctx.report(mr, f"❗ к тебе: публикация {name} по тегу {tag} упала {pub.get('job_url', '')}",
                               once=f"bump-relfail:{mr['id']}:{name}:{tag}")
                    break
                if pub["status"] == "running":
                    break  # пайплайн тега идёт — ждём
            break
    return out


def _requires(ctx, mr, path: str, text: str, name: str, ver: str, project: str, ref: str,
              taken: set) -> list[dict]:
    """Зависимости, которых требует новая версия пакета: её conanfile на `ref` (тег релиза) пинит
    пакет, который пинит и MR, — версией новее, чем в MR → бамп в том же коммите. Иначе conan не
    найдёт бинарь под старую зависимость, соберёт пакет из исходников и упадёт (adcu !2875/!2841:
    appware 2.7.0 требует adas-spec 1.26.3, в MR — 1.25.1 → `NodeHealth::add_thread_pools`)."""
    gl = ctx.services.gitlab
    ptext = ""
    for p in ("conan/conanfile.py", "conanfile.py"):
        try:
            ptext = gl.raw_file(project, p, ref) or ""
        except Exception:  # noqa: BLE001 — нет файла по этому пути / сеть: просто без сопутствующих
            ptext = ""
        if ptext:
            break
    out = []
    for dep in ctx.settings.get("fix_pipeline.packages", {}) or {}:
        if dep in taken or dep == name:
            continue
        need = pins(ptext, dep)
        have = pins(text, dep)
        if not need or not have:
            continue
        new_ver, new_chan = need[0]
        for old_ver, old_chan in have:
            if not is_forward(old_ver, new_ver):
                continue  # в MR не старее — не трогаем
            out.append({"name": dep, "old_ver": old_ver, "old_chan": old_chan,
                        "ref": f"{dep}/{new_ver}@{new_chan}", "new_ver": new_ver, "new_chan": new_chan,
                        "why": f"требует {name} {ver}", "path": path, "producer": f"{project}@{ref}",
                        "job_url": ""})
            taken.add(dep)
            break
    return out


def _submodules(ctx, mr, taken: set) -> list[dict]:
    """Ссылки на сабмодули (`fix_pipeline.submodules` — проекты), которые стоят на коммите открытого MR
    в репе сабмодуля, а его ветка ушла вперёд → поднять ссылку на голову ветки (adcu !2841: atom_addon
    стоял на 4e93fa28, а в atom_addon!334 появились правки). Коммит уже в target сабмодуля (master и т.п.)
    — не трогаем: это не «ветка MR», под неё подходит любой MR. Кандидатов несколько — молчим, человеку
    виднее. Назад и вбок не двигаем: новая голова — потомок текущей ссылки."""
    allowed = set(ctx.settings.get("fix_pipeline.submodules", []) or [])
    gl = ctx.services.gitlab
    if not allowed or not getattr(gl, "submodules", None):
        return []
    out = []
    for sm in gl.submodules(mr["project"], mr.get("branch", "")):
        if sm["project"] not in allowed or sm["path"] in taken:
            continue
        cur, cands = sm["sha"], []
        for m in gl.project_mrs(sm["project"]):
            if not m["sha"] or m["sha"] == cur:
                continue
            if gl.is_ancestor(sm["project"], cur, m["sha"]) and not gl.is_ancestor(sm["project"], cur, m["target"]):
                cands.append(m)
        if len(cands) != 1:
            if cands:
                ctx.log.info(f"{mr['id']}: {sm['path']} @{cur[:8]} — в нескольких MR ({', '.join(c['ref'] for c in cands)}), не трогаю")
            continue
        m = cands[0]
        ref = f"{sm['path']}@{m['sha'][:12]}"
        if ctx.ledger.done("bump", f"{mr['id']}:{ref}"):
            continue
        out.append({"kind": "submodule", "name": sm["path"], "old_ver": cur[:8], "old_chan": "",
                    "new_ver": m["sha"][:8], "new_chan": "", "ref": ref, "sha": m["sha"],
                    "sub_project": sm["project"], "branch": m["branch"], "why": f"обновился {_short(m['ref'])}",
                    "path": sm["path"], "producer": m["ref"], "job_url": ""})
        taken.add(sm["path"])
    return out


_PLAN_CACHE: dict[tuple, list] = {}


def plan(ctx, mr) -> list[dict]:
    """Что поднять в MR: [{name, old_ver, old_chan, ref, new_ver, new_chan, why, producer, job_url}].
    Свежая сборка моего открытого MR (пин на его канал / тот же тикет) и стабильный пакет влитого.
    Раз на (прогон, MR, head): отбор MR и сам шаг fix_pipeline не читают conanfile дважды."""
    key = (ctx.run_id, mr["id"], mr.get("sha", ""))
    if key not in _PLAN_CACHE:
        if len(_PLAN_CACHE) > 500:
            _PLAN_CACHE.clear()
        _PLAN_CACHE[key] = _plan(ctx, mr)
    return [b for b in _PLAN_CACHE[key] if not ctx.ledger.done("bump", f"{mr['id']}:{b['ref']}")]


def _plan(ctx, mr) -> list[dict]:
    path, text = _conanfile(ctx, mr)
    subs = _submodules(ctx, mr, set())
    if not text:
        return subs
    changed = _changed(ctx, mr, path, text)
    out = subs + _pinned(ctx, mr, path, text, changed)
    taken = {b["name"] for b in out}
    out += _release(ctx, mr, path, text, taken)
    out += _released_builds(ctx, mr, path, text, changed, taken)
    pkgs = [p for p in fresh_packages(ctx) if p["producer"]["id"] != mr["id"]]
    ticket = parent_ticket(mr)
    by_ticket = ctx.settings.get("fix_pipeline.bump_by_ticket", True)
    for p in pkgs:
        name, new_ver, new_chan = split_ref(p["ref"])
        if name in taken:
            continue
        for old_ver, old_chan in pins(text, name):
            if (old_ver, old_chan) == (new_ver, new_chan):
                break  # уже стоит
            if old_chan == new_chan and re.fullmatch(r"atom/mr-\d+", old_chan):
                # канал MR уникален; atom/temp, atom/dev — общие для всех MR пакета: по ним связи нет
                # (adcu!2830: navigation@atom/temp «поднялся» сборкой чужого по смыслу navigation!413)
                why = "пин на этот MR"
            elif by_ticket and ticket and ticket == parent_ticket(p["producer"]):
                why = f"тикет {ticket}"
            else:
                continue
            if not is_forward(old_ver, new_ver):
                ctx.log.info(f"{mr['id']}: {name} {old_ver}@{old_chan} → {p['ref']} не вперёд — не трогаю")
                continue
            if ctx.ledger.done("bump", f"{mr['id']}:{p['ref']}"):
                continue
            out.append({"name": name, "old_ver": old_ver, "old_chan": old_chan, "ref": p["ref"],
                        "new_ver": new_ver, "new_chan": new_chan, "why": why, "path": path,
                        "producer": p["producer"]["id"], "job_url": p.get("job_url", "")})
            taken.add(name)
            break
    return out


def apply(ctx, mr, bumps: list[dict]) -> str:
    """Поднять пины в ветке MR, перегенерировать lock, закоммитить и запушить. → строка для отчёта.
    Не вышло — SkipItem (к человеку; попытка на (MR, пакет) одна)."""
    git = ctx.services.git
    what = ", ".join(f"{b['name']} {b['old_ver']}" + (f"@{b['old_chan']}" if b.get("old_chan") else "")
                     + f" → {b['new_ver']}" + (f"@{b['new_chan']}" if b.get("new_chan") else "") for b in bumps)
    if not ctx.dry_run:
        for b in bumps:
            ctx.ledger.mark("bump", f"{mr['id']}:{b['ref']}")
    wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
    if not wt:
        raise SkipItem(f"{mr['id']}: bump {what} — нет чекаута")
    subs = [b for b in bumps if b.get("kind") == "submodule"]
    for b in subs:  # ссылка на сабмодуль: голова ветки MR сабмодуля, в индекс явно (stage_all их не берёт)
        if not git.set_submodule(wt, b["path"], b["sub_project"], b["branch"], b["sha"]):
            discard(wt.path, wt.remote_sha)
            raise SkipItem(f"{mr['id']}: bump {b['name']} → {b['new_ver']} — не зафетчился {b['sub_project']}@{b['branch']}")
    bumps_pins = [b for b in bumps if b.get("kind") != "submodule"]
    if not bumps_pins:
        return _land_bump(ctx, mr, wt, bumps, what)
    path = os.path.join(wt.path, bumps_pins[0]["path"])
    with open(path, encoding="utf-8") as f:
        text = f.read()
    for b in bumps_pins:
        text = replace_pin(text, b["name"], b["old_ver"], b["old_chan"], b["new_ver"], b["new_chan"])
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    lock_path = os.path.join(wt.path, os.path.dirname(bumps_pins[0]["path"]) or ".", "conan.lock")
    if os.path.isfile(lock_path):  # база lock не должна держать старое разрешение бампнутого пакета
        with open(lock_path, encoding="utf-8") as f:
            lock_text = f.read()
        for b in bumps_pins:
            lock_text = drop_from_lock(lock_text, b["name"], b["old_ver"])
        with open(lock_path, "w", encoding="utf-8") as f:
            f.write(lock_text)
    regen = lock_update(mr["project"], wt.path, ctx.log)
    has_lock = any(f.endswith(".lock") for f in os.listdir(os.path.join(wt.path, os.path.dirname(bumps_pins[0]["path"]) or ".")))
    if regen is None and has_lock:  # пин без lock — CI падает «not in lockfile» (LMB!150)
        git._git(wt.path, "checkout", "--", ".")
        ctx.report(mr, f"❗ к тебе: bump {what} — нет скрипта lock (config/lock/{mr['project'].replace('/', '__')}.sh)",
                   once=f"bump-nolock:{mr['id']}:{what}")
        raise SkipItem(f"{mr['id']}: bump {what} — в репе conan lock, а скрипта перегенерации нет; к человеку")
    if regen is False:
        git._git(wt.path, "checkout", "--", ".")
        ctx.report(mr, f"❗ к тебе: bump {what} — lockfile не перегенерировался", once=f"bump-lock:{mr['id']}:{what}")
        raise SkipItem(f"{mr['id']}: bump {what} — lockfile не перегенерировался; к человеку")
    return _land_bump(ctx, mr, wt, bumps, what)


def _land_bump(ctx, mr, wt, bumps: list[dict], what: str) -> str:
    """Коммит бампа (пины и ссылки на сабмодули) и push с lease (agents/work)."""
    src = "; ".join(f"{b['name']} из {_short(b['producer'])}" for b in bumps)
    msg = "Bump " + ", ".join(
        f"{b['name']} to {b['new_ver']}" + (f"@{b['new_chan']}" if b.get("new_chan") else "") for b in bumps
    ) + f" ({src})"
    files = work.commit(ctx, wt, msg)
    if not files:
        raise SkipItem(f"{mr['id']}: bump {what} — изменений нет")
    res = work.push(ctx, mr, wt, "push bump")
    if res is None:
        discard(wt.path, wt.remote_sha)
        return f"bump (dry): {what}"
    if not res:
        raise SkipItem(f"{mr['id']}: push bump отклонён (ветку двигали?)")
    for b in bumps:
        ctx.report(mr, f"{b['name']} {b['old_ver']}" + (f"@{b['old_chan']}" if b.get("old_chan") else "")
                       + f" → {b['new_ver']}" + (f"@{b['new_chan']}" if b.get("new_chan") else "")
                       + f" ({b['why']}, из {_short(b['producer'])}), push")
    return f"bump: {what}"
