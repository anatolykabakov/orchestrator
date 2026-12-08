"""Накатный бот: пост «Сборка на накат (Г.НН.Д)» → мои готовые работы — MR в ветку наката, с проверками.

18.11: в ветку наката сами не пушим — работа одним проверенным коммитом уходит в свою ветку `orc/ride-<версия>-<тикет>`
и MR в `test/Г.НН.Д`; в описании MR и в треде бота коротко: что меняется, есть ли конфликты, что совмещено в один
пакет. Вливает владелец наката.

Бот (`ride_bot.author`, по умолчанию cp_adasbot-bot) по рабочим дням постит в канал сборок (`ride_bot.channel`):
ветку `test/Г.НН.Д` adcu_soc_sw, дедлайн («до 16:30 МСК»), упоминания владельцев доменов; в треде — описание
изменения 1–2 предложения. Это основной путь на машину (ROADMAP AW-миграции, S8).

Кроме помеченных — мои готовые работы (care/ride_works, 18.11): тикет → MR adcu (squash) и MR пакетов (пины
сборок `@atom/mr-N`). Пост бота появляется заранее — работа идёт прямо в ветку наката одним коммитом, одна сборка
(ride_pin.ride_work: конфликт с правками дня — модель, lock ветки по её графу, «чужое не тронуто», сборка перед push).
Пакет в нескольких работах — не катаю сам, спрашиваю какую.

Кандидат в накат — мой открытый MR adcu, который я пометил «катать» (карточка работы `ride.want`: «@qwen закинь
ADAS-N в накат», когда поста ещё нет). На новый пост: рамки `ride_auto` (инициатива демона) — auto / notify:
задание ride.merge в очередь; ask — строка мне с командой. Задание (ride_pin.ride_work) до push проверяет: squash MR
и пины без конфликтов в коде (с правками дня — разрешает модель), «чужое не тронуто» (меняются только ноды atom_app и пины самого MR), сборка adcu + тесты;
успело до дедлайна — ответ в тред бота (что докинуто, проверки, чек-лист заезда), не успело — мне.
"""

from __future__ import annotations

import datetime as dt
import re
import time

from orchestrator.core import ForEach, registry
from orchestrator.core.context import mr_short
from orchestrator.services import units
from orchestrator.agents.inbox import queue

RIDE_KIND = "ride.merge"
_TITLE = re.compile(r"Сборка на накат\s*\((\d{4}\.\d{1,2}\.\d)\)")
_DEADLINE = re.compile(r"до\s*\**\s*(\d{1,2}):(\d{2})")
BUILD_MIN = 20  # сборка adcu + тесты на слиянии (~8 мин) с запасом на очередь тяжёлых работ


def parse(text: str) -> dict | None:
    """Пост бота → {version, branch, deadline: "HH:MM" | ""}; не пост наката — None."""
    from orchestrator.agents.care.ride.ride_pin import branch_of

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
    mm = ctx.services.mattermost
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


def _mr_open(ctx, mr: dict) -> bool | None:
    """Открыт ли MR сейчас (None — не узнать: GitLab не ответил / офлайн-фейк)."""
    gl = ctx.services.gitlab
    if not mr.get("id") or "!" not in mr["id"]:
        return None
    proj, iid = mr["id"].rsplit("!", 1)
    try:
        return (gl.mr_state(proj, int(iid)) or {}).get("state") == "opened"
    except Exception:  # noqa: BLE001
        return None


def candidates(ctx, version: str) -> list[dict]:
    """Работы с ride.want, ещё не накатанные в эту версию и с ОТКРЫТЫМ MR: [{key, mr, desc}].
    24.11: adcu!2918 (ADAS-54976) смержен в master 20.11, ветка наката 2026.48.2 от master его уже содержит, а пометка
    «катать» осталась в карточке — задание наката встало в очередь. Смерженный / закрытый MR — пометка снимается."""
    out = []
    for key, r in units.scan(ctx.ledger, "ride").items():
        if not (isinstance(r, dict) and r.get("want") and version not in (r.get("done") or []) and r.get("mr")):
            continue
        if _mr_open(ctx, r["mr"]) is False:
            ctx.log.info(
                f"ride_bot: {key} — {r['mr'].get('id')} уже не открыт (смержен/закрыт), пометку «катать» снимаю"
            )
            if not ctx.dry_run:
                units.put(ctx.ledger, key, "ride", {**r, "want": False, "when_ready": False}, dry=ctx.dry_run)
            continue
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


def queue_next(ctx, c: dict, reply_to: dict | None = None, when_ready: bool = False) -> int | None:
    """Моя просьба катать, а поста наката нет (или «когда будет готов»): задание ride.merge с условием — ждёт пост
    с запасом до дедлайна (и зелёный гейт формулы при when_ready); дальше тот же путь, что с постом."""
    return queue.enqueue(
        ctx,
        RIDE_KIND,
        f"next:{c['mr']['id']}",
        {"key": c["key"], "mr": c["mr"], "desc": c.get("desc", ""), "reply_to": reply_to or {}, "when_ready": when_ready},
    )


NEXT_WAIT_H = 72  # «в ближайший накат»: посты по рабочим дням — с запасом на выходные


def _next_post(ctx, p: dict) -> dict | None:
    """Условие задания без поста: MR открыт, гейт зелёный (when_ready), есть пост с запасом на сборку → пост;
    MR уже не открыт → None; иначе Later."""
    from orchestrator.core.errors import Later

    if _mr_open(ctx, p["mr"]) is False:
        return None
    if p.get("when_ready") and not (units.get(ctx.ledger, p["key"], "ride") or {}).get("gate_green"):
        raise Later(f"{p['key']}: ждём зелёный гейт формулы", 1800, wait_h=NEXT_WAIT_H)
    post = latest_post(ctx)
    if not post or minutes_left(post["ts"], post["deadline"]) < BUILD_MIN:
        raise Later(f"{p['key']}: ждём пост наката", 900, wait_h=NEXT_WAIT_H)
    return post


# --- джоба ride-bot ---------------------------------------------------------------------------------------------


def poll(ctx, _p):
    """Пост наката — на каждом тике до дедлайна, не один раз: работа может стать готовой позже поста
    (18.11: пакет navigation!418 публиковался после поста 2026.47.3). Повторов нет: задание наката уникально
    по (версия, MR), строки мне — once."""
    post = latest_post(ctx)
    if not post or minutes_left(post["ts"], post["deadline"]) <= 0:
        return []
    return [post]


def one(ctx, post: dict) -> dict:
    from orchestrator.core import autonomy

    left = minutes_left(post["ts"], post["deadline"])
    cands = candidates(ctx, post["version"])
    try:  # мои готовые работы сверх помеченных — тем же путём, одним коммитом в ветку наката
        from orchestrator.agents.care.ride import ride_works

        all_ws = ride_works.works(ctx, master_conanfile(ctx), include_blocked=True)
        ws = {k: w for k, w in all_ws.items() if not w.get("blocked")}
        # конфликт — по всем работам, и ожидающим тоже: 18.11 ADAS-52713 ждала navigation!418, выпала из проверки,
        # и ADAS-52774 (тот же LMB) пошла в накат «без соперника»
        clash = ride_works.clashes(all_ws)
        waiting = [c for c in cands if all_ws.get(c["key"], {}).get("blocked")]
        for c in waiting:  # помеченное, но часть работы ещё не готова — ждёт (пост смотрится каждый тик)
            ctx.log.info(f"ride_bot: {c['key']} ждёт — {all_ws[c['key']]['blocked']}")
        cands = [c for c in cands if c not in waiting]
        flagged = {c["key"] for c in cands} | {c["key"] for c in waiting}
        for c in cands:  # помеченное мной — работа как есть (даже если «не готово» по правилам)
            c["work"] = ws.get(c["key"]) or {
                "adcu": c["mr"] if c["mr"].get("project") == ride_project() else None,
                "pkgs": [],
                "title": c.get("desc", ""),
            }
        # в конфликте с помеченной мной работой побеждает она: остальные не катятся и вопроса нет
        clash = {n: ks for n, ks in clash.items() if not set(ks) & flagged}
        rivals = {
            k for c in cands + waiting for ks in ride_works.clashes(all_ws).values() if c["key"] in ks for k in ks
        }
        for key, w in ws.items():
            if key in flagged or key in rivals or any(key in ks for ks in clash.values()):
                continue
            mr = ride_works.mrs_of(w)[0]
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
    go = [c for c in go if _combined(ctx, post, c)]  # пакет уже пинован другим — сначала собрать вместе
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
    return {"version": post["version"], "queued": queued, "asked": asked, "left_min": int(left)}


def _combined(ctx, post: dict, c: dict) -> bool:
    """Пакеты работы, уже пинованные в ветке наката другими (не как в master), — совместить (care/ride_combine):
    их коммит + коммиты моего MR, своя сборка. Готово — подставить её в работу и разрешить заменить их пин; нет —
    работа ждёт (пост смотрится каждый тик), совмещение идёт заданием и продвигается здесь же."""
    from orchestrator.agents.care.ride import ride_combine as RC

    w = c.get("work") or {}
    if not w.get("pkgs"):
        return True
    gl = ctx.services.gitlab
    items = RC.plan(gl.raw_file(ride_project(), "conan/conanfile.py", post["branch"]), master_conanfile(ctx), w)
    if not items:
        return True
    subst, supersede, ready = {}, {}, True
    for it in items:
        k = RC.ckey(post["version"], it)
        ent = RC.entry(ctx, c["key"], k)
        if not ent:
            RC.queue_combine(ctx, c["key"], post, it)
            ctx.log.info(f"ride_bot: {c['key']} — {it['pkg']} уже в накате ({it['their']}), совмещаю")
            ready = False
            continue
        ent = RC.advance(ctx, c["key"], k, ent)
        if ent.get("status") != "published":
            ready = False
            continue
        subst[it["ours"]], supersede[it["pkg"]] = ent["ref"], it["their"]
    if not ready:
        return False
    c["work"] = {
        **w,
        "pkgs": [{**p, "refs": [subst.get(r, r) for r in p["refs"]]} for p in w["pkgs"]],
        "combined": supersede,
    }
    return True


def master_conanfile(ctx) -> str:
    from orchestrator.services.aw import migration as aw_migration

    src = aw_migration.fetch(ctx, "master")
    return src.show("conan/conanfile.py") if src else ""


def ride_project() -> str:
    from orchestrator.services.aw.migration import PROJECT

    return PROJECT


def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"ride_bot: постов {len(results)}, докидываю {sum(len(r['queued']) for r in results)}")
    return {"posts": len(results), "details": results}


ride_bot = registry.pipeline("ride_bot", [poll, ForEach(one, on_error="collect"), report])


# --- задание ride.merge -----------------------------------------------------------------------------------------


def _without_key(text: str, key: str) -> str:
    """Заголовок MR обычно уже начинается с тикета — второй раз его не повторяем."""
    return re.sub(rf"^\s*{re.escape(key)}\s*[:—-]\s*", "", text)


def _jira(ctx) -> str:
    return str(ctx.settings.get("jira.url", "https://jira.e-kama.com"))


def _mr_link(mr_id: str, host: str) -> str:
    proj, _, iid = mr_id.rpartition("!")
    return f"[{mr_short(mr_id)}]({host}/{proj}/-/merge_requests/{iid})" if host and proj else mr_short(mr_id)


def ride_text(
    r: dict, mr: dict, key: str, desc: str, checklist: str = "", mrs: list[str] | None = None, jira: str = ""
) -> str:
    """Коротко для MR в накат и треда бота: что меняется, конфликты, что совмещено в один пакет, чем проверено.
    Тикет и MR — ссылками markdown (MM и GitLab): голый URL и «KEY: KEY: …» в посте 19.11."""
    what = _without_key(desc or mr.get("title", ""), key)
    host = r.get("host", "")
    ticket = f"[{key}]({jira.rstrip('/')}/browse/{key})" if jira else key
    src = ", ".join(_mr_link(m, host) for m in r.get("mr_ids") or []) or ", ".join(mrs or r.get("mrs") or [])
    ride = f" → MR в накат {_mr_link(r['mr'], host)}" if r.get("mr") else ""
    lines = [f"{ticket} — {what}" + (f" ({src})" if src else "") + ride]
    change = []
    if r.get("nodes"):
        change.append("ноды " + ", ".join(r["nodes"]))
    if r.get("pins"):
        change.append("пины " + "; ".join(r["pins"]))
    lines.append("Что меняется: " + ("; ".join(change) or "код MR"))
    lines.append(
        "Конфликты: "
        + (
            "с правками дня в " + ", ".join(r["resolved"]) + " — разрешены только в накате, MR не менялся"
            if r.get("resolved")
            else "нет"
        )
    )
    if r.get("combined"):
        lines.append(
            "Совмещено в один пакет: " + "; ".join(f"{n} — уже залитый {t} + мой MR" for n, t in r["combined"].items())
        )
    lines.append(
        f"Проверено: сборка adcu и тесты на ветке наката, чужие ноды и пины не тронуты. Коммит {r.get('sha', '')}."
    )
    if checklist:
        lines.append(checklist)
    return "\n".join(lines)


@queue.handler(RIDE_KIND)
def run_merge(ctx, p: dict) -> dict:
    from orchestrator.agents.care.ride.ride_pin import ride_work

    mr, key = p["mr"], p["key"]
    post = p.get("post") or _next_post(ctx, p)
    if post is None:
        return {"refused": f"{mr['id']} уже не открыт (смержен/закрыт)"}
    left = minutes_left(post["ts"], post["deadline"])
    if left < BUILD_MIN / 2:
        ctx.report(
            key,
            f"❗ накат {post['version']}: дедлайн через {int(left)} мин — {key} не докинул",
            once=f"ride:{post['version']}:{key}:late",
        )
        return {"refused": "дедлайн"}
    resolve = None
    if minutes_left(post["ts"], post["deadline"]) >= 2 * BUILD_MIN:  # разрешение + сборка — успеваем

        def resolve(path: str, files: list[str]) -> None:
            from orchestrator.agents.taskctx import ride_conflict_turn

            ride_conflict_turn(ctx, key, path, files, post["branch"], "ride-conflict")

    w = p.get("work") or {"adcu": mr if mr.get("project") == ride_project() else None, "pkgs": [], "title": ""}
    r = ride_work(
        ctx, post["branch"], w, key, ref=f"{key} → {post['branch']}", resolve=resolve, supersede=w.get("combined") or {}
    )
    if r.get("ok"):  # MR в ветку наката (сами не пушим, 18.11): описание — тот же короткий текст
        gl = ctx.services.gitlab
        host = gl.host().rstrip("/")
        r["host"] = f"https://{host}" if host and "://" not in host else host
        what = _without_key(p.get("desc") or w.get("title") or mr.get("title", ""), key)
        title = f"{key}: {what} → накат {post['version']}"[:250]
        mid = gl.create_mr(
            ride_project(),
            r["source"],
            post["branch"],
            title,
            ride_text(r, mr, key, p.get("desc", ""), jira=_jira(ctx)),
        )
        if not mid:
            from urllib.parse import quote

            got = (
                gl.cli.json(
                    "GET",
                    f"/api/v4/projects/{gl._enc(ride_project())}/merge_requests?state=opened"
                    f"&source_branch={quote(r['source'], safe='')}&target_branch={quote(post['branch'], safe='')}",
                )
                or []
            )
            mid = f"{ride_project()}!{got[0]['iid']}" if got else ""
        if not mid:
            ctx.report(key, f"❗ к тебе: накат {post['version']}: ветка {r['source']} запушена, MR не открылся")
            return {"refused": "MR не открылся", **r}
        r["mr"] = mid
        r["mr_url"] = _mr_link(mid, r["host"])
        card = units.get(ctx.ledger, key, "ride") or {}
        units.put(
            ctx.ledger,
            key,
            "ride",
            {
                **card,
                "done": (card.get("done") or []) + [post["version"]],
                # MR в ветку наката по версии: задача ехала, только если он влит (care/ride_review)
                "ride_mrs": {**(card.get("ride_mrs") or {}), post["version"]: mid},
            },
            dry=ctx.dry_run,
        )
        checklist = (units.get(ctx.ledger, key, "ride_checklist") or {}).get("text", "")
        text = ride_text(r, mr, key, p.get("desc", ""), checklist, jira=_jira(ctx))
        mm = ctx.services.mattermost
        mm.reply(post["channel_id"], text, root_id=post["post_id"])
        to = p.get("reply_to") or {}
        if to.get("channel"):
            mm.reply(
                to["channel"],
                f"открыл MR в {post['branch']}: {_mr_link(r['mr'], r.get('host', ''))} — ответил в треде бота",
                root_id=to.get("root"),
            )
        units.event(ctx.ledger, key, "накат", f"MR в {post['branch']}: {r['mr']}", "", dry=ctx.dry_run)
    else:
        why = r.get("refused") or ("dry" if r.get("dry") else "?")
        ctx.report(key, f"❗ к тебе: {key} не докинул в {post['branch']}: {why}", once=f"ride:{post['version']}:{key}")
    return r
