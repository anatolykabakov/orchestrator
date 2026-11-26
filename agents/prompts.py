"""Промпты — в config/prompts/<юзкейс>.md (как рунбуки в config/runbooks/): правятся без кода.

Один файл на юзкейс, ходы и их блоки — секциями: строка `<!-- prompt: имя -->` открывает секцию
(текст до первого маркера — шапка-комментарий файла). Код только подставляет данные:
    prompts.render("review.filter", report=..., ...)  # файл review.md, секция filter
В секции `{имя}` — данные (необязательный блок приходит готовым текстом или ""), `{p[файл.секция]}` —
вставка другой секции. Литеральные { } удвоены: {{ }}. Файлы читаются на каждом вызове — правка
промпта работает без перезапуска демона.
"""

from __future__ import annotations

from orchestrator import paths
import json
import os
import re

from orchestrator.services.runbooks import join_runbooks

_DIR = os.path.join(paths.ROOT, "config", "prompts")
_MARK = re.compile(r"^<!-- prompt: ([\w.-]+) -->[ \t]*$", re.M)


def sections(usecase: str) -> dict[str, str]:
    """Секции файла юзкейса: {имя: текст}."""
    with open(os.path.join(_DIR, usecase + ".md"), encoding="utf-8") as f:
        parts = _MARK.split(f.read())
    return {parts[i]: parts[i + 1].strip("\n") for i in range(1, len(parts) - 1, 2)}


def text(name: str) -> str:
    """Секция «юзкейс.имя» как есть (без подстановок)."""
    usecase, _, sec = name.partition(".")
    try:
        return sections(usecase)[sec]
    except KeyError:
        raise KeyError(f"нет промпта {name}: секции {sec!r} в config/prompts/{usecase}.md") from None


class _Include(dict):
    def __missing__(self, name: str) -> str:
        return text(name)


class _Fields(dict):
    """Данные шаблона; поле, которое шаблон ждёт, а код не передал (промпт выкатили раньше кода —
    файлы читаются на каждом вызове, код — при старте демона), — пусто и предупреждение, не KeyError."""

    def __init__(self, name, **kw):
        super().__init__(**kw)
        self._name = name

    def __missing__(self, key):
        import logging

        logging.getLogger("orchestrator.prompts").warning(f"промпт {self._name}: нет поля {{{key}}} — пусто")
        return ""


def render(name: str, **data) -> str:
    """Шаблон хода с данными; {p[x]} внутри — вставка фрагмента x.md."""
    return text(name).format_map(_Fields(name, p=_Include(), **data))


def block(s: str) -> str:
    """Необязательный блок промпта: непустой — с пустой строкой после, пустой — ничего."""
    return s.rstrip("\n") + "\n\n" if s and s.strip() else ""


def runbook(*parts: str) -> str:
    """Блок рунбуков (юзкейс + репо) с шапкой «ориентир, верь коду» или ""."""
    rb = join_runbooks(*parts)
    return block(text("session.runbook_head") + "\n" + rb) if rb else ""


def tools_note(sid: str) -> str:
    """Пометка про инструменты для хода, продолжающего сессию (sid непустой): Code Mode при резюме
    пишет модели «tools.orcgitlab.* no longer available» — ложь, MCP подключён (проверено на qwen)."""
    return block(render("session.tools_note")) if sid else ""


# --- раз на сессию: правила хода и рунбуки -----------------------------------------------------------
# Всё, что мы шлём в ход, оседает в истории сессии. Статичное (правила хода, рунбуки) шлём в сессию
# один раз, дальше — строка-ссылка; раз в REFRESH_TURNS ходов — снова целиком (после сжатия контекста
# старое могло выпасть). Отметки — в ledger по id сессии.
REFRESH_TURNS = 12


def _sent(ctx, sid: str) -> dict:
    if not sid:
        return {"n": 0, "k": {}}
    try:
        return json.loads(ctx.ledger.get_state(f"prompt.sent.{sid}", "") or "") or {"n": 0, "k": {}}
    except (ValueError, TypeError):
        return {"n": 0, "k": {}}


def _need_full(ctx, sid: str, kind: str) -> bool:
    st = _sent(ctx, sid)
    n0 = st["k"].get(kind)
    return not sid or n0 is None or st["n"] - n0 >= REFRESH_TURNS


def mark_sent(ctx, sid: str, kinds) -> None:
    """После хода (sid — итоговый): ход засчитан, kinds ушли в сессию целиком. dry — не метим: ход шёл в
    форке, живая сессия правил не видела (тест «dry не трогает ledger», 15.11: иначе боевой ход счёл бы правила
    уже отправленными и послал бы ссылку «как выше» в сессию, где их нет)."""
    if not sid or getattr(ctx, "dry_run", False):
        return
    st = _sent(ctx, sid)
    st["n"] += 1
    for k in kinds:
        st["k"][k] = st["n"]
    ctx.ledger.set_state(f"prompt.sent.{sid}", json.dumps(st))


def rules(ctx, sid: str, name: str, title: str) -> tuple[str, list[str]]:
    """Правила хода (секция name) целиком или ссылка «как выше». → (блок, [name] если целиком)."""
    if _need_full(ctx, sid, name):
        return block(render(name)), [name]  # render — с фрагментами {p[…]} (session.code_comments)
    return block(render("session.rules_ref", title=title)), []


def runbooks_once(ctx, sid: str, items) -> tuple[str, list[str]]:
    """Рунбуки [(имя, текст, путь[, скилл])]: рунбук-скилл — одной строкой (модель откроет сам скилл);
    остальные (рунбуки юзкейсов) — целиком, если ещё не были в сессии, иначе путями."""
    full, refs, kinds, skills = [], [], [], []
    for item in items:
        name, body, path = item[:3]
        if len(item) > 3 and item[3]:  # рунбук-скилл: модель откроет сама, в ход — только имя
            skills.append(item[3])
            continue
        if not (body and body.strip()):
            continue
        kind = f"runbook:{name}"
        if _need_full(ctx, sid, kind):
            full.append(body)
            kinds.append(kind)
        else:
            refs.append(path or name)
    out = runbook(*full) if full else ""
    if refs:
        out += block(render("session.runbook_ref", paths=", ".join(refs)))
    if skills:
        out += block(render("session.runbook_skill", skills=", ".join(f"`{x}`" for x in skills)))
    return out, kinds


def _stem(path: str) -> str:
    """Модуль файла: .hpp/.cpp/.h одного имени — один модуль (тред на .cpp, вопрос — на .hpp)."""
    base = (path or "").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[0] if "." in base else base


def decisions_once(ctx, sid: str, log: list[dict], focus_paths=()) -> tuple[str, list[str]]:
    """Журнал решений MR (решённые треды) в сессию: каждый тред — один раз (раз в REFRESH_TURNS —
    снова весь); по модулям текущих тредов — подробнее. → (блок, kinds)."""
    focus = {_stem(p) for p in focus_paths if p}
    rows, kinds = [], []
    for d in log or []:
        kind = f"decision:{d['id']}"
        near = _stem(d.get("path", "")) in focus
        if not _need_full(ctx, sid, kind) and not near:
            continue
        lim = 700 if near else 200
        where = f"`{d['path']}:{d['line']}`" if d.get("path") else "общий"
        out = f" → {d['by']}: {d['outcome'][:lim]}" if d.get("outcome") else ""
        rows.append(f"- {where} · {d['who']}: {d['ask'][:lim]}{out}")
        kinds.append(kind)
    if not rows:
        return "", []
    return block(render("gitlab_comments.decisions", items="\n".join(rows))), kinds
