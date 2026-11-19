"""Разбор бегов наката по задачам: правки — в их MR, правок нет — последний гейт перед влитием.

Бег наката (имя в MM за сутки, не от ботов — поиск по каналам команды, джоба ride_review) → сборка бега (паспорт) → ветки test/… с этой сборкой → версии наката → задачи,
которые в них ехали (карточка `ride.done`). По каждой задаче — ход модели на чтение (инструменты бегов и реплея):
что её правка сделала на этом беге. Итог:
- fix — замечания уходят правкой в MR задачи (очередь task_review.work: тот же ход сессии задачи, сборка, push);
- clean — последний гейт пройден: пункт «влить» (закрывается мержем MR), строка мне;
- unclear — «❗ к тебе»: на беге не видно того, что правка меняет (не тот участок, нет записи), решаешь ты.
"""

from __future__ import annotations

import os
import time

from ...core import ForEach, Produce, registry
from ...services import units
from .. import prompts, work
from ..inbox import queue

KIND = "ride.review"


def ride_versions(ctx, bag: str) -> list[str] | None:
    """Версии наката, в сборке которых записан бег: ветки test/Г.НН.Д, содержащие коммит сборки.
    None — сборку бега не определить (его ещё нет в бег-навигаторе): повторить позже."""
    from ...services import facts

    gl = ctx.services.gitlab
    sha, _why = facts.resolve(gl, bag)
    if not sha:
        return None
    refs = (
        gl.cli.json(
            "GET", f"/api/v4/projects/{facts._enc(facts.ADCU)}/repository/commits/{sha}/refs?type=branch&per_page=100"
        )
        or []
    )
    return sorted({r["name"][len("test/") :] for r in refs if str(r.get("name", "")).startswith("test/")})


def _merged(ctx, mr_id: str) -> bool:
    proj, _, iid = mr_id.rpartition("!")
    return (ctx.services.gitlab.mr_state(proj, int(iid)) or {}).get("state") == "merged"


def units_in(ctx, version: str) -> dict[str, dict]:
    """Задачи, которые ехали в накате version: MR в ветку наката открыт демоном и влит. {единица: карточка ride}."""
    out = {}
    for u, c in units.scan(ctx.ledger, "ride").items():
        if version not in (c.get("done") or []):
            continue
        ride_mr = (c.get("ride_mrs") or {}).get(version)
        if ride_mr and not _merged(ctx, ride_mr):
            continue  # MR в накат не влили — в сборке бега этой задачи нет
        out[u] = c
    return out


def queue_reviews(ctx, bag: str) -> list[str] | None:
    """Бег наката → задания разбора по каждой задаче этого наката (одно на задачу и бег). None — сборки бега нет."""
    versions = ride_versions(ctx, bag)
    if versions is None:
        return None
    out = []
    for version in versions:
        for unit, card in units_in(ctx, version).items():
            if (units.get(ctx.ledger, unit, "ride_review") or {}).get(bag):
                continue
            queue.enqueue(ctx, KIND, f"{unit}@{bag}", {"unit": unit, "bag": bag, "version": version})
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
    from ...services.bag_smoke import smoke
    from ...services.bagread import env_root
    from ..taskctx import READER, engine
    from . import open_items, task_review

    unit, bag, version = p["unit"], p["bag"], p["version"]
    card = units.get(ctx.ledger, unit, "ride") or {}
    mrs = _mrs(card)
    if not mrs:
        return {"skipped": "в карточке наката нет MR"}
    checklist = (units.get(ctx.ledger, unit, "ride_checklist") or {}).get("text", "")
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
        what=card.get("desc", "") or mrs[0].get("title", ""),
        mrs="\n".join(f"- {m['id']} «{m.get('title', '')}»" for m in mrs),
        checklist=prompts.block(checklist) if checklist else "(чек-листа нет)",
        passport=passport[:4000],
    )
    data, _ = work.turn(ctx, engine(ctx, "ride_review"), prompt, "", READER, "ride-review")
    if not isinstance(data, dict) or data.get("verdict") not in ("clean", "fix", "unclear"):
        raise RuntimeError(f"{unit}: разбор {bag} не разобран — повторю")
    verdict, summary = data["verdict"], str(data.get("summary", ""))[:400]
    findings = [f for f in data.get("findings") or [] if isinstance(f, dict) and f.get("what")]
    _save(ctx, unit, bag, {"verdict": verdict, "summary": summary, "findings": findings, "version": version})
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
        return {"unit": unit, "verdict": verdict, "findings": len(findings)}
    if verdict == "clean":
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
        return {"unit": unit, "verdict": verdict}
    ctx.report(
        unit,
        f"❗ к тебе: разбор заезда {bag} (накат {version}) без вывода — {summary}",
        once=f"ride_review:{unit}:{bag}",
    )
    return {"unit": unit, "verdict": verdict}


@registry.agent("ride_review.select")
def select(ctx, _p):
    """Беги, названные в MM за сутки, ещё не разобранные на принадлежность накату."""
    mm = getattr(ctx.services, "mattermost", None)
    if mm is None or not hasattr(mm, "search"):
        return []
    from ...services.mm_facts import recent_bags

    bags = recent_bags(mm, hours=int(ctx.settings.get("ride_review.hours", 24)))
    return [b for b in bags if not ctx.ledger.done("ride_review_bag", b["bag"])]


@registry.agent("ride_review.one")
def one(ctx, item: dict):
    """Бег → задачи наката на разбор (бег не из наката — просто отмечен)."""
    queued = queue_reviews(ctx, item["bag"])
    if queued is not None and not ctx.dry_run:  # сборка не определилась — бег ещё не выгружен, повторим
        ctx.ledger.mark("ride_review_bag", item["bag"])
    return {"bag": item["bag"], "queued": queued}


ride_review = registry.pipeline(
    "ride_review",
    [Produce(lambda ctx: None), select, ForEach(one, on_error="collect")],
)
