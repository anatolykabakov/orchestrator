"""Хранение пунктов у единицы работы (core/services/units, поле open): добавить, закрыть, «❗ к тебе» → пункт (capture),
пререквизиты из needs плана (from_needs), шаги «до закрытия» (sync_steps). Запись — под общим локом."""

from __future__ import annotations

import hashlib
import re
import threading
import time

from orchestrator.core.services import units

ME, DAEMON, OTHERS = "я", "демон", "другие"
INBOX = "inbox"  # пункты без работы (упоминания, лички)
PREREQ = ("merge", "release", "package", "build", "review", "approval", "ride", "answer", "manual")
RESUME_KIND = "task.resume"
TASK_KINDS = ("task.run", RESUME_KIND, "task.land")  # работа над задачей: прогон, продолжение, посадка (inbox/queue)
UNMERGED = "закрыт без мержа"  # пункт merge/release: MR закрыли — ждать нечего, но и продолжать задачу нельзя
MR_REF = re.compile(r"\b([\w.-]+(?:/[\w.-]+)+)!(\d+)\b")
_RELEASE = re.compile(r"релиз|выпуск|выпустить|тег|зарелиж|опубликов", re.I)
# «бэг» сам по себе — не заезд: анализ по записанному бэгу его упоминает (ADAS-52487, 19.11 — «бэг скачан»)
_RIDE = re.compile(r"заезд|проезд|на машине|ездящ", re.I)
NOTHING = re.compile(r"^\W*(ничего|нет)\b[^.:;]{0,40}(блокир|ждать|ждём|ждем|не нужно)", re.I)
_PIN = re.compile(r"пин|запин|верси|бамп|bump", re.I)
_ANSWER = re.compile(r"ответ[аи]?\b|уточнить у|спросить у|подтвержд", re.I)
# условие, а не ожидание: «Фиксы (если вердикт «нет») — отдельными MR…» (04.12 ADAS-55514: блокирующий manual
# висел 9 дн. после влитых фиксов и сданного вердикта — задача не закрывалась). Условие — в начале фразы.
CONDITIONAL = re.compile(r"^.{0,60}?\b(если|при необходимости|по необходимости|в случае|при условии)\b", re.I)


def items(led, unit: str) -> list[dict]:
    return list(units.get(led, unit, "open").get("items") or [])


def open_list(led, unit: str, owner: str = "") -> list[dict]:
    return [p for p in items(led, unit) if not p.get("closed_at") and (not owner or p["owner"] == owner)]


# Пункты единицы работы — один JSON в state: «прочитать → поправить → записать». Джобы — потоки одного процесса
# (open_items.check, событие mr.merged, план, отметка из чата): без лока второй писатель затирал закрытие первого
# (аудит 28.11). RLock — функции зовут друг друга (check → close).
_LOCK = threading.RLock()


def locked(fn):
    import functools

    @functools.wraps(fn)
    def wrap(*a, **kw):
        with _LOCK:
            return fn(*a, **kw)

    return wrap


def save(ctx, unit: str, rows: list[dict]) -> None:
    keep = [p for p in rows if not p.get("closed_at")] + [p for p in rows if p.get("closed_at")][-30:]
    units.put(ctx.ledger, unit, "open", {"items": keep} if keep else None, dry=ctx.dry_run)


@locked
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
            save(ctx, unit, rows)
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
    save(ctx, unit, rows + [row])
    if owner == OTHERS:
        units.event(ctx.ledger, unit, "ждём", row["what"], link, dry=ctx.dry_run)
    return row


@locked
def park(ctx, unit: str, pid: str, note: str) -> None:
    """Пункт, которого не дождаться (MR закрыт без мержа): открытым, ко мне, без перепроверок."""
    rows = items(ctx.ledger, unit)
    hit = next((p for p in rows if p["id"] == pid and not p.get("closed_at")), None)
    if hit:
        hit.update(owner=ME, dead=True, note=note[:200])
        save(ctx, unit, rows)


@locked
def close(ctx, unit: str, pid: str, note: str) -> dict | None:
    rows = items(ctx.ledger, unit)
    hit = next((p for p in rows if p["id"] == pid and not p.get("closed_at")), None)
    if not hit:
        return None
    hit.update(closed_at=time.time(), note=note[:200])
    save(ctx, unit, rows)
    units.event(
        ctx.ledger,
        unit,
        "закрыто" if hit["owner"] != OTHERS else "дождались",
        f"{hit['what']} — {note}"[:280],
        hit.get("link", ""),
        dry=ctx.dry_run,
    )
    return hit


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
    from orchestrator.core.services.facts import packages

    text = " ".join((needs or "").split())
    if not text or NOTHING.match(text):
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
        if seen in waited or _already(ctx, unit, kind, ref):
            return None
        return add(ctx, unit, kind, ref, what, **kw)

    out = []
    release = bool(_RELEASE.search(text))
    built = []
    if not analysis:  # пакет из моего открытого MR задачи: ждём не мержа и тега, а его сборки (agents/ci/dep_pin)
        from orchestrator.agents.ci.dep_pin import task_packages

        try:
            built = task_packages(ctx, unit, text)
        except Exception as e:  # noqa: BLE001 — GitLab недоступен: обычные пункты (мерж/тег), без build
            ctx.log.warn(f"open_items {unit}: пакеты задачи не проверены ({type(e).__name__})")
    covered = {mr for _n, _p, mr in built}
    for proj, iid in dict.fromkeys(MR_REF.findall(text)):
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
        if CONDITIONAL.match(text):  # «если …» — заметка (видна, истекает), закрытие не держит
            out.append(put(ctx, unit, "note", ref, text[:200], src=source, blocks=False))
        else:
            out.append(put(ctx, unit, "manual", ref, text[:200], src=source, blocks=True))
    return [r for r in out if r]


# ожидания, которые проверяются сразу и дёшево (GitLab): уже готово — пункт не заводим
_CHECK_NOW = ("build", "merge", "release")


def _already(ctx, unit: str, kind: str, ref: str) -> str:
    """Ждать уже нечего (сборка есть, MR влит) → итог проверки, иначе ''. 09.12 ADAS-56112: needs каждого прогона
    («ждём сборку appware в !399») заводили пункт по готовой сборке, open-items тут же закрывал его → task.resume →
    те же needs другими словами (skip_waited не узнавал) → по кругу каждые 10–30 мин, ~35 ходов за ночь."""
    if kind not in _CHECK_NOW:
        return ""
    from orchestrator.agents.ci import dep_pin
    from orchestrator.agents.open_items.checks import CHECKS

    try:
        if kind == "build":  # сборка с ТЕКУЩЕГО head MR пакета: после свежего push старая сборка — не «готово»
            name, _, project = ref.partition("@")
            built = dep_pin.head_built(ctx, unit, project, name)
            note = f"сборка {built}" if built else ""
        else:
            note = CHECKS[kind](ctx, unit, {"kind": kind, "ref": ref}, kind, ref)
    except Exception:  # noqa: BLE001 — не знаем — ждём, как раньше
        return ""
    if note == UNMERGED:  # закрыт без мержа — не «готово»: пункт ждёт решения человека
        return ""
    if note:
        ctx.log.info(f"open_items {unit}: {kind} {ref} уже готово ({note}) — не жду")
    return note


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


from orchestrator.core import context as _context  # noqa: E402

if capture not in _context.HUMAN_HOOKS:  # «❗ к тебе» из Context.report → открытый пункт
    _context.HUMAN_HOOKS.append(capture)
