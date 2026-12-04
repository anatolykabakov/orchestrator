"""Открытые пункты работы — чтобы задача не висла молча (docs/assistant_plan.md, «Открытые пункты»).

Аудит 17.11: ~120 «❗ к тебе» за неделю ушли строкой в канал и больше не отслеживались; шаги «демон» в «до закрытия»
никто не запускал; ожидания других — без возраста; Need Info — «ответить (я)» по статусу, хотя в комментарии был план.
Теперь у единицы работы (services/units, поле open) — список пунктов:
{id, kind, ref, what, owner: я|демон|другие, who, src, link, since, closed_at, note, nudged, tries, task, blocks}.

Откуда: каждое «❗ к тебе» (Context.report → capture), шаги «до закрытия» (close_plan → sync_steps), пререквизиты задачи
(needs плана, комментарии, команды @qwen wait — from_needs). Как закрывается (джоба open-items, раз в 30 мин; мерж и
бамп пина — сразу событиями care/watch) — по kind:
- merge / release / review / approval / ride / answer / package / manual — пререквизиты (ждём других);
- build — сборка пакета MR задачи опубликована (или вышел stable): шаг с пином на него ждал (care/dep_pin);
- thread — тред GitLab решён или в нём ответил я / ассистент; mr_ci — CI MR не красный или MR закрыт;
- mr_head — в MR новый коммит; review_gap / analysis — ревью задачи / выводы анализа стали полными;
- ticket_done — тикет закрыт; job_green — джоба больше не падает у других; jira_reply — ответ в тикете после
  комментария; mention — я написал в треде после упоминания; step — шаг исчез из «до закрытия»;
- без проверки (note) — истекает через open_items.expire_days.
Реакции: демон — сам ставит в работу (task.resume, рамки autonomy.self_steps; ≤ 2 попыток, потом — мне);
другие — «дождались» → продолжение задачи (blocks), висит prereqs.nudge_days — напоминание; я — напоминание через
nudge_days, дальше раз в неделю. Видно: дайджест «⏳ ВИСИТ», orc_status, «@qwen что висит».
"""

from __future__ import annotations

import hashlib
import re
import threading
import time

from orchestrator.core import ForEach, Produce, registry
from orchestrator.services import identity, units

ME, DAEMON, OTHERS = "я", "демон", "другие"
INBOX = "inbox"  # пункты без работы (упоминания, лички)
PREREQ = ("merge", "release", "package", "build", "review", "approval", "ride", "answer", "manual")
RESUME_KIND = "task.resume"
TASK_KINDS = ("task.run", RESUME_KIND, "task.land")  # работа над задачей: прогон, продолжение, посадка (inbox/queue)
UNMERGED = "закрыт без мержа"  # пункт merge/release: MR закрыли — ждать нечего, но и продолжать задачу нельзя
_MR = re.compile(r"\b([\w.-]+(?:/[\w.-]+)+)!(\d+)\b")
_RELEASE = re.compile(r"релиз|выпуск|выпустить|тег|зарелиж|опубликов", re.I)
# «бэг» сам по себе — не заезд: анализ по записанному бэгу его упоминает (ADAS-52487, 19.11 — «бэг скачан»)
_RIDE = re.compile(r"заезд|проезд|на машине|ездящ", re.I)
_NOTHING = re.compile(r"^\W*(ничего|нет)\b[^.:;]{0,40}(блокир|ждать|ждём|ждем|не нужно)", re.I)
_PIN = re.compile(r"пин|запин|верси|бамп|bump", re.I)
_ANSWER = re.compile(r"ответ[аи]?\b|уточнить у|спросить у|подтвержд", re.I)
# условие, а не ожидание: «Фиксы (если вердикт «нет») — отдельными MR…» (04.12 ADAS-55514: блокирующий manual
# висел 9 дн. после влитых фиксов и сданного вердикта — задача не закрывалась). Условие — в начале фразы.
_CONDITIONAL = re.compile(r"^.{0,60}?\b(если|при необходимости|по необходимости|в случае|при условии)\b", re.I)


# --- хранение ------------------------------------------------------------------------------------------------
def items(led, unit: str) -> list[dict]:
    return list(units.get(led, unit, "open").get("items") or [])


def open_list(led, unit: str, owner: str = "") -> list[dict]:
    return [p for p in items(led, unit) if not p.get("closed_at") and (not owner or p["owner"] == owner)]


# Пункты единицы работы — один JSON в state: «прочитать → поправить → записать». Джобы — потоки одного процесса
# (open_items.check, событие mr.merged, план, отметка из чата): без лока второй писатель затирал закрытие первого
# (аудит 28.11). RLock — функции зовут друг друга (check → close).
_LOCK = threading.RLock()


def _locked(fn):
    import functools

    @functools.wraps(fn)
    def wrap(*a, **kw):
        with _LOCK:
            return fn(*a, **kw)

    return wrap


def _save(ctx, unit: str, rows: list[dict]) -> None:
    keep = [p for p in rows if not p.get("closed_at")] + [p for p in rows if p.get("closed_at")][-30:]
    units.put(ctx.ledger, unit, "open", {"items": keep} if keep else None, dry=ctx.dry_run)


@_locked
def add(
    ctx,
    unit: str,
    kind: str,
    ref: str,
    what: str,
    *,
    owner: str = OTHERS,
    who: str = "",
    src: str = "",
    link: str = "",
    task: str = "",
    blocks: bool = False,
) -> dict | None:
    """Новый пункт (тот же kind+ref+owner открытый — не дублируем, обновляем текст). → запись или None."""
    if not unit:
        return None
    rows = items(ctx.ledger, unit)
    same = next(
        (p for p in rows if p["kind"] == kind and p["ref"] == ref and p["owner"] == owner and not p.get("closed_at")),
        None,
    )
    if same:
        if what and same["what"] != what[:240]:
            same["what"] = " ".join(what.split())[:240]
            _save(ctx, unit, rows)
        return None
    row = {
        "id": hashlib.sha1(f"{unit}|{kind}|{ref}|{owner}|{time.time()}".encode()).hexdigest()[:8],
        "kind": kind,
        "ref": ref,
        "what": " ".join(what.split())[:240],
        "owner": owner,
        "who": who,
        "src": src,
        "link": link,
        "since": time.time(),
        "task": task,
        "blocks": blocks,
        "tries": 0,
    }
    _save(ctx, unit, rows + [row])
    if owner == OTHERS:
        units.event(ctx.ledger, unit, "ждём", row["what"], link, dry=ctx.dry_run)
    return row


@_locked
def _park(ctx, unit: str, pid: str, note: str) -> None:
    """Пункт, которого не дождаться (MR закрыт без мержа): открытым, ко мне, без перепроверок."""
    rows = items(ctx.ledger, unit)
    hit = next((p for p in rows if p["id"] == pid and not p.get("closed_at")), None)
    if hit:
        hit.update(owner=ME, dead=True, note=note[:200])
        _save(ctx, unit, rows)


@_locked
def close(ctx, unit: str, pid: str, note: str) -> dict | None:
    rows = items(ctx.ledger, unit)
    hit = next((p for p in rows if p["id"] == pid and not p.get("closed_at")), None)
    if not hit:
        return None
    hit.update(closed_at=time.time(), note=note[:200])
    _save(ctx, unit, rows)
    units.event(
        ctx.ledger,
        unit,
        "закрыто" if hit["owner"] != OTHERS else "дождались",
        f"{hit['what']} — {note}"[:280],
        hit.get("link", ""),
        dry=ctx.dry_run,
    )
    return hit


# --- источники -----------------------------------------------------------------------------------------------
_CAPTURE = (  # ключ «❗ к тебе» → (kind, ref) — как закрывать
    (re.compile(r"^fc:(.+#[0-9a-f]+):"), "thread"),
    (re.compile(r"^review-handoff:(.+?):([0-9a-f]+)$"), "thread"),
    (re.compile(r"^fp:(.+?)@"), "mr_ci"),
    (re.compile(r"^(?:precheck|pins):(.+@[0-9a-f]+)"), "mr_head"),
    (re.compile(r"^task_review(?:\.work)?:([A-Z][A-Z0-9]+-\d+):"), "review_gap"),
    (re.compile(r"^analysis_review:([A-Z][A-Z0-9]+-\d+):"), "analysis"),
    (re.compile(r"^jira_close\.(?:ask|progress):([A-Z][A-Z0-9]+-\d+):"), "ticket_done"),
    (re.compile(r"^common:(.+?):(.+):\d{8}$"), "job_green"),
    (re.compile(r"^(?:mention|follow|follow-ask|mention-work):(\w+)$"), "mention"),
    (re.compile(r"^jc:(\d+)$"), "jira_reply"),
    (re.compile(r"^ride:(\d{4}\.\d+\.\d+):"), "ride_round"),  # ride_bot: всё про накат этой версии
)
_SKIP = ("prereq:", "open:", "interventions:", "work:")


def capture(ctx, target, text: str, once: str) -> None:
    """«❗ к тебе» из любой джобы (Context.report) → открытый пункт «мой ход» с правилом закрытия по ключу once."""
    if ctx.dry_run or "❗ к тебе" not in text or not once or once.startswith(_SKIP):
        return
    if isinstance(target, dict) and target.get("id"):
        unit, link = units.unit(target), target.get("web_url", "")
        if "!" not in str(target.get("id")) and re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", str(target["id"])):
            unit = target["id"]
    elif isinstance(target, str) and re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", target):
        unit, link = target, ""
    else:
        unit, link = INBOX, ""
    kind, ref = "note", once
    for rx, k in _CAPTURE:
        m = rx.match(once)
        if m:
            kind = k
            ref = (
                "#".join(m.groups())
                if k == "thread" and len(m.groups()) == 2
                else (f"{m.group(1)}|{m.group(2)}" if k == "job_green" else m.group(1))
            )
            break
    if kind == "jira_reply":
        ref = f"{unit}#{ref}"
    mm = re.search(r"\]\((https?://[^)]+)\)", text)
    what = re.sub(r"^.*?❗ к тебе:\s*", "", text)
    add(ctx, unit, kind, ref, what, owner=ME, src=once.split(":", 1)[0], link=link or (mm.group(1) if mm else ""))


def from_needs(ctx, unit: str, needs: str, source: str = "plan", skip_waited: bool = False) -> list[dict]:
    """needs плана задачи / текст команды → пререквизиты (ждём других, blocks): MR (влит / выпущен), пакет,
    заезд, ответ; ничего не распознано — manual (закрывается командой @qwen «дождались»).
    «Ничего блокирующего нет» — пререквизитов нет; у задачи-анализа (план type=analysis) нет пина и заезда с фиксом."""
    from orchestrator.services.facts import packages

    text = " ".join((needs or "").split())
    if not text or _NOTHING.match(text):
        return []
    analysis = (units.get(ctx.ledger, unit, "plan") or {}).get("type") == "analysis"
    # 26.11 (ревью): needs пишутся в конце КАЖДОГО прогона задачи (remember) — закрытый пункт (дождались сборки,
    # MR влит) заводился заново, тут же закрывался → task.resume → полный план → те же needs → по кругу. Дождались
    # то же самое — не ждём снова. 27.11 (ревью): только при тех же needs (skip_waited) — новый фикс снова ждёт заезда
    # и пина с тем же текстом пункта, а просьба «жди» из чата — всегда новый пункт.
    waited = (
        {(p["kind"], p["ref"], p.get("what", "")) for p in items(ctx.ledger, unit) if p.get("closed_at")}
        if skip_waited
        else set()
    )

    recognized: list[str] = []  # распознано (в т.ч. уже дождались) — не manual

    def put(ctx, unit, kind, ref, what, **kw):
        seen = (kind, ref, " ".join(what.split())[:240])  # как add хранит what
        recognized.append(kind)
        return None if seen in waited else add(ctx, unit, kind, ref, what, **kw)

    out = []
    release = bool(_RELEASE.search(text))
    built = []
    if not analysis:  # пакет из моего открытого MR задачи: ждём не мержа и тега, а его сборки (care/dep_pin)
        from orchestrator.agents.care.mr.dep_pin import task_packages

        try:
            built = task_packages(ctx, unit, text)
        except Exception as e:  # noqa: BLE001 — GitLab недоступен: обычные пункты (мерж/тег), без build
            ctx.log.warn(f"open_items {unit}: пакеты задачи не проверены ({type(e).__name__})")
    covered = {mr for _n, _p, mr in built}
    for proj, iid in dict.fromkeys(_MR.findall(text)):
        ref = f"{proj}!{iid}"
        if ref in covered:  # 26.11 (ревью): release по тому же MR держал задачу до тега при готовой сборке
            continue
        out.append(
            put(
                ctx,
                unit,
                "release" if release else "merge",
                ref,
                f"{'выпуск пакета из' if release else 'мерж'} {ref}",
                src=source,
                blocks=True,
            )
        )
    # пакет — только в той же фразе, что «пин/бамп/версия»: 04.12 ADAS-52487 «replay гоняет ноды navigation» в другой
    # фразе needs завёл блокирующий «пин navigation в MR задачи»
    clauses = [c for c in re.split(r"[.;\n]", text) if _PIN.search(c)] if not analysis and not release else []
    for name in packages() if clauses else ():
        if any(re.search(rf"\b{re.escape(name)}\b", c, re.I) for c in clauses):
            out.append(put(ctx, unit, "package", name, f"пин {name} в MR задачи", src=source, blocks=True))
    for name, project, mr in built:
        out.append(put(ctx, unit, "build", f"{name}@{project}", f"сборка {name} в {mr}", src=source, blocks=True))
    if _RIDE.search(text) and not analysis:
        out.append(put(ctx, unit, "ride", unit, f"заезд со сборкой, где есть фикс {unit}", src=source, blocks=True))
    m = _ANSWER.search(text)
    if m:
        who = (
            re.search(r"(?:у|от)\s+([A-ZА-Я][\w.]+(?:\s[A-ZА-Я][\w.]+)?|[a-z]+\.[a-z]+)", text[m.start() :])
            or [None, ""]
        )[1]
        out.append(
            put(ctx, unit, "answer", unit, f"ответ {who or 'в тикете'}: {text[:120]}", who=who, src=source, blocks=True)
        )
    if not any(out) and not recognized:
        ref = hashlib.sha1(text.encode()).hexdigest()[:8]
        if _CONDITIONAL.match(text):  # «если …» — заметка (видна, истекает), закрытие не держит
            out.append(put(ctx, unit, "note", ref, text[:200], src=source, blocks=False))
        else:
            out.append(put(ctx, unit, "manual", ref, text[:200], src=source, blocks=True))
    return [r for r in out if r]


def sync_steps(ctx, unit: str, steps: list[dict]) -> None:
    """Шаги «до закрытия» (close_plan) → пункты kind=step; шаг пропал из списка — пункт закрыт («больше не нужен»).
    Шаги «ждём: …» пререквизитов не дублируем (они уже пункты)."""
    want = {}
    for s in steps:
        if s.get("prereq"):
            continue
        ref = hashlib.sha1(re.sub(r"\(\d+ дн\.\)", "", s["what"]).encode()).hexdigest()[:10]
        want[(ref, s["who"])] = s
    for (ref, who), s in want.items():
        add(
            ctx,
            unit,
            "step",
            ref,
            s["what"],
            owner=who,
            src="close_plan",
            task=s.get("task", "") if s.get("auto") else "",
        )
    for p in open_list(ctx.ledger, unit):
        if p["kind"] == "step" and (p["ref"], p["owner"]) not in want:
            close(ctx, unit, p["id"], "шага больше нет в «до закрытия»")


# --- проверка ------------------------------------------------------------------------------------------------
INFRA_HOLD_S = 2 * 3600  # после сбоя инфраструктуры — пауза до повтора (чинит человек; попытка не засчитана)


def _aw_busy(ctx, unit: str) -> bool:
    """Над задачей уже работают: задание по ней в очереди или идёт (task.run / task.resume)."""
    return any(
        w["kind"] in TASK_KINDS and (w["key"].startswith(unit + "#") or w["key"].startswith(unit + "@"))
        for st in ("queued", "running")
        for w in ctx.ledger.work_items(st)
    )


def _aw_check(ctx, unit: str, item: dict, kind: str, node: str) -> str:
    """Гейт формулы (services/aw/migration.formula_gate) по фактам MR задачи: первый красный пункт → его рецепт
    (config/prompts/aw.md) в сессию задачи, тем же MR, если над задачей никто не работает; ≤ 2 попытки на рецепт,
    потом — мне. Всё зелёное → чек-лист заезда, свежие беги (bag_gate) и пункт «заезд». Задача на любой ступени
    (в т.ч. начатая до текущей схемы) догоняет схему сама — MR не закрывается и не пересоздаётся."""
    from orchestrator.services.aw import migration as aw_migration
    from orchestrator.agents import prompts
    from orchestrator.agents.inbox import aw
    from orchestrator.agents.care.ride import bag_gate, ride_bot, ride_checklist

    gl = ctx.services.gitlab
    mrs = [m for m in gl.mrs_for_ticket(unit, repo=aw_migration.PROJECT) if m.get("mine") is True]
    if not mrs:
        return ""  # MR ещё нет — идёт ступень 1 (задание поставил aw_migrate)
    src = aw_migration.fetch(ctx, "!" + mrs[0]["id"].rsplit("!", 1)[-1])
    pas = aw_migration.passport(src, node) if src else None
    if pas is None:
        return ""
    card = units.get(ctx.ledger, unit, "aw") or {}
    items = aw_migration.formula_gate(src, pas, card)
    c_item = items[0]
    bus_ok = next((i["ok"] for i in items if i["id"] == "contract_bus"), True)
    if c_item["ok"] and bus_ok and not card.get("contract_sha"):  # контракт впервые зелёный — фиксируем его sha
        card = {
            **card,
            "contract_sha": src._git("rev-parse", src.ref).strip(),
            "contract_test": c_item["detail"].split(", ")[0],
        }
    red = aw_migration.first_red(items)
    card = {**card, "gate": "green" if red is None else red["id"]}
    units.put(ctx.ledger, unit, "aw", card, dry=ctx.dry_run)
    if red is not None:
        if _aw_busy(ctx, unit):
            return ""
        tries = dict(card.get("tries") or {})
        n = tries.get(red["id"], 0)
        bad = units.get(ctx.ledger, unit, "infra") or {}
        if n and bad.get("at", 0) > card.get("queued_at", 0):  # прошлая попытка упала на инфраструктуре
            if time.time() - bad["at"] < INFRA_HOLD_S:
                return ""  # мне уже написано (task.infra); ждём починки, попытку не тратим
            n -= 1  # не засчитываем и пробуем снова
            tries[red["id"]] = n
            card = {**card, "queued_at": time.time()}
        if n >= 2:
            ctx.report(
                unit,
                f"❗ к тебе: {unit} — пункт формулы «{red['id']}» не выходит за 2 попытки: {red['detail'][:200]}",
                once=f"aw:{unit}:{red['id']}",
            )
            return ""
        req = prompts.render(
            f"aw.{red['recipe']}",
            var=pas["var"],
            cls=pas["class"],
            base=re.sub(r"_?(aw_)?node_?$", "", pas["var"]),
            passport=aw_migration.render_passport(pas),
            test=card.get("contract_test", "") or c_item["detail"],
            package=card.get("package", "") or aw.default_package(pas),
            hint=(
                f"Подсказка: готовая реализация переезда — {card['predecessor']}; бери её как основу. "
                if card.get("predecessor")
                else ""
            ),
            legacy=", ".join(card.get("legacy_files") or []) or "(файлы ноды на master — см. паспорт)",
            legacy_sha=card.get("legacy_sha", "") or "точка ответвления от master",
            contract_sha=card.get("contract_sha", ""),
            detail=red["detail"],
        )
        runs = int(card.get("runs", 0)) + 1  # ключ задания уникален на запуск: очередь не повторяет (kind, key)
        _queue_stage(ctx, unit, f"aw.{red['id']}:{n}.{runs}", req)
        nxt = {**card, "tries": {**tries, red["id"]: n + 1}, "queued_at": time.time(), "runs": runs}
        if red["id"] == "contract_bus":  # контракт переписывается через адаптер — новый базис для drift
            nxt.pop("contract_sha", None)
        units.put(ctx.ledger, unit, "aw", nxt, dry=ctx.dry_run)
        units.event(ctx.ledger, unit, "формула", f"пункт «{red['id']}» → рецепт {red['recipe']}", "", dry=ctx.dry_run)
        return ""
    ride = units.get(ctx.ledger, unit, "ride") or {}
    if not ride.get("gate_green"):
        ride_checklist.make(ctx, unit, pas)  # чек-лист уйдёт с коммитом в тред бота
        # накат — дорогой ресурс: сначала свежие беги (bag_gate), «катать» — только если там проверено
        ride = {**ride, "mr": mrs[0], "desc": mrs[0].get("title", ""), "gate_green": time.time()}
        units.put(ctx.ledger, unit, "ride", ride, dry=ctx.dry_run)
        bag_gate.queue_gate(ctx, unit, node, mrs[0])
        add(ctx, unit, "ride_check", node, f"заезд {node} по чек-листу: записать и проверить", owner=ME, src="aw")
        if ride.get("when_ready") and not ride.get("want"):  # ты просил «катать, когда будет готов»
            ride_bot.want(ctx, unit, mrs[0], mrs[0].get("title", ""), owner=True)
            ctx.report(
                unit, f"{unit}: формула зелёная — {mrs[0]['id'].rsplit('/', 1)[-1]} в ближайший накат (ты просил)"
            )
    return f"формула зелёная на {mrs[0]['id'].rsplit('/', 1)[-1]} — дальше свежие беги и накат"


def _clean_ride(ctx, unit: str, node: str, res: dict) -> None:
    """Чистый заезд AW-ноды: счётчик в карточке; мало (aw.clean_rides, 3) или рано (aw.legacy_days, 14 дней от
    первого) — следующий заезд по чек-листу; хватает — пункт «удалить легаси» (18.11: один проезд — не показатель)."""
    card = units.get(ctx.ledger, unit, "aw") or {}
    rides = [r for r in card.get("clean_rides") or [] if r.get("bag") != res.get("bag")] + [
        {"bag": res.get("bag", ""), "at": time.time()}
    ]
    units.put(ctx.ledger, unit, "aw", {**card, "clean_rides": rides}, dry=ctx.dry_run)
    need = int(ctx.settings.get("aw.clean_rides", 3))
    days = float(ctx.settings.get("aw.legacy_days", 14))
    if len(rides) >= need and time.time() - rides[0]["at"] >= days * 86400:
        add(
            ctx,
            unit,
            "aw_legacy_rm",
            node,
            f"удалить легаси {node}: {len(rides)} чистых заездов",
            owner=DAEMON,
            src="aw",
        )
    else:
        add(  # ref с номером заезда: текущий пункт ещё открыт, тот же ref его бы обновил, а не завёл следующий
            ctx,
            unit,
            "ride_check",
            f"{node}#{len(rides) + 1}",
            f"заезд {node} по чек-листу ({len(rides) + 1}/{need}; легаси — не раньше {days:g} дн. от первого)",
            owner=ME,
            src="aw",
        )


def _aw_legacy_rm(ctx, unit: str, node: str) -> str:
    """N чистых заездов → рецепт aw.legacy_rm в сессию задачи; легаси-ноды (фабрики `<ключ>_legacy`) нет — закрыт."""
    from orchestrator.services.aw import migration as aw_migration
    from orchestrator.agents import prompts

    gl = ctx.services.gitlab
    mrs = [m for m in gl.mrs_for_ticket(unit, repo=aw_migration.PROJECT) if m.get("mine") is True]
    src = aw_migration.fetch(ctx, "!" + mrs[0]["id"].rsplit("!", 1)[-1] if mrs else "master")
    if src is None:
        return ""
    sw = aw_migration.switch_gate(src, node)
    if sw["legacy"] is None:
        return "легаси удалён, тест паритета — только aw"
    if _aw_busy(ctx, unit):
        return ""
    card = units.get(ctx.ledger, unit, "aw") or {}
    n = int((card.get("tries") or {}).get("legacy_rm", 0))
    if n >= 2:
        ctx.report(unit, f"❗ к тебе: {unit} — легаси {node} не удалился за 2 попытки", once=f"aw:{unit}:legacy_rm")
        return ""
    rides = card.get("clean_rides") or []
    req = prompts.render(
        "aw.legacy_rm",
        var=node,
        base=sw["base"],
        legacy=", ".join(card.get("legacy_files") or []) or "(файлы легаси-ноды — см. паспорт)",
        test=card.get("contract_test", ""),
        rides=f"{len(rides)} заездов: " + ", ".join(r.get("bag", "") for r in rides),
    )
    runs = int(card.get("runs", 0)) + 1
    _queue_stage(ctx, unit, f"aw.legacy_rm:{n}.{runs}", req)
    units.put(
        ctx.ledger,
        unit,
        "aw",
        {**card, "tries": {**(card.get("tries") or {}), "legacy_rm": n + 1}, "runs": runs, "queued_at": time.time()},
        dry=ctx.dry_run,
    )
    return ""


def _queue_stage(ctx, unit: str, tag: str, request: str) -> None:
    """Следующая ступень формулы — в сессию задачи (task.resume, итог — в тикет и мне)."""
    from orchestrator.agents.inbox import queue

    queue.enqueue(ctx, RESUME_KIND, f"{unit}@{tag}", {"ticket": unit, "request": request, "source": "auto"})


def _mr(ref: str) -> tuple[str, int]:
    proj, _, iid = ref.rpartition("!")
    return proj, int(iid)


# --- проверки пунктов по виду: (ctx, unit, пункт, вид, ref) → заметка «закрыт» или "" -----------------------
def _mr_gone(gl, mid: str) -> str:
    """MR уже влит или закрыт → «MR merged/closed» (пункт про его тред/CI/голову больше не ждёт)."""
    st = gl.mr_state(*_mr(mid)) or {}
    return f"MR {st['state']}" if st.get("state") in ("merged", "closed") else ""


def _ride_round(ctx, unit, p, t, ref) -> str:
    """Накат прошёл: бот уже объявил следующий или пост версии старше суток."""
    from orchestrator.agents.care.ride import ride_bot

    post = ride_bot.latest_post(ctx, max_age_h=20)
    return f"накат {ref} прошёл" if not post or post.get("version") != ref else ""


def _merge(ctx, unit, p, t, ref) -> str:
    gl = ctx.services.gitlab
    st = gl.mr_state(*_mr(ref)) or {}
    if st.get("state") == "closed":
        return UNMERGED
    if st.get("state") != "merged":
        return ""
    if t == "merge":
        return "влит"
    tags = gl.tags_containing(_mr(ref)[0], st.get("merge_sha", "")) if st.get("merge_sha") else []
    return f"выпущен: {sorted(tags)[0]}" if tags else ""


def _manual(ctx, unit, p, t, ref) -> str:
    """«Ждём мержа и тега …rc…» из needs, записанный до пункта build (dep_pin); «если …» — условие, а не ожидание
    (заведённые до _CONDITIONAL)."""
    from orchestrator.agents.care.mr import dep_pin

    if _CONDITIONAL.match(" ".join((p.get("what") or "").split())):
        return "условие плана («если …»), а не ожидание — закрытию не мешает"
    return dep_pin.built_dependency(ctx, unit, p.get("what", ""))


def _build(ctx, unit, p, t, ref) -> str:
    """ref — «пакет@проект»: сборка MR пакета по этой задаче или выпущенный stable."""
    from orchestrator.agents.care.mr import dep_pin

    name, _, project = ref.partition("@")
    mr = dep_pin.source_mr(ctx, unit, project)
    if not mr:  # MR пакета уже не открыт (влит/закрыт): ждать нечего — дальше пин на stable решает задача
        return "MR пакета больше не открыт (влит или закрыт)"
    built = dep_pin.mr_build(ctx, mr, name)
    return f"сборка {built}" if built else ""


def _review(ctx, unit, p, t, ref) -> str:
    gl = ctx.services.gitlab
    sig = gl.mr_signals(gl.get_mr(ref))
    if t == "review":
        return "ревьюер назначен" if sig.get("reviewers") else ""
    need = max(1, int(sig.get("approvals_required", 1) or 1))
    return f"апрувов {sig['approved']}/{need}" if sig.get("approved", 0) >= need else ""


def _ride(ctx, unit, p, t, ref) -> str:
    """Заезд — бег, снятый на сборке с фиксом (коммит прошивки бега), а не «фикс есть в ветке заезда»."""
    import datetime as dt

    from orchestrator.services.bags import DEFAULT_API, catalog
    from orchestrator.services.facts import ride_with_fix

    today = dt.date.today()
    since = today - dt.timedelta(days=int(ctx.settings.get("prereqs.ride_days", 14)))
    bag = ride_with_fix(ctx.services.gitlab, ref, catalog(DEFAULT_API, since, today, limit=300))
    return f"заезд со сборкой с фиксом: {bag}" if bag else ""


def _answer(ctx, unit, p, t, ref) -> str:
    from orchestrator.services.disclosure import role_of

    who = (p.get("who") or "").lower()
    got = [
        c
        for c in ctx.services.jira.comments_full(unit)
        if c.get("at", 0) > p["since"]
        and not role_of(c.get("body", ""))
        and not c.get("mine")
        and (not who or who in f"{c.get('author', '')} {c.get('login', '')}".lower())
    ]
    return f"ответ {got[-1].get('author') or got[-1].get('login')}" if got else ""


def _thread(ctx, unit, p, t, ref) -> str:
    gl = ctx.services.gitlab
    mid, _, tid = ref.partition("#")
    if gone := _mr_gone(gl, mid):
        return gone
    th = next((x for x in gl.unresolved_threads(mid) if x.get("id") == tid), None)
    if th is None:
        return "тред решён"
    v = str(th.get("last_voice") or "")
    return "ответил" if v == "me" or (v.startswith("ai:") and v != "ai:review") else ""


def _mr_ci(ctx, unit, p, t, ref) -> str:
    gl = ctx.services.gitlab
    return _mr_gone(gl, ref) or ("CI не красный" if (gl.ci(ref) or {}).get("status") != "failed" else "")


def _mr_head(ctx, unit, p, t, ref) -> str:
    gl = ctx.services.gitlab
    mid, _, sha = ref.partition("@")
    st = gl.mr_state(*_mr(mid)) or {}
    if st.get("state") in ("merged", "closed"):
        return f"MR {st['state']}"
    return "новый коммит" if sha and not str(st.get("sha", "")).startswith(sha) else ""


def _review_gap(ctx, unit, p, t, ref) -> str:
    rv = units.get(ctx.ledger, ref, "review")
    return "ревью задачи: чисто" if rv.get("done") or not rv.get("gaps") else ""


def _analysis(ctx, unit, p, t, ref) -> str:
    ar = units.get(ctx.ledger, ref, "analysis")
    return "выводы полные" if ar.get("complete") and not ar.get("missing") else ""


def _ticket_done(ctx, unit, p, t, ref) -> str:
    rows = ctx.services.jira.search(f"key = {ref}", limit=1)
    return "тикет закрыт" if rows and rows[0].get("status_category") == "done" else ""


def _job_green(ctx, unit, p, t, ref) -> str:
    proj, _, job = ref.partition("|")
    snap = ctx.ledger.get_state(f"ci.failing.{proj}", "") or ""
    return "больше не падает у других" if snap and f'"{job}"' not in snap else ""


def _jira_reply(ctx, unit, p, t, ref) -> str:
    key, _, cid = ref.partition("#")
    cs = ctx.services.jira.comments_full(key)
    at = next((c.get("at", 0) for c in cs if str(c.get("id")) == cid), None)
    return "ответил в тикете" if at is not None and any(c.get("at", 0) > at and c.get("mine") for c in cs) else ""


def _ride_check(ctx, unit, p, t, ref) -> str:
    """Разбор бэга по чек-листу (возможность ride_check) — запись полная."""
    res = units.get(ctx.ledger, unit, "ride_result") or {}
    if not res.get("ok"):
        return ""
    _clean_ride(ctx, unit, ref.split("#")[0], res)
    return f"заезд разобран: {res.get('bag', '')}, запись полная"


def _legacy_rm(ctx, unit, p, t, ref) -> str:
    """Легаси удалён (после N чистых заездов)."""
    return _aw_legacy_rm(ctx, unit, ref.split("#")[0])


def _mention(ctx, unit, p, t, ref) -> str:
    mm = ctx.services.mattermost
    me = getattr(mm.me(), "username", "")
    posts = mm.thread(ref)
    at = next((x.get("at", 0) for x in posts if x.get("post_id") == ref), None)
    mine = at is not None and any(x.get("at", 0) > at and x.get("author") == me for x in posts)
    return "ответил в треде" if mine else ""


CHECKS = {
    "ride_round": _ride_round,
    "merge": _merge,
    "release": _merge,
    "manual": _manual,
    "build": _build,
    "review": _review,
    "approval": _review,
    "ride": _ride,
    "answer": _answer,
    "thread": _thread,
    "mr_ci": _mr_ci,
    "mr_head": _mr_head,
    "review_gap": _review_gap,
    "analysis": _analysis,
    "ticket_done": _ticket_done,
    "job_green": _job_green,
    "jira_reply": _jira_reply,
    "aw_formula": _aw_check,  # ref — нода; гейт формулы по MR задачи (прежние виды — так же)
    "aw_contract": _aw_check,
    "aw_gate": _aw_check,
    "ride_check": _ride_check,
    "aw_legacy_rm": _legacy_rm,
    "mention": _mention,
}


# --- устаревшие пункты ---------------------------------------------------------------------------------------
# 04.12 «какие задачи можно закрыть»: ADAS-55566 — «lock не перегенерирован, ждём ldw/0.2.1» (сбои шагов 26.11, оба
# MR давно влиты, ревью чисто), ADAS-54976 — «ступень 2 — отдельное задание» (итог ступени 1, ступень 2 влита),
# ADAS-55267 — «ждём мерж adas-spec!163» (влит). Пункты без своей проверки висели до срока, чат верил им больше ревью.
_TICKET = re.compile(r"[A-Z][A-Z0-9]+-\d+")
_REF = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+)!(\d+)\b")
# хвосты работы: что по ходу «ждали» или «не вышло»; заезды, разбор заезда, пробелы ревью, упоминания, шаги «до
# закрытия» (их пересчитывает close_plan) — не трогаем: они про то, что ещё не сделано или не подтверждено
_TAIL_KINDS = ("note", "manual", "merge", "release", "build", "package", "mr_ci", "mr_head", "thread")
_KEEP_SRC = ("close_plan", "ride_review", "follow", "aw", "task_review")


def done_tickets(ctx, unit_keys) -> set[str]:
    """Тикеты из списка, закрытые в Jira (один запрос)."""
    keys = sorted({u for u in unit_keys if _TICKET.fullmatch(u)})
    if not keys or not ctx.services.jira:
        return set()
    try:
        rows = ctx.services.jira.search(f"key in ({', '.join(keys)}) AND statusCategory = Done", limit=len(keys))
    except Exception:  # noqa: BLE001 — Jira не ответила — проверим в следующий раз
        return set()
    return {r.get("key") or r.get("id") for r in rows or []}


def stale(ctx, unit: str) -> dict[str, str]:
    """Пункты-хвосты, которым ждать уже нечего → {id: заметка}: работа сделана (MR задачи влиты, ревью без
    пробелов) или все MR, которых ждал пункт, влиты."""
    tails = [p for p in open_list(ctx.ledger, unit) if p["kind"] in _TAIL_KINDS and p.get("src") not in _KEEP_SRC]
    if not tails or not _TICKET.fullmatch(unit):
        return {}
    try:
        mrs = ctx.services.gitlab.mrs_for_ticket(unit, state="all") or []
    except Exception:  # noqa: BLE001
        return {}
    state = {m["id"]: m.get("state", "") for m in mrs}
    rv = units.get(ctx.ledger, unit, "review") or {}
    ar = units.get(ctx.ledger, unit, "analysis") or {}
    # задача-анализ: вместо ревью кода — проверка выводов (analysis_review); полные выводы = ревью без пробелов
    # (04.12 ADAS-55514: MR влиты, выводы полные, а «работа сделана» не наступала — ревью кода у анализа нет)
    reviewed = (bool(rv) and not rv.get("gaps")) or (bool(ar) and ar.get("complete") and not ar.get("missing"))
    done = (
        reviewed
        and any(s == "merged" for s in state.values())
        and all(s in ("merged", "closed") for s in state.values())
    )

    def mr_of(ref: str) -> str:
        hits = [m for m in state if m == ref or m.endswith("/" + ref)]
        return hits[0] if len(hits) == 1 else ""

    out = {}
    for p in tails:
        if done:
            out[p["id"]] = "работа сделана: MR задачи влиты, " + (
                "ревью без пробелов" if rv and not rv.get("gaps") else "выводы анализа полные"
            )
            continue
        refs = [f"{a}!{b}" for a, b in _REF.findall(p.get("what", ""))]
        ids = [mr_of(r) for r in refs]
        # только влитые: закрытый без мержа — не «дождались» (UNMERGED), пункт ждёт решения человека
        if refs and all(ids) and all(state[i] == "merged" for i in ids):
            out[p["id"]] = "MR, которых ждал пункт, влиты: " + ", ".join(i.rsplit("/", 1)[-1] for i in ids)
    return out


def check_one(ctx, unit: str, p: dict) -> str:
    """Закрыт → короткая заметка; нет / не проверить — ''."""
    t, ref = p["kind"], p["ref"]
    old = re.match(r"^ride:(\d{4}\.\d+\.\d+):", ref) if t == "note" else None
    if old:  # записанные до правила ride_round — note с ключом ride:<версия>:…
        t, ref = "ride_round", old.group(1)
    check = CHECKS.get(t)
    if check:
        try:
            return check(ctx, unit, p, t, ref)
        except Exception:  # noqa: BLE001 — не проверилось — в следующий раз
            return ""
    # своей проверки нет (note): висит до срока; package — событием mr.bump, step — close_plan
    if t == "note" and time.time() - p["since"] > float(ctx.settings.get("open_items.expire_days", 14)) * 86400:
        return "истёк срок без проверки"
    return ""


# --- джоба ---------------------------------------------------------------------------------------------------
@registry.agent("open_items.select")
def select(ctx, _p):
    """Единицы работы с открытыми пунктами; заодно — перенос прежних пререквизитов и ожиданий (wait)."""
    for unit, old in units.scan(ctx.ledger, "prereqs").items():
        for p in (old or {}).get("items") or []:
            if not p.get("done_at"):
                add(
                    ctx,
                    unit,
                    p.get("type", "manual"),
                    p.get("ref", ""),
                    p.get("what", ""),
                    who=p.get("who", ""),
                    src=p.get("source", "prereqs"),
                    blocks=True,
                )
        units.put(ctx.ledger, unit, "prereqs", None, dry=ctx.dry_run)
    for unit, w in units.scan(ctx.ledger, "wait").items():
        if isinstance(w, dict) and w.get("needs") and not items(ctx.ledger, unit):
            from_needs(ctx, unit, w["needs"], source="wait")
    out = [
        {"unit": u}
        for u, v in units.scan(ctx.ledger, "open").items()
        if isinstance(v, dict) and any(not p.get("closed_at") for p in v.get("items") or [])
    ]
    closed = done_tickets(ctx, [x["unit"] for x in out])
    for x in out:
        if x["unit"] in closed:
            x["ticket_done"] = True
    ctx.log.info(f"open_items: работ с открытыми пунктами — {len(out)}")
    return out


@registry.agent("open_items.check")
def check(ctx, item: dict) -> dict:
    unit = item["unit"]
    closed, blocking, dead = [], [], []
    if item.get("ticket_done"):  # тикет закрыт в Jira — ждать и напоминать нечего, задачу не продолжаем
        rows = open_list(ctx.ledger, unit)
        for p in rows:
            close(ctx, unit, p["id"], "тикет закрыт")
        return {"unit": unit, "closed": len(rows), "ticket_done": True}
    old = stale(ctx, unit)
    for p in open_list(ctx.ledger, unit):
        if p.get("dead"):  # MR закрыт без мержа — ждёт решения человека, не перепроверяем
            continue
        if p["id"] in old:  # хвост, которому ждать нечего: снимаем, задачу этим не продолжаем
            close(ctx, unit, p["id"], old[p["id"]])
            closed.append(p)
            continue
        note = check_one(ctx, unit, p)
        if note and note == UNMERGED and p.get("blocks"):
            _park(ctx, unit, p["id"], note)  # не закрываем: открытый блокирующий пункт держит задачу
            dead.append(f"{p['what']} ({p['ref']})")
        elif note:
            close(ctx, unit, p["id"], note)
            closed.append(p)
            if p.get("blocks"):
                blocking.append(f"{p['what']} — {note}")
    run = _run_daemon(ctx, unit)
    _nudge(ctx, unit)
    if dead:
        # 28.11 (ревью сессий 26.11, ADAS-55324 🔴): MR, которого ждала задача, закрыли без мержа — пункт считался
        # выполненным, task.resume шёл дальше по плану поверх несуществующей правки. Ждать нечего, но и продолжать
        # без решения человека нельзя: пункт остаётся открытым и блокирующим (owner «я»), задача не продолжается ни
        # от этого, ни от другого события (ревью 28.11: закрытый пункт пропускал resume по следующему пункту),
        # мне — «к тебе»; закрыть пункт — моя отметка из чата.
        ctx.report(
            unit,
            f"❗ к тебе: {unit} ждала MR, который закрыли без мержа: {'; '.join(dead)[:300]} — "
            "продолжение не ставлю; переоткрой MR или скажи, как дальше",
            once=f"open_items.unmerged:{unit}:{'|'.join(dead)[:120]}",
        )
        return {"unit": unit, "closed": len(closed), "started": run, "resumed": False}
    resumed = maybe_resume(ctx, unit, blocking) if blocking else False
    return {"unit": unit, "closed": len(closed), "started": run, "resumed": resumed}


def _step_waited(led, unit: str) -> bool:
    """Сборка пакета, которой ждал шаг задачи (land: build, src=task), закрыта после её последнего прогона."""
    key = re.compile(rf"{re.escape(unit)}[#@]")
    last = max(
        (
            float(w.get("updated") or 0)
            for w in led.work_items(None, limit=500)  # со статусом — по возрастанию id, нужны свежие
            if w.get("status") == "done" and key.match(str(w.get("key", "")))
        ),
        default=0.0,
    )
    return any(
        p["kind"] == "build" and p.get("src") == "task" and (p.get("closed_at") or 0) > last for p in items(led, unit)
    )


def maybe_resume(ctx, unit: str, done: list[str]) -> bool:
    """Закрыты все блокирующие пункты задачи — продолжение задачи в очередь (тот же task_one)."""
    from orchestrator.agents.inbox import queue

    # шаг задачи ждал сборки своих пакетов и дождался — «пин в MR задачи» и «заезд» ставит/ждёт уже продолжение
    # (04.12 ADAS-52487: шаг adcu «ждём сборку tlr/tsr/lmb», пункты пин+заезд из needs держали его навсегда)
    after = _step_waited(ctx.ledger, unit)
    if (
        unit == INBOX
        or unit.startswith("mr:")
        or any(
            p.get("blocks") and not (after and p["kind"] in ("package", "ride")) for p in open_list(ctx.ledger, unit)
        )
    ):
        if done:
            ctx.report(unit, "дождались: " + "; ".join(done)[:300])
        return False
    if any(
        w["kind"] in TASK_KINDS and str(w["key"]).startswith(unit + "@")
        for st in ("queued", "running")
        for w in ctx.ledger.work_items(st, limit=200)
    ):
        # продолжение уже стоит/идёт (событие пайплайна и джоба open-items закрыли пункты одновременно) — второй
        # task.resume шёл бы полным планом (ревью 26.11)
        return False
    from orchestrator.agents.task.plan import landable

    # 04.12 ADAS-52487: отложенный шаг с патчем — посадка механикой в своей джобе (land), а не полный прогон задачи в
    # общей очереди work за часовой чужой задачей
    land = after and landable(ctx.ledger, unit)
    why = (
        "дождались: " + "; ".join(done)[:400] + (" — посади отложенный шаг" if land else " — продолжай отложенные шаги")
    )
    wid = queue.enqueue(
        ctx,
        queue.LAND_KIND if land else RESUME_KIND,
        f"{unit}@{'land' if land else 'open'}:{int(time.time())}",
        {"ticket": unit, "request": why, "source": "auto"},
    )
    units.put(ctx.ledger, unit, "wait", None, dry=ctx.dry_run)
    ctx.report(
        unit, why[:300] + ((" — посадка в очереди" if land else " — продолжение задачи в очереди") if wid else "")
    )
    return bool(wid)


@_locked
def _run_daemon(ctx, unit: str) -> int:
    """Шаги «демон» с заданием — сам ставит задачу в работу (рамки autonomy.self_steps); попытка — раз в сутки,
    не больше 2: не вышло — пункт переходит ко мне."""
    from orchestrator.core import autonomy
    from orchestrator.agents.inbox import queue

    if unit == INBOX or unit.startswith("mr:") or not autonomy.does(ctx, "self_steps", owner=False):
        return 0
    rows, n, changed = items(ctx.ledger, unit), 0, False
    busy = any(
        w["kind"] in TASK_KINDS and w["key"].startswith(unit)
        for st in ("queued", "running")
        for w in ctx.ledger.work_items(st)
    )
    # работа по задаче только что закончилась — шаги «до закрытия» ещё по старому состоянию (ADAS-51478: шаг
    # «прогнать реплей» остался после сделанного реплея); ждём пересчёта close_plan
    busy = busy or any(
        w["kind"] in TASK_KINDS and w["key"].startswith(unit) and time.time() - float(w.get("updated") or 0) < 6 * 3600
        for w in ctx.ledger.work_items("done", limit=200)
    )
    # 26.11 (ревью сессий ADAS-55322): пункт шага пересоздаётся, когда close_plan переписывает текст (ref — хеш
    # текста) — tries обнулялся, авто-шаг брался каждый день, и после «остановлено владельцем» тоже. Счёт — на задачу.
    since = time.time() - 7 * 86400
    past = ctx.ledger._q(
        "SELECT status, detail, updated FROM work WHERE kind=? AND key LIKE ? AND updated > ?",
        (RESUME_KIND, f"{unit}@step:%", min(since, time.time() - 14 * 86400)),
    )
    stopped = any(
        r["status"] == "cancelled" or str(r["detail"] or "").startswith("остановлено владельцем") for r in past
    )
    tried = sum(1 for r in past if float(r["updated"] or 0) > since)
    due = [p for p in rows if not p.get("closed_at") and p["owner"] == DAEMON and p.get("task")]
    if due and not busy and not stopped and tried < 2 and _replan(ctx, unit):
        rows = items(ctx.ledger, unit)  # план пересчитан — выпавшие шаги закрыты sync_steps
    for p in rows:
        if p.get("closed_at") or p["owner"] != DAEMON or not p.get("task") or busy:
            continue
        if stopped or tried >= 2:
            why = "владелец остановил авто-шаг по задаче" if stopped else "демон уже дважды брал шаги за неделю"
            p.update(owner=ME, what=f"{p['what']} ({why})")
            changed = True
            continue
        if time.time() - p.get("tried_at", 0) < 86400:
            continue
        if p.get("tries", 0) >= 2:
            p.update(owner=ME, what=f"{p['what']} (демон не справился за 2 попытки)")
            changed = True
            continue
        wid = queue.enqueue(
            ctx,
            RESUME_KIND,
            f"{unit}@step:{p['id']}:{p.get('tries', 0)}",
            {"ticket": unit, "request": f"сделай шаг до закрытия: {p['task']}", "source": "auto"},
        )
        if wid:
            p.update(tries=p.get("tries", 0) + 1, tried_at=time.time())
            changed, busy, n, tried = True, True, n + 1, tried + 1
            if autonomy.mode(ctx, "self_steps", owner=False) == "notify":
                ctx.report(unit, f"взял шаг до закрытия: {p['what'][:160]}")
    if changed:
        _save(ctx, unit, rows)
    return n


def _replan(ctx, unit: str) -> bool:
    """Перед авто-шагом — «до закрытия» задачи по её состоянию сейчас (close_plan.one): шаги плана живут до утреннего
    пересчёта, а задача за день меняется. 01.12 ADAS-55754: план в 14:45 (MR ещё не было) — «сделай MR»; MR !440
    открыт в 15:xx, в 21:00 open-items взял тот же шаг снова. Пересчёт: у задачи есть MR → шаги по MR, модельный
    шаг выпал и закрыт. → True — пересчитан; False — задачу не прочитать (Jira), шаги как были."""
    jira = ctx.services.jira
    try:
        rows = jira.search(f"key = {unit}", limit=1)
        if not rows:
            return False
        from orchestrator.agents.care.tickets import close_plan

        close_plan.one(ctx, {"kind": "task", **rows[0]})
        return True
    except Exception as e:  # noqa: BLE001 — Jira/GitLab не ответили: шаги прежние, решение как раньше
        ctx.log.info(f"open_items {unit}: «до закрытия» не пересчитан перед авто-шагом ({type(e).__name__})")
        return False


@_locked
def _nudge(ctx, unit: str) -> None:
    """Висит дольше prereqs.nudge_days — напоминание (другие — один раз, мой ход — и дальше раз в неделю)."""
    days = float(ctx.settings.get("prereqs.nudge_days", 2))
    rows, changed = items(ctx.ledger, unit), False
    for p in rows:
        if p.get("closed_at") or p["owner"] == DAEMON or p["kind"] == "step":
            continue
        age = time.time() - p["since"]
        due = (
            p.get("nudged", 0) == 0
            and age >= days * 86400
            or p["owner"] == ME
            and p.get("nudged")
            and time.time() - p["nudged"] >= 7 * 86400
        )
        if not due:
            continue
        who = "ждём" if p["owner"] == OTHERS else "твой ход"
        ctx.report(
            unit,
            f"⏳ {int(age // 86400)} дн. {who}: {p['what'][:200]}" + (f" (от {p['who']})" if p.get("who") else ""),
            once=f"open:{unit}:{p['id']}:{int(time.time() // (7 * 86400))}",
        )
        p["nudged"], changed = time.time(), True
    if changed:
        _save(ctx, unit, rows)


def steps(led, unit: str, nudge_days: float = 2) -> list[dict]:
    """Для close_plan: открытые пререквизиты — «ждём» (другие); дольше nudge_days — ещё «напомнить» (я)."""
    out = []
    for p in open_list(led, unit, OTHERS):
        if p["kind"] == "step":
            continue
        age = int((time.time() - p["since"]) // 86400)
        out.append({"who": OTHERS, "what": f"ждём: {p['what']} ({age} дн.)", "prereq": True})
        if age >= nudge_days and p["kind"] not in ("package", "ride", "build"):
            out.append(
                {
                    "who": ME,
                    "what": f"напомнить{' ' + p['who'] if p.get('who') else ''}: {p['what']} ({age} дн.)",
                    "prereq": True,
                }
            )
    return out


def hanging(led, limit: int = 15) -> list[dict]:
    """Все открытые пункты (кроме шагов — они в «до закрытия»), самые старые первыми — дайджест / «что висит»."""
    rows = []
    for unit, v in units.scan(led, "open").items():
        for p in (v or {}).get("items") or []:
            if not p.get("closed_at") and p["kind"] != "step":
                rows.append({**p, "unit": unit})
    return sorted(rows, key=lambda p: p["since"])[:limit]


def lines(led, limit: int = 15) -> list[str]:
    out = []
    for p in hanging(led, limit):
        age = int((time.time() - p["since"]) // 86400)
        where = (
            ""
            if p["unit"] == INBOX
            else (
                f"[{p['unit']}]({identity.jira_url().rstrip('/')}/browse/{p['unit']}) "
                if not p["unit"].startswith("mr:")
                else f"{p['unit'][3:]} "
            )
        )
        link = f" — [ссылка]({p['link']})" if p.get("link") and "](" not in p["what"] else ""
        out.append(f"- {age} дн. · {p['owner']} · {where}{p['what'][:150]}{link}")
    return out


@registry.agent("open_items.report")
def report(ctx, results):
    results = [r for r in results if isinstance(r, dict)]
    ctx.log.info(
        f"open_items готово: работ {len(results)}, закрыто {sum(r['closed'] for r in results)}, "
        f"демон взял {sum(r['started'] for r in results)}, продолжено {sum(1 for r in results if r.get('resumed'))}"
    )
    return {"units": len(results)}


open_items = registry.pipeline(
    "open_items", [Produce(lambda ctx: None), select, ForEach(check, on_error="collect"), report]
)


from orchestrator.core import context as _context  # noqa: E402

if capture not in _context.HUMAN_HOOKS:  # «❗ к тебе» из Context.report → открытый пункт
    _context.HUMAN_HOOKS.append(capture)
