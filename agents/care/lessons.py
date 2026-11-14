"""lessons — уроки задачи в скиллы-рунбуки: знание, которое пригодится другим задачам, а не выводы этой.

ADAS-54813 дал такие факты: a0 LocalMap — центр полосы относительно машины, + влево; фаза качания — по
взаимному спектру, не по корреляции (знак ↔ сдвиг на полпериода); прошивка бэга — git_info на момент
записи (params.json), meta/versions_adas — снимки при выгрузке; LocalMap и VisionLaneMarkList совпадают.
Не записанные, они теряются, и следующая сессия ошибается так же.

- когда: задача закрыта джобой jira-close, или выводы задачи на анализ полные (analysis_review), — раз на тикет;
- ход: свежая сессия orc-reader по описанию тикета и моим комментариям → предложения {skill, text, why};
- код: только существующие скиллы config/skills/*, текст не длиннее 400 символов, без дублей уже записанного;
- предложения — в var/lessons/<тикет>.md и в канал; «@qwen прими уроки ADAS-N» дописывает их в раздел
  «Грабли из задач» нужных SKILL.md (коммит — человеку).
"""

from __future__ import annotations

import json
import os
import re

from ...core import ForEach, Limit, Produce, registry
from ...core.errors import SkipItem
from ...services import identity
from .. import prompts, work
from ..taskctx import READER, engine

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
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
    """Тикеты, закрытые jira-close, и задачи на анализ с полными выводами — ещё без уроков."""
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
        "lessons.propose", ticket=key, ticket_text=f"{tk.get('summary', '')}\n\n{tk.get('description') or ''}"[:12000],
        comments="\n\n".join(f"#{n}:\n{(c.get('body') or '')[:6000]}" for n, c in enumerate(mine, 1)) or "(нет)",
        skills="\n".join(f"- {s}: {_describe(known[s])}" for s in known))
    data, _ = work.turn(ctx, engine(ctx, "task_review"), prompt, "", READER, "lessons")
    if not isinstance(data, dict) or "items" not in data:
        raise SkipItem(f"{key}: ответ уроков не разобран — повторю")
    items = verify(data["items"], known)
    if not ctx.dry_run:
        ctx.ledger.mark("lessons", key)
        if items:
            with open(_path(ctx, key), "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False, indent=1)
    if items:
        ctx.report(key, f"уроки в рунбуки ({len(items)}): "
                        + "; ".join(f"[{i['skill']}] {i['text'][:120]}" for i in items)
                        + f". Принять — команда боту: `прими уроки {key}`")
    ctx.log.info(f"lessons {key}: предложений {len(items)}")
    return {"ticket": key, "items": len(items)}


def _describe(text: str) -> str:
    m = re.search(r"^description:\s*(.+)$", text, re.M)
    return (m.group(1) if m else text.strip().splitlines()[0])[:200]


def accept(ctx, key: str) -> str:
    """«@qwen прими уроки ADAS-N» → дописать предложения в раздел «Грабли из задач» нужных SKILL.md."""
    path = _path(ctx, key)
    if not os.path.exists(path):
        return f"{key}: предложений уроков нет"
    items = json.load(open(path, encoding="utf-8"))
    if not ctx.acting("accept lessons", key):
        return f"{key}: dry — не дописываю"
    by: dict = {}
    for it in items:
        by.setdefault(it["skill"], []).append(it)
    for sk, its in by.items():
        f = os.path.join(SKILLS, sk, "SKILL.md")
        text = open(f, encoding="utf-8").read().rstrip("\n")
        if SECTION not in text:
            text += f"\n\n{SECTION}\n"
        text += "".join(f"\n- {it['text']} ({key})" for it in its) + "\n"
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(text)
    os.remove(path)
    ctx.ledger.audit("lessons.accept", key, "ok", ", ".join(by), run_id=ctx.run_id)
    return f"{key}: дописал в {', '.join(f'{k} ({len(v)})' for k, v in by.items())} — закоммить config/skills"


@registry.agent("lessons.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"lessons готово: тикетов={len(results)} предложений={sum(r['items'] for r in results)}")
    return {"tickets": len(results), "details": results}


lessons = registry.pipeline(
    "lessons",
    [Produce(lambda ctx: None), select, Limit(lambda ctx: 2), ForEach(lessons_one, on_error="collect"), report],
)
