"""Разбор бегов наката по задачам: правки — в их MR, правок нет — последний гейт перед влитием.

Бег наката (каталог бег-навигатора за последние дни: коммит прошивки — поле adas_root_commit, git_info на момент
записи; сам бег не качаем, джоба ride_review) → сборка бега (паспорт) → ветки test/… с этой сборкой → версии наката → задачи,
которые в них ехали (карточка `ride.done`). По каждой задаче — ход модели на чтение (инструменты бегов и реплея):
что её правка сделала на этом беге. Итог:
- fix — замечания уходят правкой в MR задачи (очередь task_review.work: тот же ход сессии задачи, сборка, push);
- clean — последний гейт пройден: пункт «влить» (закрывается мержем MR), строка мне;
- unclear — «❗ к тебе»: на беге не видно того, что правка меняет (не тот участок, нет записи), решаешь ты.
"""

from __future__ import annotations

import os
import re
import time

from orchestrator.core import ForEach, Produce, registry
from orchestrator.services import units
from orchestrator.agents import prompts, work
from orchestrator.agents.inbox import queue

KIND = "ride.review"
_RIDE = re.compile(r"test/\d{4}\.\d+\.\d+")  # ветка наката test/Г.НН.Д (не test/USS-fusa-…, test/radar-…)


def ride_versions(ctx, bag: str, sha: str = "") -> list[str] | None:
    """Версии наката, в сборке которых записан бег: ветки test/Г.НН.Д, содержащие коммит сборки.
    sha — коммит прошивки из каталога; пусто — из паспорта бега (params.json). None — сборку не определить."""
    from orchestrator.services import facts

    gl = ctx.services.gitlab
    if not sha:
        sha, _why = facts.resolve(gl, bag)
    if not sha:
        return None
    try:
        refs = (
            gl.cli.json(
                "GET", f"/api/v4/projects/{facts._enc(facts.ADCU)}/repository/commits/{sha}/refs?type=branch&per_page=100"
            )
            or []
        )
    except Exception as e:  # noqa: BLE001
        # 28.11: бег BAG_2026_11_27_08_45_42 (vc-lot-1) снят на прошивке, коммита которой нет в adcu_soc_sw (сборка
        # не из репы) — 404 ронял весь select, ride-review не разбирал ни одного бега. Сборку не определить — None
        if "404" not in str(e):
            raise
        ctx.log.info(f"ride_review {bag}: коммита прошивки {sha[:10]} нет в adcu_soc_sw — версию наката не определить")
        return None
    names = {str(r.get("name", "")) for r in refs}
    if "master" in names:
        return []  # коммит master есть во всех накатах после него: это не сборка наката
    return sorted(n[len("test/") :] for n in names if _RIDE.fullmatch(n))


def _merged(ctx, mr_id: str) -> bool:
    proj, _, iid = mr_id.rpartition("!")
    return (ctx.services.gitlab.mr_state(proj, int(iid)) or {}).get("state") == "merged"


_KEY = re.compile(r"[A-Z][A-Z0-9]+-\d+")
_MR_PIN = re.compile(r"[\"']([\w.+-]+)/[^\"'@]+@atom/mr-(\d+)")


def riders(ctx, version: str) -> dict[str, dict]:
    """Мои открытые MR, которые попали в накат version любым путём (18.11: LMB !182 и adas-spec !159 запинил в
    test/2026.47.3 Иван): пакет — сборка MR (`@atom/mr-N`) в conanfile или conan.lock ветки наката; adcu — голова
    MR в ветке. → {тикет: {"mrs": [MR], "desc": заголовок}}."""
    from orchestrator.agents.care.ride.ride_bot import ride_project

    gl = ctx.services.gitlab
    branch = f"test/{version}"
    text = "".join(
        gl.raw_file(ride_project(), path, branch) or "" for path in ("conan/conanfile.py", "conan/conan.lock")
    )
    pinned = {(name, int(iid)) for name, iid in _MR_PIN.findall(text)}
    out: dict[str, dict] = {}
    for m in gl.open_mrs(None) or []:
        if m.get("mine") is not True:
            continue
        proj, _, iid = m["id"].rpartition("!")
        if proj == ride_project():
            base = (
                gl.cli.json(
                    "GET",
                    f"/api/v4/projects/{gl._enc(proj)}/repository/merge_base?refs[]={m.get('sha', '')}&refs[]={branch}",
                )
                or {}
            )
            rode = bool(m.get("sha")) and base.get("id") == m.get("sha")
        else:
            rode = (proj.rsplit("/", 1)[-1], int(iid)) in pinned
        if not rode:
            continue
        found = _KEY.search(f"{m.get('title', '')} {m.get('branch', '')}")
        w = out.setdefault(found.group(0) if found else m["id"], {"mrs": [], "desc": ""})
        w["mrs"].append(m)
        w["desc"] = w["desc"] or m.get("title", "")
    return out


def units_in(ctx, version: str) -> dict[str, dict]:
    """Задачи, которые ехали в накате version: довёз демон (MR в ветку наката влит) или их MR попали туда иначе
    (riders). {единица: {"mrs": [...], "desc": ...}}."""
    out = {}
    for u, c in units.scan(ctx.ledger, "ride").items():
        if version not in (c.get("done") or []):
            continue
        ride_mr = (c.get("ride_mrs") or {}).get(version)
        if ride_mr and not _merged(ctx, ride_mr):
            continue  # MR в накат не влили — в сборке бега этой задачи нет
        out[u] = {"mrs": _mrs(c), "desc": c.get("desc", "")}
    for u, w in riders(ctx, version).items():
        out.setdefault(u, w)
    return out


def queue_reviews(ctx, bag: str, versions: list[str] | None = None) -> list[str] | None:
    """Бег наката → задания разбора по каждой задаче этого наката (одно на задачу и бег). None — сборки бега нет."""
    versions = ride_versions(ctx, bag) if versions is None else versions
    if versions is None:
        return None
    out = []
    for version in versions:
        for unit, card in units_in(ctx, version).items():
            if (units.get(ctx.ledger, unit, "ride_review") or {}).get(bag):
                continue
            queue.enqueue(
                ctx,
                KIND,
                f"{unit}@{bag}",
                {"unit": unit, "bag": bag, "version": version, "mrs": card["mrs"], "desc": card.get("desc", "")},
            )
            out.append(unit)
    if out:
        ctx.log.info(f"ride_review: {bag} — разбор задач наката: {', '.join(out)}")
    return out


def _mrs(card: dict) -> list[dict]:
    w = card.get("work") or {}
    return ([w["adcu"]] if w.get("adcu") else []) + [p["mr"] for p in w.get("pkgs") or []] or (
        [card["mr"]] if card.get("mr") else []
    )


def _save(ctx, unit: str, bag: str, rec: dict) -> None:
    got = dict(units.get(ctx.ledger, unit, "ride_review") or {})
    got[bag] = {**rec, "at": time.time()}
    units.put(ctx.ledger, unit, "ride_review", got, dry=ctx.dry_run)


@queue.handler(KIND)
def run(ctx, p: dict) -> dict:
    from orchestrator.services.bags.smoke import smoke
    from orchestrator.services.bags.read import env_root
    from orchestrator.agents.taskctx import READER, engine
    from orchestrator.agents.care.tickets import open_items, task_review

    unit, bag, version = p["unit"], p["bag"], p["version"]
    card = units.get(ctx.ledger, unit, "ride") or {}
    mrs = p.get("mrs") or _mrs(card)
    if not mrs:
        return {"skipped": "в карточке наката нет MR"}
    checklist = (units.get(ctx.ledger, unit, "ride_checklist") or {}).get("text", "")
    still = _still_off(ctx, unit, bag)
    if still:  # прошлый заезд: выключено конфигом — на этом беге так же; модель не гоняем, напоминание уже было
        ctx.log.info(f"ride_review {unit}: {bag} — «{still}» по-прежнему выключен в node_run_config, пропуск")
        _save(ctx, unit, bag, {"verdict": "off", "key": still, "summary": "по-прежнему выключено", "version": version})
        return {"unit": unit, "verdict": "off", "skipped": still}
    try:
        repo = (ctx.settings.get("checkouts", {}) or {}).get("adas/mw/adcu/adcu_soc_sw", "~/atom/adcu_soc_sw")
        passport = smoke(env_root(), bag, os.path.expanduser(repo))
    except Exception as e:  # noqa: BLE001 — без смоука разбор всё равно возможен инструментами
        passport = f"(смоук не вышел: {type(e).__name__})"
    prompt = prompts.render(
        "ride_review.review",
        unit=unit,
        bag=bag,
        version=version,
        what=p.get("desc") or card.get("desc", "") or mrs[0].get("title", ""),
        mrs="\n".join(f"- {m['id']} «{m.get('title', '')}»" for m in mrs),
        checklist=prompts.block(checklist) if checklist else "(чек-листа нет)",
        passport=passport[:4000],
    )
    data, _ = work.turn(ctx, engine(ctx, "ride_review"), prompt, "", READER, "ride-review")
    if not isinstance(data, dict) or data.get("verdict") not in ("clean", "fix", "unclear", "off"):
        raise RuntimeError(f"{unit}: разбор {bag} не разобран — повторю")
    verdict, summary = data["verdict"], str(data.get("summary", ""))[:400]
    findings = [f for f in data.get("findings") or [] if isinstance(f, dict) and f.get("what")]
    key = str(data.get("key") or "").strip()
    _save(
        ctx,
        unit,
        bag,
        {"verdict": verdict, "summary": summary, "findings": findings, "version": version, "key": key},
    )
    if verdict == "off":
        return _off(ctx, unit, bag, version, key, summary)
    if verdict == "fix" and findings:
        by_mr: dict[str, list[dict]] = {}
        for f in findings:
            mid = str(f.get("mr") or mrs[0]["id"])
            by_mr.setdefault(mid, []).append(f)
        for mid, fs in by_mr.items():
            mr = next((m for m in mrs if m["id"] == mid), None) or mrs[0]
            tasks = [
                [i + 1, {"task": f"по заезду {bag}: {f['what']}. Видно: {f.get('evidence', '')}"}]
                for i, f in enumerate(fs)
            ]
            queue.enqueue(
                ctx,
                task_review.WORK_KIND,
                f"{unit}@ride:{bag}#{mr['id']}",
                {
                    "ticket": unit,
                    "mr": {
                        k: mr[k] for k in ("id", "project", "branch", "target", "title", "web_url", "sha") if k in mr
                    },
                    "tasks": tasks,
                },
            )
        ctx.report(unit, f"разбор заезда {bag} (накат {version}): {len(findings)} правок → в MR — {summary}")
        fixes = "\n".join(f"- {f.get('mr', '')}: {f['what']} ({f.get('evidence', '')})" for f in findings)
        _jira_note(ctx, unit, bag, version, verdict, summary, "Правки — в MR:\n" + fixes)
        return {"unit": unit, "verdict": verdict, "findings": len(findings)}
    if verdict == "clean":
        newer = _newer_than_ride(ctx, mrs, passport)
        if newer:  # заезд проверил старый head: гейт на новые коммиты не распространяется
            for mid, (rode, commits) in newer.items():
                open_items.add(
                    ctx,
                    unit,
                    "note",
                    f"ride_stale:{mid}:{rode}",
                    f"заезд {bag} проверил {mid} на {rode}; после — {len(commits)} коммит(ов) не ездили: "
                    + "; ".join(commits[:4])
                    + " — перекатить или подтвердить, что не влияют",
                    owner=open_items.ME,
                    src="ride_review",
                )
            lines = "; ".join(
                f"{mid.rsplit('/', 1)[-1]} ездил на {r}, после — {len(c)} коммит(ов)" for mid, (r, c) in newer.items()
            )
            ctx.report(
                unit,
                f"✅ заезд {bag} (накат {version}) чистый, но не на текущем head: {lines} — вливать после перекатки. {summary}",
            )
            stale = "\n".join(f"- {mid}: ездил {r}, не ездили: {'; '.join(c[:4])}" for mid, (r, c) in newer.items())
            _jira_note(ctx, unit, bag, version, verdict, summary, "Не на текущем head — перекатить:\n" + stale)
            return {"unit": unit, "verdict": verdict, "stale": list(newer)}
        for m in mrs:
            open_items.add(
                ctx,
                unit,
                "merge",
                m["id"],
                f"последний гейт пройден (заезд {bag}): влить {m['id']}",
                owner=open_items.ME,
                src="ride_review",
            )
        ctx.report(unit, f"✅ последний гейт: заезд {bag} (накат {version}) чистый — можно вливать. {summary}")
        _jira_note(ctx, unit, bag, version, verdict, summary, "Последний гейт пройден — можно вливать.")
        return {"unit": unit, "verdict": verdict}
    ctx.report(
        unit,
        f"❗ к тебе: разбор заезда {bag} (накат {version}) без вывода — {summary}",
        once=f"ride_review:{unit}:{bag}",
    )
    _jira_note(ctx, unit, bag, version, verdict, summary)
    return {"unit": unit, "verdict": verdict}


_TITLES = {
    "clean": "чистый",
    "fix": "есть что поправить",
    "unclear": "без вывода",
    "off": "не проверяет задачу — выключено конфигом",
}


def _jira_note(ctx, unit: str, bag: str, version: str, verdict: str, summary: str, extra: str = "") -> None:
    """Итог разбора заезда — комментарием в задачу (раз на задачу+бег). 21.11 «надо отписываться в комментарий
    задачи»: итоги жили только в канале оркестратора."""
    import re

    jira = getattr(ctx.services, "jira", None)
    if not jira or not hasattr(jira, "add_comment") or not re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", str(unit)):
        return
    text = f"Разбор заезда {bag} (накат {version}): {_TITLES.get(verdict, verdict)}.\n\n{summary}"
    if extra:
        text += f"\n\n{extra}"
    try:
        ctx.effect(
            "jira ride note",
            f"{unit}@{bag}",
            lambda: jira.add_comment(unit, text, role="ride_review"),
            audit="ride_review.jira",
            audit_target=unit,
            detail=text[:120],
            mark=("ride_review_jira", f"{unit}@{bag}"),
        )
    except Exception as e:  # noqa: BLE001 — строка в канал уже ушла
        ctx.log.warn(f"ride_review {unit}: комментарий в Jira не ушёл ({type(e).__name__}: {e})"[:200])


def _newer_than_ride(ctx, mrs: list[dict], passport: str) -> dict:
    """MR, у которых head ушёл дальше коммита, что ехал в накате (версия пакета `…-g<sha>@atom/mr-<iid>` в
    паспорте бега): {mr_id: (ridden_sha, [«sha заголовок», …])}. 21.11 LMB!182: заезд на 85ad024 «можно вливать»,
    а в MR уже appware 2.7.0 + SteadyNow (deafa31) и слияние master — на машине не ездили."""
    import re

    gl = ctx.services.gitlab
    out = {}
    for m in mrs:
        iid = m.get("iid") or str(m["id"]).rsplit("!", 1)[-1]
        hit = re.search(rf"-g([0-9a-f]{{7,40}})@atom/mr-{iid}\b", passport or "")
        if not hit or not hasattr(gl, "cli"):
            continue
        rode = hit.group(1)
        try:
            proj = m.get("project") or str(m["id"]).rsplit("!", 1)[0]
            cs = gl.cli.json("GET", f"/api/v4/projects/{gl._enc(proj)}/merge_requests/{iid}/commits?per_page=100") or []
        except Exception:  # noqa: BLE001 — не узнали — гейт как раньше
            continue
        later = []
        for c in cs:  # новые первыми
            if str(c.get("id", "")).startswith(rode):
                break
            later.append(f"{c.get('short_id', '')[:8]} {str(c.get('title', ''))[:60]}")
        else:
            later = []  # ездивший коммит в истории MR не нашёлся — не утверждаем
        if later:
            out[m["id"]] = (rode[:8], later)
    return out


_RNC_FILE = "addon/atom/etc/node_run_config.json"  # инженерный профиль atom_addon — то, что едет на машины


def _rnc(bag: str) -> dict:
    """node_run_config бега (последний снимок из params.json) — {} если бег/мета не скачаны."""
    from orchestrator.services.bags.read import env_root
    from orchestrator.services.bags import BagStore

    try:
        p = BagStore(env_root()).params(bag)
    except Exception:  # noqa: BLE001
        return {}
    return (p.get("run_node_config_history") or [{}])[-1].get("config", {}).get("etc", {}).get("config", {}) or {}


def _still_off(ctx, unit: str, bag: str) -> str:
    """Прошлый разбор задачи — off по ключу K, и в этом беге K всё ещё выключен → K; иначе ''."""
    prev = [r for r in (units.get(ctx.ledger, unit, "ride_review") or {}).values() if isinstance(r, dict)]
    keys = {r.get("key") for r in prev if r.get("verdict") == "off" and r.get("key")}
    rnc = _rnc(bag)
    return next((k for k in sorted(keys) if rnc and rnc.get(k) is not True), "")


def _off(ctx, unit: str, bag: str, version: str, key: str, summary: str) -> dict:
    """Заезд задачу не проверяет — выключено конфигом. Мне — одна строка с действием (раз на ключ), открытый пункт;
    следующие беги с тем же выключенным ключом — без хода модели (_still_off). 21.11 ADAS-54976: «rc»=false во всех
    профилях atom_addon — разбор ушёл «без вывода», хотя причина была найдена."""
    from orchestrator.agents.care.tickets import open_items

    what = f"«{key}»" if key else "нода задачи"
    action = (
        f"включить {what} в инженерном профиле atom_addon ({_RNC_FILE}) — с владельцем функции — "
        "или закрыть проверку стендом/реплеем"
    )
    open_items.add(
        ctx,
        unit,
        "note",
        f"ride_off:{unit}:{key}",
        f"заезд не проверяет: {what} выключен конфигом — {action}",
        owner=open_items.ME,
        src="ride_review",
    )
    ctx.report(
        unit,
        f"⏸ заезд {bag} (накат {version}) задачу не проверяет: {what} выключен в node_run_config. {action}. {summary}",
        once=f"ride_off:{unit}:{key}",
    )
    _jira_note(ctx, unit, bag, version, "off", summary, f"Что сделать: {action}.")
    return {"unit": unit, "verdict": "off", "key": key}


@registry.agent("ride_review.select")
def select(ctx, _p):
    """Свежие беги из каталога бег-навигатора, ещё не разобранные; версии наката — по коммиту прошивки бега
    (один запрос к GitLab на коммит, бег не качаем)."""
    import datetime as dt

    from orchestrator.services.bags import DEFAULT_API, catalog

    today = dt.date.today()
    days = int(ctx.settings.get("ride_review.days", 2))
    rows = catalog(DEFAULT_API, today - dt.timedelta(days=days), today, limit=500)
    fresh = [r for r in rows if r.get("bag_name") and not ctx.ledger.done("ride_review_bag", r["bag_name"])]
    by_sha: dict[str, list[str] | None] = {}
    out = []
    for r in fresh:
        sha = str(r.get("adas_root_commit") or "")
        if sha and sha not in by_sha:
            by_sha[sha] = ride_versions(ctx, r["bag_name"], sha)
        out.append(
            {
                "bag": r["bag_name"],
                "versions": by_sha.get(sha) if sha else None,
                "vehicle": r.get("vehicle") or "",
                "duration": int(r.get("duration") or 0),
            }
        )
    ctx.log.info(f"ride_review: бегов в каталоге {len(rows)}, новых {len(fresh)}, сборок {len(by_sha)}")
    return out


@registry.agent("ride_review.one")
def one(ctx, item: dict):
    """Бег → задачи наката на разбор (бег не из наката — просто отмечен)."""
    if item.get("versions") is None:  # каталог ещё без коммита прошивки — не качаем паспорт, ждём каталог
        return {"bag": item["bag"], "queued": None}
    queued = queue_reviews(ctx, item["bag"], item["versions"])
    if queued is not None and not ctx.dry_run:  # сборка не определилась — повторим
        ctx.ledger.mark("ride_review_bag", item["bag"])
    return {**item, "queued": queued}


@registry.agent("ride_review.announce")
def announce(ctx, results):
    """Новые беги наката → одним сообщением в тред наката AW этой версии (~adas-aw): имя, машина, длительность."""
    from orchestrator.agents.care.ride import aw_ride

    by_version: dict[str, list[dict]] = {}
    for r in results or []:
        for v in (r or {}).get("versions") or []:
            if not ctx.ledger.done("ride_bag_announced", f"{v}:{r['bag']}"):
                by_version.setdefault(v, []).append(r)
    posted = 0
    for v, bags in by_version.items():
        root = aw_ride._state(ctx, v).get("post_id")
        if not root:
            continue  # треда наката AW для этой версии нет — объявлять некуда
        lines = [
            f"- {b['bag']}" + (f" ({b['vehicle']}, {b['duration'] // 60} мин)" if b.get("duration") else "")
            for b in sorted(bags, key=lambda b: b["bag"])
        ]
        aw_ride._say(ctx, f"Беги наката {v}:\n" + "\n".join(lines), root)
        if not ctx.dry_run:
            for b in bags:
                ctx.ledger.mark("ride_bag_announced", f"{v}:{b['bag']}")
        posted += len(bags)
    return {"announced": posted}


ride_review = registry.pipeline(
    "ride_review",
    [Produce(lambda ctx: None), select, ForEach(one, on_error="collect"), announce],
)
