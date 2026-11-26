"""precheck — предпроверка моих MR по памяти ревьюеров (план, этап 3: C2, C3).

Повторяющиеся замечания ревьюеров за год (var/research/research_gitlab_jira.md, 1.5): не тот lock-файл,
пин на тестовом канале `@atom/mr-N` перед слиянием, удалённые ключи конфигов и старые имена топиков,
гайдлайны appware (spdlog вместо логгера AW, свои часы вместо часов AW, сырые примитивы синхронизации,
типы FT в коде Atom, закомментированный тест), пустое описание. Каждое — день и больше лишнего раунда.

Правила — код по диффу (регэкспы), раз на head MR; находки — подсказкой мне в канал, в MR не пишем.
Пустое описание — команда боту `опиши <MR>`: черновик из диффа и тикета ставит в описание мой MR.
"""

from __future__ import annotations

import hashlib
import re

from orchestrator.core import ForEach, Limit, Produce, registry

_HUNK_FILE = re.compile(r"^\+\+\+ (\S+)$", re.M)


def _files(diff: str) -> dict[str, list[str]]:
    """Дифф MR → {файл: строки диффа (+/-)}."""
    out, cur = {}, None
    for ln in diff.splitlines():
        m = re.match(r"^\+\+\+ (\S+)$", ln)
        if m:
            cur = m.group(1)
            out.setdefault(cur, [])
            continue
        if cur and ln[:1] in "+-" and not ln.startswith(("+++", "---")):
            out[cur].append(ln)
    return out


def rules(diff: str, mr: dict) -> list[str]:
    """Находки по диффу. mr — {draft, target, description}."""
    files = _files(diff)
    added = {f: [ln[1:] for ln in ls if ln.startswith("+")] for f, ls in files.items()}
    removed = {f: [ln[1:] for ln in ls if ln.startswith("-")] for f, ls in files.items()}
    out = []
    conanfile = [f for f in files if f.endswith("conanfile.py")]
    lock = [f for f in files if f.endswith("conan.lock")]
    if conanfile and not lock and any(re.search(r'"[\w.+-]+/[^"]+@', ln) for f in conanfile for ln in added[f]):
        out.append(
            "conanfile.py поменял пины, conan.lock — нет: лок не перегенерирован (частое замечание: «лок не тот»)"
        )
    if not mr.get("draft"):
        pins = sorted(
            {
                m
                for f in conanfile + lock
                for ln in added[f]
                for m in re.findall(r'([\w.+-]+/[^"@\s]+@atom/(?:mr-\d+|temp|dev))', ln)
            }
        )
        if pins:
            out.append(
                f"пины на тестовом канале перед слиянием: {', '.join(pins[:5])} — «так вливать нельзя», нужен релизный тег"
            )
    for f, ls in removed.items():
        if re.search(r"\.(json|ya?ml|cfg)$", f):
            gone = {m.group(1) for ln in ls for m in [re.search(r'^\s*"?([\w.-]+)"?\s*[:=]', ln)] if m}
            kept = {m.group(1) for ln in added.get(f, []) for m in [re.search(r'^\s*"?([\w.-]+)"?\s*[:=]', ln)] if m}
            lost = sorted(gone - kept)
            if lost:
                out.append(
                    f"{f}: удалены ключи {', '.join(lost[:6])} — на борту конфиг может их содержать (unknown key, нода не стартует)"
                )
    topics_gone = sorted(
        {t for ls in removed.values() for ln in ls for t in re.findall(r'"(/[\w/]+/[\w]+)"', ln)}
        - {t for ls in added.values() for ln in ls for t in re.findall(r'"(/[\w/]+/[\w]+)"', ln)}
    )
    if topics_gone:
        out.append(
            f"удалены/переименованы топики: {', '.join(topics_gone[:5])} — проверь подписчиков и бэги (старые имена)"
        )
    cxx = {f: a for f, a in added.items() if re.search(r"\.(cpp|cc|h|hpp)$", f)}
    checks = (
        (r"#include\s*<spdlog", "spdlog вместо логгера AW"),
        (r"std::chrono::(system|steady)_clock::now\(", "свои часы (std::chrono::*_clock::now) вместо часов AW"),
        (
            r"\bstd::(mutex|condition_variable|thread)\b",
            "сырые примитивы синхронизации (std::mutex/condition_variable/thread) — в AW-ноде общение топиками",
        ),
        (r"\b(adc23::|FT_[A-Z])", "типы FT/adc23 в коде Atom"),
        (r"^\s*//\s*TEST(_F)?\(", "закомментированный тест — отключать, а не комментировать"),
    )
    for pat, what in checks:
        hit = [f for f, lines in cxx.items() if any(re.search(pat, ln) for ln in lines)]
        if hit:
            out.append(f"{what}: {', '.join(h.split('/')[-1] for h in hit[:4])}")
    desc = (mr.get("description") or "").strip()
    if len(re.sub(r"<!--.*?-->", "", desc, flags=re.S)) < 120:
        out.append(f"описание пустое или короткое ({len(desc)} симв.) — команда боту: `опиши {mr.get('id', '')}`")
    return out


@registry.agent("precheck.select")
def select(ctx, _p):
    from orchestrator.agents.care.events import wake

    gl = ctx.services.gitlab
    if wake.gate(ctx, "precheck") is None:  # новый head / MR — событие watch; без них — не ходим в GitLab
        return []
    me = gl.me() if hasattr(gl, "me") else ""
    rows = (
        gl.cli.json("GET", f"/api/v4/merge_requests?author_username={me}&state=opened&scope=all&per_page=100") or []
        if hasattr(gl, "cli")
        else []
    )
    out = []
    for m in rows:
        ref = m.get("references", {}).get("full", "")
        key = f"{ref}@{m.get('sha', '')}"
        if ref and not ctx.ledger.done("precheck", key):
            draft = bool(m.get("draft") or m.get("work_in_progress")) or m.get("title", "").lower().startswith("draft")
            out.append(
                {
                    "id": ref,
                    "web_url": m.get("web_url", ""),
                    "draft": draft,
                    "target": m.get("target_branch", ""),
                    "description": m.get("description") or "",
                    "key": key,
                    "branch": m.get("source_branch", ""),
                    "title": m.get("title", ""),
                }
            )
    ctx.log.info(f"precheck: моих MR с новым head {len(out)}")
    return out


@registry.agent("precheck.one")
def one(ctx, mr: dict):
    _head_event(ctx, mr)
    found = rules(ctx.services.gitlab.diff(mr["id"]) or "", mr)
    if found:
        # раз на набор находок, а не на head: новый пуш с теми же находками — не повод писать снова
        # (appware!375 — одно и то же 4 раза за вечер)
        # по правилам, без имён файлов («сырой mutex: a.cpp» → «сырой mutex»): другой набор файлов в пуше — не новое
        digest = hashlib.sha1("\n".join(sorted({f.split(":", 1)[0] for f in found})).encode()).hexdigest()[:12]
        ctx.report(mr, "предпроверка по памяти ревьюеров:\n    " + "\n    ".join(found), once=f"precheck:{mr['id']}:{digest}")
    if not ctx.dry_run:
        ctx.ledger.mark("precheck", mr["key"])
    return {"mr": mr["id"], "found": len(found)}


def describe(ctx, ref: str) -> str:
    """«опиши <MR>»: черновик описания моего MR из диффа и тикета → в описание MR (с подписью ИИ). → ответ в тред."""
    gl = ctx.services.gitlab
    m = gl.get_mr(ref) or {}
    if not m:
        return f"{ref}: MR не найден"
    if not m.get("mine"):
        return f"{m['id']}: не мой MR — описание не трогаю"
    key = re.search(r"[A-Z][A-Z0-9]+-\d+", f"{m.get('title', '')} {m.get('branch', '')}")
    ticket = ""
    if key and hasattr(ctx.services.jira, "issue"):
        try:
            t = ctx.services.jira.issue(key.group(0))
            ticket = f"{key.group(0)}: {t.get('summary', '')}\n{(t.get('description') or '')[:3000]}"
        except Exception:  # noqa: BLE001
            ticket = key.group(0)
    from orchestrator.agents import prompts

    text = (
        ctx.services.opencode.ask(
            prompts.render(
                "precheck.describe",
                mr=m["id"],
                title=m.get("title", ""),
                ticket=ticket or "(тикета нет)",
                old=(m.get("description") or "(пусто)")[:2000],
                diff=(gl.diff(m["id"]) or "")[:40000],
            ),
            timeout=600,
        )
        or ""
    ).strip()
    if len(text) < 80:
        return f"{m['id']}: черновик описания не получился — попробуй позже"
    if ctx.dry_run:
        ctx.acting("set MR description", m["id"])
        return f"{m['id']}: dry — описание не меняю\n\n{text}"
    ctx.effect(
        "set MR description",
        m["id"],
        lambda: gl.set_description(m["id"], text, role="assistant"),
        audit="precheck.describe",
        detail=text[:80],
    )
    return f"{m['id']}: описание обновлено — {m.get('web_url', '')}"


def _head_event(ctx, mr: dict) -> None:
    """Новый head моего MR: коммиты не от демона (человек или CI-робот пушил в ветку) — в журнал карточки работы
    (16.11: линт-коммит CI Robot в !2830 откатил fusa — заметили только на ревью)."""
    from orchestrator.services import units
    from orchestrator.agents import work

    try:
        foreign = work.foreign_recent(ctx, mr, window_s=6 * 3600)
    except Exception:  # noqa: BLE001
        return
    if foreign:
        units.event(
            ctx.ledger,
            units.unit(mr),
            "MR",
            f"{mr['id'].rsplit('/', 1)[-1]}: новые коммиты не от демона — " + "; ".join(foreign[:3]),
            mr.get("web_url", ""),
            dry=ctx.dry_run,
        )


@registry.agent("precheck.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"precheck готово: MR={len(results)} находок={sum(r['found'] for r in results)}")
    return {"mrs": len(results)}


precheck = registry.pipeline(
    "precheck",
    [Produce(lambda ctx: None), select, Limit(lambda ctx: 5), ForEach(one, on_error="collect"), report],
)
