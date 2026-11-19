"""rides — бэги заездов, названные в Mattermost: паспорт сборки и смоук — мне в канал (план, этап 2, B1).

После заезда в тредах adas-sw-da / FIT / adas-cars пишут имена бэгов, а итог (на какой сборке, рулил ли DA,
дыры записи, ноды не в норме) раньше собирался руками. Джоба раз в 30 мин ищет новые BAG_… в MM за сутки
(не от ботов), по каждому — bag_smoke, и шлёт строку со ссылкой на тред. В общий тред не пишет: решаешь ты.
"""

from __future__ import annotations

import os

from ...core import ForEach, Limit, Produce, registry


@registry.agent("rides.select")
def select(ctx, _p):
    mm = getattr(ctx.services, "mattermost", None)
    if mm is None or not hasattr(mm, "search"):
        return []
    from ...services.mm_facts import recent_bags

    try:
        bags = recent_bags(mm, hours=int(ctx.settings.get("rides.hours", 24)))
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"rides: поиск в MM не вышел ({type(e).__name__})")
        return []
    fresh = [b for b in bags if not ctx.ledger.done("ride_bag", b["bag"])]
    ctx.log.info(f"rides: бэгов в MM за сутки {len(bags)}, новых {len(fresh)}")
    return fresh


@registry.agent("rides.one")
def one(ctx, item: dict):
    from ...services.bag_smoke import smoke
    from ...services.bagread import env_root

    repo = os.path.expanduser(
        (ctx.settings.get("checkouts", {}) or {}).get("adas/mw/adcu/adcu_soc_sw", "~/atom/adcu_soc_sw")
    )
    text = smoke(env_root(), item["bag"], repo)
    mm = ctx.services.mattermost
    link = mm.permalink(item["post_id"]) if hasattr(mm, "permalink") else ""
    lines = [ln.lstrip("- ") for ln in text.splitlines()[1:]]
    ctx.report(item["bag"], f"заезд — [{item['author']} в треде]({link}):\n    " + "\n    ".join(lines))
    if not ctx.dry_run:
        ctx.ledger.mark("ride_bag", item["bag"])
        try:  # бег наката → разбор по задачам, которые в нём ехали (care/ride_review)
            from .ride_review import queue_reviews

            queue_reviews(ctx, item["bag"])
        except Exception as e:  # noqa: BLE001 — смоук уже отправлен; разбор поставится со следующим бегом
            ctx.log.info(f"rides: разбор наката по {item['bag']} не поставлен ({type(e).__name__}: {e})")
    return {"bag": item["bag"]}


@registry.agent("rides.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"rides готово: разобрано бэгов {len(results)}")
    return {"bags": len(results)}


rides = registry.pipeline(
    "rides",
    [
        Produce(lambda ctx: None),
        select,
        Limit(lambda ctx: ctx.settings.get("rides.max_per_run", 2)),
        ForEach(one, on_error="collect"),
        report,
    ],
)
