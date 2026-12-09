"""Бэги задачи: имена бэгов из текста тикета, предзагрузка индекса до хода модели, паспорта сборок для плана.
Общее у конвейера задач (task) и комментариев Jira (agents/jira/comments) — раньше jira импортировал приватное из task."""

from __future__ import annotations

import os

from orchestrator.core.services.bags import BAG_RE

BAG = BAG_RE


def prefetch(ctx, tk: dict) -> list[str]:
    """Бэги из тикета — индекс tar + meta параллельно ДО хода модели (первое обращение к бэгу ~10 мин:
    обход индекса 3-ГБ архива; модель иначе ждёт их по одному)."""
    text = " ".join(
        [
            tk.get("summary", ""),
            tk.get("description", "") or "",
            *[(c.get("body") or "") for c in tk.get("comments") or []],
        ]
    )
    bags = sorted(set(BAG.findall(text)))
    if not bags or not ctx.settings.get("task.prefetch_bags", True):
        return []
    try:
        from concurrent.futures import ThreadPoolExecutor

        from orchestrator.core.services.bags.read import env_root
        from orchestrator.core.services.bags import BagStore
    except Exception:  # noqa: BLE001 — нет зависимостей бэгов — модель сделает сама
        return []
    store = BagStore(env_root())

    def one(b):
        try:
            store.fetch(b, [])
            return b
        except Exception as e:  # noqa: BLE001
            ctx.log.info(f"prefetch {b}: {type(e).__name__}: {str(e)[:120]}")
            return ""

    with ThreadPoolExecutor(max_workers=min(4, len(bags))) as ex:
        done = [b for b in ex.map(one, bags) if b]
    ctx.log.info(f"task {tk.get('key', '')}: бэги проиндексированы заранее: {', '.join(done) or '—'}")
    return done


def passports(ctx, bags: list[str]) -> str:
    """Паспорта бэгов задачи (сборка по meta с доказательствами + пины пакетов из conan.lock коммита) — фактом
    в план: подпись версии в тикете бывает неверной (ADAS-54813: «2.6.5» оказался 2.7.0-rc.2, у бэга AW мета —
    от следующей прошивки). Кэш — в каталоге бэга (core/services/bags.passport)."""
    if not bags:
        return ""
    try:
        from orchestrator.core.services.bags.read import env_root
        from orchestrator.core.services.bags import BagStore, passport
    except Exception:  # noqa: BLE001
        return ""
    store, repo, out = (
        BagStore(env_root()),
        os.path.expanduser(
            (ctx.settings.get("checkouts", {}) or {}).get("adas/mw/adcu/adcu_soc_sw", "~/atom/adcu_soc_sw")
        ),
        [],
    )
    for b in bags[: int(ctx.settings.get("task.max_passports", 8))]:
        try:
            out.append(passport(store, b, repo))
        except Exception as e:  # noqa: BLE001
            ctx.log.info(f"паспорт {b}: {type(e).__name__}: {str(e)[:120]}")
    return compact_passports(out)


# В промпт — только то, на чём стоит план: сборка, пины пакетов, режим DA; одинаковые сборки — одной записью.
# 25.11 (ревью сессий ADAS-55322): четыре полных паспорта (снимки versions_adas, топики, все ноды) — 5,6 тыс.
# знаков, 23% промпта плана; доказательства целиком — инструментом bag_build по бэгу.
_PASSPORT_KEEP = ("СБОРКА", "пакеты", "режим DA", "ближайший тег")


def compact_passports(texts: list[str]) -> str:
    groups: dict[str, list] = {}
    for t in texts:
        lines = t.strip().splitlines()
        if not lines:
            continue
        bag = lines[0].split(":", 1)[0].strip()
        keep = [ln for ln in lines[1:] if ln.startswith(_PASSPORT_KEEP)]
        key = "\n".join(keep)
        groups.setdefault(key, []).append(bag)
    out = []
    for keep, bags in groups.items():
        out.append(
            f"{', '.join(bags)}:\n" + ("\n".join("  " + ln for ln in keep.splitlines()) or "  (сборка не определена)")
        )
    if out:
        out.append(
            "Доказательства (снимки versions_adas, топики, ноды) — bag_build по бэгу, если сборка под сомнением."
        )
    return "\n".join(out)
