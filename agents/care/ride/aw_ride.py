"""Накат AW: пост в ~adas-aw → MR appware (и AW-правки adcu) из треда → ветка appware с выпуском пакета → MR в
накатную ветку adcu.

По дню наката adcu (пост накатного бота, care/ride_bot):
1. пост в ~adas-aw: прислать ссылки на MR, готовые к накату, до дедлайна (дедлайн adcu − aw_ride.lead_min);
2. каждая ссылка — гейт: MR открыт, не Draft, без конфликтов, пайплайн зелёный, есть апрувы; appware — ещё ABI:
   публичные заголовки не ломают пакеты, собранные против appware из master (ход модели на чтение). В тред —
   «беру» / «не беру: причина» автору ссылки;
3. после дедлайна — ветка appware `orc/aw-ride-<версия>` от master, по сквош-коммиту на MR; конфликт с соседними —
   модель в копии ветки, не вышло — MR не берём, автору «докинь сам в ветку»; сборка и тесты appware;
4. черновой MR ветки в master (не вливается) — его CI публикует appware@atom/mr-N (cpp_publish нажимаем сами);
5. MR в накатную ветку adcu: пин appware на эту сборку и каждая AW-правка adcu — путём care/ride_bot (ride_work:
   сборка и тесты на ветке наката, «чужое не тронуто», MR в ветку наката). Вливает человек.
"""

from __future__ import annotations

import json
import os
import re
import tempfile

from orchestrator.core import ForEach, Produce, registry
from orchestrator.agents import prompts, work
from orchestrator.agents.inbox import queue
from orchestrator.services.vcs.repo import git as _git

APPWARE = "adas/software/appware"
BUILD_KIND = "aw_ride.build"
PUBLISH = ("cpp_publish", "publish")
_LINK = re.compile(r"https?://[^\s)\]>]+?/((?:[\w.-]+/)+[\w.-]+)/-/merge_requests/(\d+)")
_KEY = re.compile(r"[A-Z][A-Z0-9]+-\d+")


def _state(ctx, version: str) -> dict:
    return ctx.ledger.get_json(f"aw_ride.{version}", {})


def _save(ctx, version: str, st: dict) -> None:
    if not ctx.dry_run:
        ctx.ledger.set_state(f"aw_ride.{version}", json.dumps(st, ensure_ascii=False))


def _channel(ctx) -> str:
    return str(ctx.settings.get("aw_ride.channel", "gr69xji8n3dyxj83xq3fk3z71e"))  # ~adas-aw


def minutes_left(ctx, post: dict) -> float:
    from orchestrator.agents.care.ride.ride_bot import minutes_left as adcu_left

    return adcu_left(post["ts"], post["deadline"]) - float(ctx.settings.get("aw_ride.lead_min", 60))


def _at(p: dict) -> str:
    a = str(p.get("author") or "")
    return f"@{a} " if a and a != "?" else ""


def _say(ctx, text: str, root: str = "") -> str:
    """Пост / ответ в ~adas-aw (с пометкой ассистента) → id поста."""
    from orchestrator.services.disclosure import mark

    mm = ctx.services.mattermost
    if ctx.dry_run:
        ctx.log.info(f"aw_ride (dry): {text[:160]}")
        return ""
    p = mm._c().create_post(_channel(ctx), mark(text, "ride", where="mm"), root_id=root or None)
    return getattr(p, "id", "") or ""


# --- гейт ---------------------------------------------------------------------------------------------------------
def gate(ctx, mr_id: str) -> tuple[dict | None, str]:
    """MR из треда → (MR, '') или (None|MR, причина отказа)."""
    from orchestrator.agents.care.ride.ride_pin import sub_paths

    gl = ctx.services.gitlab
    proj, _, iid = mr_id.rpartition("!")
    # 03.12 atom_addon!346 (пулы DA — конфиг AW): «не беру» — сабмодуль adcu едет сдвигом ссылки в MR наката adcu
    sub = "" if proj in (APPWARE, _adcu()) else sub_paths(ctx).get(proj, "")
    if proj not in (APPWARE, _adcu()) and not sub:
        return None, "в накат AW беру MR appware, adcu и его сабмодулей (atom_addon)"
    enc = gl._enc(proj)
    m = gl.cli.json("GET", f"/api/v4/projects/{enc}/merge_requests/{iid}") or {}
    if not m:
        return None, "MR не найден"
    mr = {
        "id": mr_id,
        "project": proj,
        "iid": int(iid),
        "title": m.get("title", ""),
        "sha": m.get("sha", ""),
        "branch": m.get("source_branch", ""),
        "target": m.get("target_branch", ""),
        "web_url": m.get("web_url", ""),
        "author": (m.get("author") or {}).get("username", ""),
        **({"sub_path": sub} if sub else {}),
    }
    if m.get("state") == "merged" and m.get("target_branch") == "master":
        # 24.11 appware!374: «не беру — MR merged». Ветка наката appware — от master, влитое в неё и так попадает:
        # берём без сквоша; adcu-ветка наката тоже от master — там влитое уже есть
        if proj == APPWARE:
            return {**mr, "in_master": True}, ""
        if sub:
            return mr, f"уже влит в master {proj.rsplit('/', 1)[-1]} — нужен сдвиг сабмодуля в adcu (MR adcu)"
        return mr, "уже влит в master adcu — в ветке наката он и так есть"
    if m.get("state") != "opened":
        return mr, f"MR {m.get('state')}"
    if m.get("draft") or m.get("work_in_progress"):
        return mr, "MR в Draft"
    if m.get("target_branch") != "master":
        return mr, f"MR не в master (в {m.get('target_branch')})"
    if m.get("has_conflicts"):
        return mr, "конфликт с master — сначала ребейз"
    pipe = (m.get("head_pipeline") or {}).get("status", "")
    if pipe != "success":
        return mr, f"пайплайн не зелёный ({pipe or 'нет'})"
    ap = gl.cli.json("GET", f"/api/v4/projects/{enc}/merge_requests/{iid}/approvals") or {}
    if not ap.get("approved_by") or int(ap.get("approvals_left") or 0) > 0:
        return mr, "нет апрувов" if not ap.get("approved_by") else f"не хватает апрувов ({ap.get('approvals_left')})"
    if proj == APPWARE:
        why = abi(ctx, mr)
        if why:
            return mr, f"ABI: {why}"
    return mr, ""


def abi(ctx, mr: dict) -> str:
    """Публичные заголовки appware в MR: правка не ломает пакеты, собранные против master? '' — совместимо."""
    from orchestrator.agents.taskctx import READER, engine

    gl = ctx.services.gitlab
    ch = gl.cli.json("GET", f"/api/v4/projects/{gl._enc(APPWARE)}/merge_requests/{mr['iid']}/changes") or {}
    pub = [c for c in ch.get("changes") or [] if str(c.get("new_path", "")).startswith("include/")]
    if not pub:
        return ""
    diff = "\n".join(f"--- {c['new_path']}\n{c.get('diff', '')}" for c in pub)[:30000]
    data, _ = work.turn(
        ctx, engine(ctx, "aw_ride"), prompts.render("aw_ride.abi", mr=mr["id"], diff=diff), "", READER, "aw-abi"
    )
    if not isinstance(data, dict) or "compatible" not in data:
        return "проверка ABI не разобрана — приложи пояснение или пришли ссылку ещё раз"
    return "" if data["compatible"] else str(data.get("why", "меняет ABI"))[:300]


def _adcu() -> str:
    from orchestrator.agents.care.ride.ride_bot import ride_project

    return ride_project()


# --- джоба: пост, сбор ссылок, продвижение ---------------------------------------------------------------------------
@registry.agent("aw_ride.select")
def select(ctx, _p):
    from orchestrator.agents.care.ride.ride_bot import latest_post

    if not ctx.settings.get("aw_ride.enabled", True):
        return []
    post = latest_post(ctx)
    return [post] if post else []


@registry.agent("aw_ride.one")
def one(ctx, post: dict) -> dict:
    v = post["version"]
    st = _state(ctx, v)
    left = minutes_left(ctx, post)
    if not st:
        if left < 10:
            return {"version": v, "skipped": "до дедлайна AW меньше 10 мин"}
        hh, mm_ = (int(x) for x in post["deadline"].split(":"))
        lead = int(ctx.settings.get("aw_ride.lead_min", 60))
        m = hh * 60 + mm_ - lead
        text = prompts.render("aw_ride.post", version=v, branch=post["branch"], deadline=f"{m // 60}:{m % 60:02d}")
        st = {"post_id": _say(ctx, text), "phase": "collect", "links": {}, "post": post}
        _save(ctx, v, st)
        return {"version": v, "posted": True}
    if st["phase"] == "collect":
        _collect(ctx, st, left)
        if left <= 0:
            st["phase"] = "build"
            queue.enqueue(ctx, BUILD_KIND, v, {"version": v})
    elif st["phase"] == "publish":
        _advance_publish(ctx, v, st)
    _save(ctx, v, st)
    return {"version": v, "phase": st["phase"], "links": len(st["links"])}


def _collect(ctx, st: dict, left: float) -> None:
    from orchestrator.services.disclosure import is_ai

    mm = ctx.services.mattermost
    for p in mm.thread(st["post_id"]) if st.get("post_id") else []:
        if p.get("post_id") == st["post_id"] or is_ai(p.get("text", "")):
            continue
        for proj, iid in _LINK.findall(p.get("text", "")):
            mid = f"{proj}!{iid}"
            if mid in st["links"]:
                continue
            if left <= 0:
                st["links"][mid] = {
                    "by": p.get("author", ""),
                    "post": p["post_id"],
                    "ok": False,
                    "why": "после дедлайна",
                }
                # 24.11: root — корень треда (ответ на ответ MM отклоняет 400 «Ошибочный RootId», и ссылка не
                # записывалась — каждый прогон падал на ней же); автору — упоминанием
                _say(
                    ctx,
                    f"{_at(p)}{mid.rsplit('/', 1)[-1]}: прислан после дедлайна — в этот накат не беру",
                    st["post_id"],
                )
                continue
            mr, why = gate(ctx, mid)
            st["links"][mid] = {"by": p.get("author", ""), "post": p["post_id"], "ok": not why, "why": why, "mr": mr}
            short = mid.rsplit("/", 1)[-1]
            took = "беру в накат" + (
                " — уже в master appware, войдёт веткой наката от master" if (mr or {}).get("in_master") else ""
            )
            _say(ctx, _at(p) + (f"{short}: {took}" if not why else f"{short}: не беру — {why}"), st["post_id"])


# --- сборка ветки appware ----------------------------------------------------------------------------------------
@queue.handler(BUILD_KIND)
def run_build(ctx, p: dict) -> dict:
    v = p["version"]
    st = _state(ctx, v)
    taken = [x for x in st.get("links", {}).values() if x.get("ok")]
    aw = [x for x in taken if x["mr"]["project"] == APPWARE]
    if not taken:
        st["phase"] = "done"
        _save(ctx, v, st)
        _say(ctx, "Готовых к накату MR нет — накат AW пропускаю", st.get("post_id", ""))
        return {"version": v, "empty": True}
    if not aw:
        st["phase"] = "adcu"
        _save(ctx, v, st)
        _queue_adcu(ctx, v, st, ref="")
        return {"version": v, "appware": 0}
    branch = f"orc/aw-ride-{v}"
    r = build_branch(ctx, branch, aw, key=f"AW-{v}")
    for x in aw:
        why = r["dropped"].get(x["mr"]["id"])
        if why:
            x["ok"], x["why"] = False, why
            _say(
                ctx,
                f"{x['mr']['id'].rsplit('/', 1)[-1]}: не смог влить в ветку `{branch}` — {why}. "
                f"@{x['by']} докинь сам в ветку, ссылку на коммит — сюда",
                st["post_id"],
            )
    if not r.get("ok"):
        st["phase"] = "failed"
        _save(ctx, v, st)
        _say(ctx, f"Ветка appware `{branch}` не собралась: {r.get('why', '')}. Накат AW не публикую", st["post_id"])
        ctx.report(f"AW-{v}", f"❗ к тебе: накат AW {v} — ветка appware не собралась: {r.get('why', '')}")
        return {"version": v, "failed": r.get("why")}
    st["branch"], st["phase"] = branch, "publish"
    if not [x for x in aw if x["ok"] and not x["mr"].get("in_master")]:
        # 24.11 appware!380: всё взятое уже в master — ветка наката = master, у чернового MR нет изменений, его
        # пайплайн не идёт и пакет не выпустить. Пакет master публикует сам (cpp_publish_dev, @atom/dev) — ждём его
        st["master_sha"] = r.get("sha", "")
        _save(ctx, v, st)
        return {"version": v, "branch": branch, "master": st["master_sha"]}
    st["draft_mr"] = _draft_mr(ctx, v, branch, [x["mr"] for x in aw if x["ok"]])
    _save(ctx, v, st)
    return {"version": v, "branch": branch, "draft": st["draft_mr"]}


def build_branch(ctx, branch: str, items: list[dict], key: str) -> dict:
    """Ветка appware от master: по сквош-коммиту на MR, конфликт — модель, не вышло — MR выпадает; сборка и тесты.
    → {"ok", "sha", "dropped": {mr_id: причина}} | {"why", "dropped"}."""
    from orchestrator.services.vcs.repo import build_ok, ensure_repo, git_authurl, git_net, repo_lock
    from orchestrator.agents.taskctx import lockdir

    gl = ctx.services.gitlab
    dropped: dict[str, str] = {}
    with repo_lock(lockdir(ctx), APPWARE):  # ensure_repo переключает общий чекаут — только под локом (24.11)
        base = ensure_repo(ctx.settings, gl, APPWARE, "master", ctx.log)
        if not base:
            return {"why": "клон appware не получился", "dropped": dropped}
        remote = git_authurl(gl, APPWARE) or "origin"
        refs = [f"+refs/merge-requests/{x['mr']['iid']}/head:refs/orc-awride/mr-{x['mr']['iid']}" for x in items]
        f = git_net(
            ["git", "-C", base, "fetch", "-q", remote, "+refs/heads/master:refs/remotes/origin/master", *refs],
            log=ctx.log,
            what="fetch appware",
        )
        if f.returncode != 0:
            return {"why": "fetch appware не прошёл", "dropped": dropped}
        with tempfile.TemporaryDirectory(prefix="aw-ride.") as tmp:
            wt = os.path.join(tmp, "wt")
            if _git(base, "worktree", "add", "-q", "--detach", wt, "origin/master").returncode != 0:
                return {"why": "worktree на master не создался", "dropped": dropped}
            try:
                for x in items:
                    mr = x["mr"]
                    if mr.get("in_master"):  # влит в master — ветка от master его уже содержит
                        continue
                    why = _squash(ctx, wt, mr, f"refs/orc-awride/mr-{mr['iid']}", key)
                    if why:
                        dropped[mr["id"]] = why
                if (
                    dropped
                    and len(dropped) == len([x for x in items if not x["mr"].get("in_master")])
                    and not any(x["mr"].get("in_master") for x in items)
                ):
                    return {"why": "ни один MR не лёг на master", "dropped": dropped}
                if not build_ok(ctx.settings, APPWARE, wt, ctx.log, require=True):
                    return {"why": "сборка или тесты appware на ветке наката красные", "dropped": dropped}
                if ctx.dry_run:
                    return {"ok": True, "sha": "", "dropped": dropped}
                # ветка только наша и только под этот накат — перезаписываем
                pushed = git_net(["git", "-C", wt, "push", remote, f"+HEAD:refs/heads/{branch}"], log=ctx.log)
                if pushed.returncode != 0:
                    return {"why": f"push {branch} не прошёл", "dropped": dropped}
                return {"ok": True, "sha": _git(wt, "rev-parse", "HEAD").stdout.strip(), "dropped": dropped}
            finally:
                _git(base, "worktree", "remove", "--force", wt)


def _squash(ctx, wt: str, mr: dict, ref: str, key: str) -> str:
    """MR сквошем поверх ветки; конфликт — ход модели в копии; → '' или причина (ветка откатывается)."""
    head0 = _git(wt, "rev-parse", "HEAD").stdout.strip()
    me = ("-c", "user.name=orchestrator", "-c", "user.email=orchestrator@atom.team")
    m = _git(wt, *me, "merge", "--squash", ref)
    conflicted = _git(wt, "diff", "--name-only", "--diff-filter=U").stdout.split()
    if m.returncode != 0 and not conflicted:
        _git(wt, "reset", "-q", "--hard", head0)
        return "не слился: " + (m.stderr or m.stdout).strip()[:200]
    if conflicted:
        _resolve(ctx, wt, conflicted, key)
        left = [c for c in conflicted if "<<<<<<<" in _read(os.path.join(wt, c))]
        if left:
            _git(wt, "reset", "-q", "--hard", head0)
            return "конфликт с другими MR наката: " + ", ".join(left[:6])
    _git(wt, "add", "-A")
    c = _git(
        wt,
        *me,
        "commit",
        "--no-verify",
        "-qm",
        f"{mr['title']} ({mr['id'].rsplit('/', 1)[-1]})",
    )
    if c.returncode != 0:
        _git(wt, "reset", "-q", "--hard", head0)
        return "в ветке это уже есть" if "nothing to commit" in (c.stdout + c.stderr) else "коммит не прошёл"
    return ""


def _resolve(ctx, wt: str, files: list[str], key: str) -> None:
    from orchestrator.agents.taskctx import ride_conflict_turn

    ride_conflict_turn(ctx, key, wt, files, "orc/aw-ride", "aw-ride-conflict")


def _read(path: str) -> str:
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _draft_mr(ctx, v: str, branch: str, mrs: list[dict]) -> str:
    """Черновой MR ветки наката в master — только ради публикации appware@atom/mr-N; не вливается."""
    gl = ctx.services.gitlab
    from urllib.parse import quote

    got = (
        gl.cli.json(
            "GET",
            f"/api/v4/projects/{gl._enc(APPWARE)}/merge_requests?state=opened&source_branch={quote(branch, safe='')}",
        )
        or []
    )
    if got:
        return f"{APPWARE}!{got[0]['iid']}"
    body = (
        "Сборка appware на накат "
        + v
        + " — НЕ ВЛИВАТЬ, только публикация пакета.\n\n"
        + "\n".join(f"- {m['id'].rsplit('/', 1)[-1]} «{m['title']}»" for m in mrs)
    )
    return gl.create_mr(APPWARE, branch, "master", f"Draft: AW накат {v} — не вливать", body) or ""


def _advance_publish(ctx, v: str, st: dict) -> None:
    """Публикация пакета ветки: ручную cpp_publish нажать, опубликовано — MR в накатную ветку adcu."""
    gl = ctx.services.gitlab
    if st.get("master_sha"):
        ref = master_dev_ref(ctx, st["master_sha"])
        if ref:
            st["ref"], st["phase"] = ref, "adcu"
            _queue_adcu(ctx, v, st, ref=ref)
        return
    mid = st.get("draft_mr", "")
    if not mid:
        return
    names = list(PUBLISH)
    pubs = [x["ref"] for x in gl.published(mid, names) or [] if str(x.get("ref", "")).startswith("appware/")]
    if pubs:
        st["ref"], st["phase"] = pubs[0], "adcu"
        _queue_adcu(ctx, v, st, ref=pubs[0])
        return
    proj, _ = gl._parts(mid)
    pl = gl._latest_pipeline(mid)
    for j in gl._pipeline_jobs(proj, pl["id"]) if pl else []:
        if j.get("name") in names and j.get("status") == "manual":
            gl.play_job(mid, j["id"])
            ctx.log.info(f"aw_ride: {mid} — нажал {j['name']}")


def master_dev_ref(ctx, sha: str) -> str:
    """Пакет, который пайплайн master appware выпустил для коммита sha (cpp_publish_dev: appware/…-dev.N+g…@atom/dev);
    '' — ещё не выпущен / пайплайна нет."""
    from orchestrator.services.conan.bump import parse_uploads

    gl = ctx.services.gitlab
    enc = gl._enc(APPWARE)
    for pl in gl.cli.json("GET", f"/api/v4/projects/{enc}/pipelines?sha={sha}&ref=master&per_page=5") or []:
        for j in gl._pipeline_jobs(APPWARE, pl["id"]):
            if j.get("name") == "cpp_publish_dev" and j.get("status") == "success":
                trace = gl.cli.raw("GET", f"/api/v4/projects/{enc}/jobs/{j['id']}/trace") or ""
                refs = [r for r, _ in parse_uploads(trace) if r.startswith("appware/")]
                if refs:
                    return refs[0]
    return ""


def _queue_adcu(ctx, v: str, st: dict, ref: str) -> None:
    """MR в накатную ветку adcu: пин appware (если выпущен) и каждая AW-правка adcu — путём care/ride_bot."""
    from orchestrator.agents.care.ride import ride_bot

    post = st["post"]
    reply_to = {"channel": _channel(ctx), "root": st.get("post_id", "")}
    taken = [x for x in st["links"].values() if x.get("ok")]
    aw = [x["mr"] for x in taken if x["mr"]["project"] == APPWARE]
    if ref:
        # пакет master (ветка наката = master) — без чернового MR: работу подписываем первым взятым MR appware
        draft_id = st.get("draft_mr") or (aw[0]["id"] if aw else f"{APPWARE}!0")
        draft = {"id": draft_id, "project": APPWARE, "title": f"AW накат {v}"}
        desc = f"AW накат {v}: appware " + ", ".join(m["id"].rsplit("/", 1)[-1] for m in aw)
        work_ = {"adcu": None, "pkgs": [{"mr": draft, "refs": [ref]}], "title": desc}
        ride_bot.queue_merge(ctx, post, {"key": f"AW-{v}", "mr": draft, "desc": desc, "work": work_}, reply_to)
    for x in taken:
        mr = x["mr"]
        if mr["project"] == APPWARE:
            continue
        k = _KEY.search(mr["title"])
        key = k.group(0) if k else f"AW-{mr['iid']}"
        if mr.get("sub_path"):  # сабмодуль adcu: ссылка на голову MR в ветке наката
            work_ = {"adcu": None, "pkgs": [], "subs": [{"mr": mr, "path": mr["sub_path"]}], "title": mr["title"]}
        else:
            work_ = {"adcu": mr, "pkgs": [], "title": mr["title"]}
        ride_bot.queue_merge(ctx, post, {"key": key, "mr": mr, "desc": mr["title"], "work": work_}, reply_to)
    lines = ([f"appware: пакет {ref}"] if ref else []) + [
        (f"adcu, сабмодуль {x['mr']['sub_path']}: " if x["mr"].get("sub_path") else "adcu: ")
        + x["mr"]["id"].rsplit("/", 1)[-1]
        for x in taken
        if x["mr"]["project"] != APPWARE
    ]
    _say(
        ctx,
        "Собираю MR в накатную ветку adcu " + post["branch"] + ":\n" + "\n".join(f"- {s}" for s in lines),
        st.get("post_id", ""),
    )


aw_ride = registry.pipeline("aw_ride", [Produce(lambda ctx: None), select, ForEach(one, on_error="collect")])
