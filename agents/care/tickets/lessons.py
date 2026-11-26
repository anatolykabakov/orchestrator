"""lessons — уроки задачи в скиллы-рунбуки: знание, которое пригодится другим задачам, а не выводы этой.

ADAS-54813 дал такие факты: a0 LocalMap — центр полосы относительно машины, + влево; фаза качания — по
взаимному спектру, не по корреляции (знак ↔ сдвиг на полпериода); прошивка бэга — git_info на момент
записи (params.json), meta/versions_adas — снимки при выгрузке; LocalMap и VisionLaneMarkList совпадают.
Не записанные, они теряются, и следующая сессия ошибается так же.

- когда: задача закрыта джобой jira-close, или выводы задачи на анализ полные (analysis_review), — раз на тикет;
- ход: свежая сессия orc-reader по описанию тикета и моим комментариям → предложения {skill, text, why};
- код: только существующие скиллы config/skills/*, текст не длиннее 400 символов, без дублей уже записанного;
- гейты автоподтверждения (15.11): скилл по адресу — рунбук репы, которую задача трогала (по её MR), или общий
  скилл; проверка ходом модели — урок не противоречит целевому SKILL.md и правилам кодера и не дублирует;
- прошедшие — в var/lessons/<тикет>.json и в канал «приму через N ч»; без вето (`отклони уроки ADAS-N`,
  `отклони урок ADAS-N 2`) джоба сама дописывает их в «Грабли из задач» SKILL.md и коммитит config/skills;
  `прими уроки ADAS-N` — сразу. Не прошедшие проверку — только в канал, с причиной.
"""

from __future__ import annotations

from orchestrator import paths
import json
import os
import re
import subprocess
import time

from orchestrator.core import ForEach, Limit, Produce, registry
from orchestrator.core.errors import SkipItem
from orchestrator.services import identity
from orchestrator.agents import prompts, work
from orchestrator.agents.taskctx import READER, engine

_ROOT = paths.ROOT
SKILLS = os.path.join(_ROOT, "config", "skills")
SECTION = "## Грабли из задач"


def skills() -> list[str]:
    return sorted(d for d in os.listdir(SKILLS) if os.path.exists(os.path.join(SKILLS, d, "SKILL.md")))


def _path(ctx, key: str) -> str:
    d = os.path.join(os.path.dirname(ctx.ledger.path) or ".", "lessons")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{key}.json")


@registry.agent("lessons.select")
def select(ctx, _p):
    """Тикеты, закрытые jira-close, и задачи на анализ с полными выводами — ещё без уроков. Попутно — уроки,
    чьё окно на вето истекло, принимаются (auto_accept)."""
    auto_accept(ctx)
    keys = {r[0] for r in ctx.ledger._q("SELECT key FROM done WHERE kind='jira_close'")}
    for k, v in ctx.ledger._q("SELECT key, val FROM state WHERE key LIKE 'analysis_review.%'"):
        try:
            if json.loads(v or "{}").get("complete"):
                keys.add(k.split(".", 1)[1])
        except ValueError:
            continue
    out = sorted(k for k in keys if not ctx.ledger.done("lessons", k))
    ctx.log.info(f"lessons: тикетов к разбору {len(out)}")
    return out


def verify(items, known: dict[str, str]) -> list[dict]:
    """Предложения → только существующие скиллы, ≤400 символов, не дубль записанного в SKILL.md."""
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        sk, text = str(it.get("skill") or "").strip(), " ".join(str(it.get("text") or "").split())
        if sk not in known or not (20 <= len(text) <= 400):
            continue
        first = re.sub(r"\W+", "", re.split(r"(?<=[.!?])\s", text)[0].lower())  # первая фраза уже есть — дубль
        if first[:80] in re.sub(r"\W+", "", known[sk].lower()):
            continue
        out.append({"skill": sk, "text": text, "why": " ".join(str(it.get("why") or "").split())[:200]})
    return out


@registry.agent("lessons.one")
def lessons_one(ctx, key: str):
    jira = ctx.services.jira
    tk = jira.issue(key) if hasattr(jira, "issue") else {}
    me = identity.login()
    mine = [c for c in (tk.get("comments") or []) if not me or c.get("login") == me]
    known = {s: open(os.path.join(SKILLS, s, "SKILL.md"), encoding="utf-8").read() for s in skills()}
    prompt = prompts.render(
        "lessons.propose",
        ticket=key,
        ticket_text=f"{tk.get('summary', '')}\n\n{tk.get('description') or ''}"[:12000],
        comments="\n\n".join(f"#{n}:\n{(c.get('body') or '')[:6000]}" for n, c in enumerate(mine, 1)) or "(нет)",
        skills="\n".join(f"- {s}: {_describe(known[s])}" for s in known),
    )
    data, _ = work.turn(ctx, engine(ctx, "task_review"), prompt, "", READER, "lessons")
    if not isinstance(data, dict) or "items" not in data:
        raise SkipItem(f"{key}: ответ уроков не разобран — повторю")
    items = route(verify(data["items"], known), repo_runbooks(ctx, key), known)
    good, bad = [], []
    for it in items:
        v = check(ctx, it, known[it["skill"]])
        (good if v["verdict"] == "ok" else bad).append({**it, "check": v["why"]} if v["verdict"] != "ok" else it)
        if v["verdict"] != "ok":
            bad[-1]["verdict"] = v["verdict"]
    if not ctx.dry_run:
        ctx.ledger.mark("lessons", key)
        if good:
            with open(_path(ctx, key), "w", encoding="utf-8") as f:
                json.dump({"at": time.time(), "items": good}, f, ensure_ascii=False, indent=1)
    hours = _hours(ctx)
    if good:
        ctx.report(
            key,
            f"уроки в рунбуки ({len(good)}), приму сам через {hours:g} ч: "
            + "; ".join(f"{n}. [{i['skill']}] {i['text'][:140]}" for n, i in enumerate(good, 1))
            + f". Вето: `отклони уроки {key}` или `отклони урок {key} N`; сразу: `прими уроки {key}`",
        )
    if bad:
        ctx.report(
            key,
            "уроки не беру: "
            + "; ".join(
                f"[{i['skill']}] {i['text'][:100]} — {'противоречит' if i['verdict'] == 'contradicts' else 'дубль'}: "
                f"{i['check'][:160]}"
                for i in bad
            ),
        )
    ctx.log.info(f"lessons {key}: предложений {len(items)}, в работу {len(good)}, отсеяно {len(bad)}")
    return {"ticket": key, "items": len(good), "rejected": len(bad)}


def _hours(ctx) -> float:
    return float(ctx.settings.get("lessons.auto_accept_h", 24))


def repo_runbooks(ctx, key: str) -> list[str]:
    """Рунбуки реп, которые задача трогала (MR по ключу тикета), из существующих скиллов runbook-<репа>."""
    from orchestrator.agents.care.tickets.ticket_mrs import all_mrs

    try:
        mrs = all_mrs(ctx, key)
    except Exception:  # noqa: BLE001 — без MR маршрут не уточняем
        return []
    have = set(skills())
    out = []
    for m in mrs:
        sk = "runbook-" + str(m.get("project") or "").rsplit("/", 1)[-1]
        if sk in have and sk not in out:
            out.append(sk)
    return out


def route(items: list[dict], runbooks: list[str], known: dict[str, str]) -> list[dict]:
    """Урок в рунбук репы, которую задача не трогала, — в рунбук её репы (по имени репы в тексте, иначе
    единственный). ADAS-54775: «бамп adas-spec в navigation» модель положила в runbook-adcu_soc_sw."""
    out = []
    for it in items:
        sk = it["skill"]
        if sk.startswith("runbook-") and runbooks and sk not in runbooks:
            named = [r for r in runbooks if r[len("runbook-") :].lower() in it["text"].lower()]
            to = named[0] if named else (runbooks[0] if len(runbooks) == 1 else "")
            if to and to in known:
                it = {**it, "skill": to, "moved_from": sk}
        out.append(it)
    return out


def check(ctx, it: dict, skill_text: str) -> dict:
    """Ход модели: урок против целевого SKILL.md и правил кодера → {verdict: ok|contradicts|duplicate, why}.
    ADAS-54384: «правь conan.lock вместе с conanfile» — а lock в adcu перегенерирует CI, кодеру его править
    запрещено. Ответ не разобран — не ok (урок уйдёт человеку, а не в скилл)."""
    rules = prompts.render("gitlab_comments.fix_rules")
    data, _ = work.turn(
        ctx,
        engine(ctx, "task_review"),
        prompts.render(
            "lessons.check", skill=it["skill"], lesson=it["text"], skill_text=skill_text[:20000], rules=rules
        ),
        "",
        READER,
        "lessons-check",
    )
    v = str((data or {}).get("verdict") or "").strip()
    if v not in ("ok", "contradicts", "duplicate"):
        return {"verdict": "contradicts", "why": "проверка не ответила — решай сам"}
    return {"verdict": v, "why": " ".join(str(data.get("why") or "").split())[:300]}


def _load(path: str) -> dict:
    data = json.load(open(path, encoding="utf-8"))
    return data if isinstance(data, dict) else {"at": os.path.getmtime(path), "items": data}  # старый формат


def auto_accept(ctx) -> list[str]:
    """Уроки, чьё окно на вето истекло, — в скиллы с коммитом."""
    d = os.path.dirname(_path(ctx, "x"))
    out = []
    for f in sorted(os.listdir(d)):
        if not f.endswith(".json"):
            continue
        key = f[:-5]
        if time.time() - float(_load(os.path.join(d, f)).get("at") or 0) >= _hours(ctx) * 3600:
            msg = accept(ctx, key, by="auto")
            ctx.report(key, f"уроки приняты (вето не было): {msg}")
            out.append(key)
    return out


def _describe(text: str) -> str:
    m = re.search(r"^description:\s*(.+)$", text, re.M)
    return (m.group(1) if m else text.strip().splitlines()[0])[:200]


def accept(ctx, key: str, by: str = "command") -> str:
    """«@qwen прими уроки ADAS-N» или истекло окно на вето → дописать в раздел «Грабли из задач» нужных SKILL.md
    и закоммитить эти файлы (только их — рабочее дерево не трогаем)."""
    path = _path(ctx, key)
    if not os.path.exists(path):
        return f"{key}: предложений уроков нет"
    items = _load(path)["items"]
    by_skill: dict = {}
    for it in items:
        by_skill.setdefault(it["skill"], []).append(it)

    def _apply() -> str:
        files = []
        for sk, its in by_skill.items():
            f = os.path.join(SKILLS, sk, "SKILL.md")
            text = open(f, encoding="utf-8").read().rstrip("\n")
            if SECTION not in text:
                text += f"\n\n{SECTION}\n"
            text += "".join(f"\n- {it['text']} ({key})" for it in its) + "\n"
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(text)
            files.append(f)
        os.remove(path)
        return _commit(
            files, f"lessons: уроки {key} в {', '.join(by_skill)}" + ("" if by == "command" else " (автоподтверждение)")
        )

    sha = ctx.effect(
        "accept lessons", key, _apply, audit="lessons.accept", detail=lambda sha: f"{by}: {', '.join(by_skill)} {sha}"
    )
    if sha is None:
        return f"{key}: dry — не дописываю"
    where = ", ".join(f"{k} ({len(v)})" for k, v in by_skill.items())
    return f"{key}: дописал в {where}" + (f", коммит {sha}" if sha else " — коммит не вышел, закоммить config/skills")


def reject(ctx, key: str, n: int | None = None) -> str:
    """«отклони уроки ADAS-N» — все; «отклони урок ADAS-N 2» — один (по номеру из сообщения)."""
    path = _path(ctx, key)
    if not os.path.exists(path):
        return f"{key}: предложений уроков нет"
    data = _load(path)
    items = data["items"]
    if n is not None and not 1 <= n <= len(items):
        return f"{key}: урока №{n} нет (всего {len(items)})"

    def _drop() -> str:
        if n is None or len(items) == 1:
            os.remove(path)
            return "все"
        data["items"] = items[: n - 1] + items[n:]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        return f"№{n}"

    gone = ctx.effect("reject lessons", key, _drop, audit="lessons.reject", detail=lambda g: g)
    if gone is None:
        return f"{key}: dry — не отклоняю"
    left = 0 if n is None else len(items) - 1
    return f"{key}: отклонил {gone}" + (f"; осталось {left}, приму в срок" if left else "")


def _commit(files: list[str], msg: str) -> str:
    """git commit только этих файлов (pathspec: проиндексированное другое не захватит). → короткий sha или ''."""
    rel = [os.path.relpath(f, _ROOT) for f in files]
    r = subprocess.run(["git", "-C", _ROOT, "commit", "-q", "-m", msg, "--", *rel], capture_output=True, text=True)
    if r.returncode != 0:
        return ""
    return subprocess.run(
        ["git", "-C", _ROOT, "rev-parse", "--short", "HEAD"], capture_output=True, text=True
    ).stdout.strip()


@registry.agent("lessons.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"lessons готово: тикетов={len(results)} предложений={sum(r['items'] for r in results)}")
    return {"tickets": len(results), "details": results}


lessons = registry.pipeline(
    "lessons",
    [Produce(lambda ctx: None), select, Limit(lambda ctx: 2), ForEach(lessons_one, on_error="collect"), report],
)
