"""Накатный бот: пост «Сборка на накат (Г.НН.Д)» → мои готовые MR adcu — в ветку наката, с проверками.

Бот (`ride_bot.author`, по умолчанию cp_adasbot-bot) по рабочим дням постит в канал сборок (`ride_bot.channel`):
ветку `test/Г.НН.Д` adcu_soc_sw, дедлайн («до 16:30 МСК»), упоминания владельцев доменов; в треде — описание
изменения 1–2 предложения. Это основной путь на машину (ROADMAP AW-миграции, S8).

Кроме помеченных — мои готовые работы (care/ride_prep, 18.11): тикет → MR adcu (squash) и MR пакетов (пины
сборок `@atom/mr-N`), подготовленные заранее одним собранным коммитом от master. На пост — этот коммит в ветку бота
(ride_pin.pick: cherry-pick, лок ветки по её графу, «чужое не тронуто», сборка перед push). Пакет в нескольких
работах — не катаю сам, спрашиваю какую.

Кандидат в накат — мой открытый MR adcu, который я пометил «катать» (карточка работы `ride.want`: «@qwen закинь
ADAS-N в накат», когда поста ещё нет). На новый пост: рамки `ride_auto` (инициатива демона) — auto / notify:
задание ride.merge в очередь; ask — строка мне с командой. Задание (ride_prep → ride_pin.pick) до push проверяет: перенос
коммита подготовки без конфликтов в коде, «чужое не тронуто» (меняются только ноды atom_app и пины самого MR), сборка adcu + тесты;
успело до дедлайна — ответ в тред бота (что докинуто, проверки, чек-лист заезда), не успело — мне.
"""

from __future__ import annotations

import datetime as dt
import re
import time

from ...core import ForEach, Produce, registry
from ...services import units
from .. import prompts
from ..inbox import queue

RIDE_KIND = "ride.merge"
_TITLE = re.compile(r"Сборка на накат\s*\((\d{4}\.\d{1,2}\.\d)\)")
_DEADLINE = re.compile(r"до\s*\**\s*(\d{1,2}):(\d{2})")
BUILD_MIN = 20  # сборка adcu + тесты на слиянии (~8 мин) с запасом на очередь тяжёлых работ


def parse(text: str) -> dict | None:
    """Пост бота → {version, branch, deadline: "HH:MM" | ""}; не пост наката — None."""
    from ..inbox.ride_pin import branch_of

    m = _TITLE.search(text or "")
    if not m:
        return None
    d = _DEADLINE.search(text)
    return {
        "version": m.group(1),
        "branch": branch_of(text) or f"test/{m.group(1)}",
        "deadline": f"{int(d.group(1)):02d}:{d.group(2)}" if d else "",
    }


def _msk_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=3)))


def minutes_left(post_ts: float, deadline: str, now: dt.datetime | None = None) -> float:
    """Минут до дедлайна в день поста (МСК); дедлайна нет — до конца дня поста."""
    now = now or _msk_now()
    msk = dt.timezone(dt.timedelta(hours=3))
    day = dt.datetime.fromtimestamp(post_ts, msk).date()
    hh, mm = (int(x) for x in (deadline or "23:59").split(":"))
    end = dt.datetime.combine(day, dt.time(hh, mm), msk)
    return (end - now).total_seconds() / 60


def latest_post(ctx, max_age_h: float = 20) -> dict | None:
    """Последний пост бота в канале сборок за max_age_h: {post_id, channel_id, ts, version, branch, deadline}."""
    mm = getattr(ctx.services, "mattermost", None)
    if not hasattr(mm, "channel_posts"):
        return None
    channel = str(ctx.settings.get("ride_bot.channel", "g5bff5uztffy3fxw4zprordu7y"))
    author = str(ctx.settings.get("ride_bot.author", "cp_adasbot-bot"))
    best = None
    for p in mm.channel_posts(channel, since_s=time.time() - max_age_h * 3600):
        if p.get("root_id", p["post_id"]) != p["post_id"] or p.get("author") != author:
            continue
        info = parse(p.get("text", ""))
        if info and (best is None or p["at"] > best["ts"]):
            best = {"post_id": p["post_id"], "channel_id": channel, "ts": p["at"], **info}
    return best


def want(ctx, key: str, mr: dict, desc: str = "", owner: bool = True) -> None:
    """Пометить работу «катать в ближайший накат» (ride.want в карточке); owner — попросил я сам."""
    card = units.get(ctx.ledger, key, "ride") or {}
    units.put(
        ctx.ledger,
        key,
        "ride",
        {**card, "want": True, "mr": mr, "desc": desc, "owner": owner, "at": time.time()},
        dry=ctx.dry_run,
    )


def when_ready(ctx, key: str, mr: dict, desc: str = "") -> None:
    """«Катать, когда будет готов»: гейт формулы AW позеленеет — open_items поставит ride.want (owner — я)."""
    card = units.get(ctx.ledger, key, "ride") or {}
    units.put(ctx.ledger, key, "ride", {**card, "when_ready": True, "mr": mr, "desc": desc}, dry=ctx.dry_run)


def candidates(ctx, version: str) -> list[dict]:
    """Работы с ride.want, ещё не накатанные в эту версию: [{key, mr, desc}]."""
    out = []
    for key, r in units.scan(ctx.ledger, "ride").items():
        if isinstance(r, dict) and r.get("want") and version not in (r.get("done") or []) and r.get("mr"):
            out.append({"key": key, "mr": r["mr"], "desc": r.get("desc", ""), "owner": bool(r.get("owner"))})
    return out


def queue_merge(ctx, post: dict, c: dict, reply_to: dict | None = None) -> int | None:
    """Задание ride.merge: слить MR в ветку наката с проверками, ответить в тред бота."""
    return queue.enqueue(
        ctx,
        RIDE_KIND,
        f"{post['version']}:{c['mr']['id']}",
        {
            "post": post,
            "key": c["key"],
            "mr": c["mr"],
            "desc": c.get("desc", ""),
            "work": c.get("work") or {},
            "reply_to": reply_to or {},
        },
    )


# --- джоба ride-bot ---------------------------------------------------------------------------------------------


@registry.agent("ride_bot.poll")
def poll(ctx, _p):
    post = latest_post(ctx)
    if not post or ctx.ledger.done("ride_bot", post["post_id"]):
        return []
    return [post]


@registry.agent("ride_bot.one")
def one(ctx, post: dict) -> dict:
    from ...core import autonomy

    left = minutes_left(post["ts"], post["deadline"])
    cands = candidates(ctx, post["version"])
    try:  # мои готовые работы сверх помеченных: подготовленные заранее (ride_prep) — тем же коммитом
        from . import ride_prep

        ws = ride_prep.works(ctx, master_conanfile(ctx))
        clash = ride_prep.clashes({k: w for k, w in ws.items() if ride_prep.prepared(ctx, k, w)})
        flagged = {c["key"] for c in cands}
        for c in cands:  # помеченное мной — работа как есть (даже если «не готово» по правилам)
            c["work"] = ws.get(c["key"]) or {
                "adcu": c["mr"] if c["mr"].get("project") == ride_prep_project() else None,
                "pkgs": [],
                "title": c.get("desc", ""),
            }
        for key, w in ws.items():
            if key in flagged or not ride_prep.prepared(ctx, key, w) or any(key in ks for ks in clash.values()):
                continue
            mr = ride_prep.mrs_of(w)[0]
            cands.append({"key": key, "mr": mr, "desc": w.get("title", ""), "owner": False, "work": w})
        if clash:
            ctx.report(
                "ride-bot",
                f"❗ к тебе: накат {post['version']} — один пакет в нескольких работах, какую катать? "
                + "; ".join(f"{n}: {', '.join(ks)}" for n, ks in clash.items())
                + " — «@qwen закинь ADAS-N в накат»",
                once=f"ride:{post['version']}:clash",
            )
    except Exception as e:  # noqa: BLE001 — без списка работ — как раньше, по пометкам
        ctx.log.info(f"ride_bot: готовые работы не посчитаны ({type(e).__name__}: {e})")

    def mode(c) -> str:  # попросил я — рамка ride_merge (я); пометил демон сам — ride_auto (инициатива)
        return (
            autonomy.mode(ctx, "ride_merge", owner=True) if c["owner"] else autonomy.mode(ctx, "ride_auto", owner=False)
        )

    go = [c for c in cands if mode(c) in ("auto", "notify")]
    if left < 2 * BUILD_MIN:  # без подготовки — две сборки (от master и на ветке наката): не успеть — только готовое
        from . import ride_prep

        slow = [c for c in go if not ride_prep.prepared(ctx, c["key"], c.get("work") or {})]
        if slow and left >= BUILD_MIN:
            go = [c for c in go if c not in slow]
            ctx.report(
                "ride-bot",
                f"накат {post['version']}: до дедлайна {int(left)} мин — неподготовленное не успеть собрать дважды, "
                f"не докидываю: {', '.join(c['key'] for c in slow)}",
                once=f"ride:{post['version']}:slow",
            )
    queued, asked = [], [c["key"] for c in cands if c not in go]
    if cands and left < BUILD_MIN:
        ctx.report(
            "ride-bot",
            f"❗ накат {post['version']}: до дедлайна {int(left)} мин — сборку с проверкой не успеть, "
            f"не докидываю: {', '.join(c['key'] for c in cands)}",
            once=f"ride:{post['version']}:late",
        )
        go, asked = [], []
    if go:
        for c in go:
            if queue_merge(ctx, post, c):
                queued.append(c["key"])
        if queued:
            ctx.report(
                "ride-bot",
                f"накат {post['version']} (до {post['deadline'] or 'конца дня'}): проверяю и докидываю "
                f"{', '.join(queued)} — сборка adcu, тесты, «чужое не тронуто»; итог — в тред бота",
                once=f"ride:{post['version']}:queued",
            )
    if asked:
        ctx.report(
            "ride-bot",
            f"❗ к тебе: накат {post['version']} до {post['deadline'] or 'конца дня'} — готовы {', '.join(asked)}: "
            f"«@qwen закинь {asked[0]} в накат»",
            once=f"ride:{post['version']}:ask",
        )
    if not ctx.dry_run:
        ctx.ledger.mark("ride_bot", post["post_id"])
    return {"version": post["version"], "queued": queued, "asked": asked, "left_min": int(left)}


def master_conanfile(ctx) -> str:
    from ...services import aw_migration

    src = aw_migration.fetch(ctx, "master")
    return src.show("conan/conanfile.py") if src else ""


def ride_prep_project() -> str:
    from ...services.aw_migration import PROJECT

    return PROJECT


@registry.agent("ride_bot.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"ride_bot: постов {len(results)}, докидываю {sum(len(r['queued']) for r in results)}")
    return {"posts": len(results), "details": results}


ride_bot = registry.pipeline("ride_bot", [Produce(lambda ctx: None), poll, ForEach(one, on_error="collect"), report])


# --- задание ride.merge -----------------------------------------------------------------------------------------


def ride_text(r: dict, mr: dict, key: str, desc: str, checklist: str = "", mrs: list[str] | None = None) -> str:
    """Ответ в тред бота: что докинуто (одним коммитом — все MR работы) и чем проверено."""
    iid = mr["id"].rsplit("!", 1)[-1]
    link = f"[!{iid}]({mr.get('web_url', '')})" if mr.get("web_url") else f"!{iid}"
    what = desc or mr.get("title", "")
    lines = [f"Докинул {', '.join(mrs) if mrs and len(mrs) > 1 else link} ({key}): {what}"]
    checks = [
        "собрано заранее от master",
        "сборка adcu и тесты на ветке наката",
        "чужие ноды atom_app и пины не тронуты",
    ]
    if r.get("nodes"):
        checks.append("меняются ноды: " + ", ".join(r["nodes"]))
    if r.get("pins"):
        checks.append("пины: " + "; ".join(r["pins"]))
    if r.get("resolved"):
        checks.append("конфликт с правками дня разрешён только в накате (MR не менялся): " + ", ".join(r["resolved"]))
    lines.append("Проверено: " + "; ".join(checks) + f". Коммит {r.get('sha', '')}.")
    if checklist:
        lines.append(checklist)
    return "\n".join(lines)


@queue.handler(RIDE_KIND)
def run_merge(ctx, p: dict) -> dict:
    from ..inbox.ride_pin import pick

    post, mr, key = p["post"], p["mr"], p["key"]
    left = minutes_left(post["ts"], post["deadline"])
    if left < BUILD_MIN / 2:
        ctx.report(
            key,
            f"❗ накат {post['version']}: дедлайн через {int(left)} мин — {key} не докинул",
            once=f"ride:{post['version']}:{key}:late",
        )
        return {"refused": "дедлайн"}
    from . import ride_prep

    w = p.get("work") or {"adcu": mr if mr.get("project") == ride_prep_project() else None, "pkgs": [], "title": ""}
    prep = ride_prep.prepared(ctx, key, w)
    if not prep:  # не подготовлено заранее (помечено поздно / heads сменились) — готовлю сейчас, от master
        made = ride_prep.run_prepare(ctx, {"key": key, "work": w})
        prep = ride_prep.prepared(ctx, key, w) if made.get("ok") else {}
        if not prep:
            return made  # причина уже у тебя (ride_prep.fail)
    resolve = None
    if minutes_left(post["ts"], post["deadline"]) >= 2 * BUILD_MIN:  # разрешение + сборка — успеваем

        def resolve(path: str, files: list[str]) -> None:
            """Конфликт с чужими правками дня — ход сессии задачи в чекауте ветки наката (MR не трогается)."""
            from ..taskctx import coder_turn, engine, repo_dir, task_session

            eng = engine(ctx, "task")
            rd = repo_dir(ctx, path)
            prompt = prompts.render(
                "task.ride_conflict",
                branch=post["branch"],
                key=key,
                files="\n".join(f"- {rd}/{f}" for f in files),
                repo_dir=rd,
            )
            coder_turn(ctx, prompt, key=key, sid=task_session(ctx, key, eng), repo_path=path, tag="ride-conflict", eng=eng)

    r = pick(ctx, post["branch"], prep, ref=f"{key} → {post['branch']}", resolve=resolve)
    if r.get("ok"):
        card = units.get(ctx.ledger, key, "ride") or {}
        units.put(
            ctx.ledger, key, "ride", {**card, "done": (card.get("done") or []) + [post["version"]]}, dry=ctx.dry_run
        )
        checklist = (units.get(ctx.ledger, key, "ride_checklist") or {}).get("text", "")
        text = ride_text(r, mr, key, p.get("desc", ""), checklist, prep.get("mrs") or [])
        mm = ctx.services.mattermost
        mm.reply(post["channel_id"], text, root_id=post["post_id"])
        to = p.get("reply_to") or {}
        if to.get("channel"):
            mm.reply(
                to["channel"],
                f"докинул в {post['branch']}, коммит {r['sha']} — ответил в треде бота",
                root_id=to.get("root"),
            )
        units.event(ctx.ledger, key, "накат", f"в {post['branch']} ({r['sha']})", "", dry=ctx.dry_run)
    else:
        why = r.get("refused") or ("dry" if r.get("dry") else "?")
        ctx.report(key, f"❗ к тебе: {key} не докинул в {post['branch']}: {why}", once=f"ride:{post['version']}:{key}")
    return r
