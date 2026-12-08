"""Тексты задачи для людей: метки и список шагов плана, описание MR, комментарий-итог в тикет. Чистое оформление
по плану и статусам шагов — без ходов модели и записи (их делает agents/task)."""

from __future__ import annotations

import re

from orchestrator.services import identity


def step_labels(steps: list[dict]) -> dict[int, str]:
    """n → «репа.подпункт» (1.1, 1.2, 2.1 — по порядку первого появления репы); шаг без репы (анализ) — «N»."""
    order, sub, out, plain = [], {}, {}, 0
    for i, st in enumerate(steps, 1):
        n = st.get("n", i)  # без n (старые итоги) — по позиции
        repo = st.get("repo") or ""
        if not repo:
            plain += 1
            out[n] = str(plain)
            continue
        if repo not in order:
            order.append(repo)
        sub[repo] = sub.get(repo, 0) + 1
        out[n] = f"{order.index(repo) + 1}.{sub[repo]}"
    return out


def plan_text(steps: list[dict]) -> str:
    """План для лога: строка на репу (заголовок MR) и её подпункты 1.1, 1.2…; шаги анализа — номерами."""
    labels, lines, seen = step_labels(steps), [], set()
    for st in steps:
        repo = st.get("repo") or ""
        if repo and repo not in seen:
            seen.add(repo)
            lines.append(f"  {labels[st['n']].split('.')[0]}. {repo} — {st.get('title') or ''}".rstrip(" —"))
        pad = "     " if repo else "  "
        lines.append(f"{pad}{labels[st['n']]} {' '.join(st['action'].split())[:140]}")
    return "\n".join(lines)


def mr_body(
    key: str,
    results: list[dict],
    mine: list[int],
    done: list[int],
    base: dict | None = None,
    notes: str = "",
    base_red: list[str] | None = None,
) -> str:
    """Описание MR задачи для ревьюера: что сделано (итоги кодера), что пропущено и почему, как проверено.
    Раньше — тексты шагов плана с «Тест:» и 3000 символов анализа (adas/replay!67, 15.11: «нейрослоп»).
    notes — разделы кодера по требованию плана или правил репы («Изменённое поведение», совместимость; 27.11
    appware!385: требование было в плане, а места в описании не было)."""

    def _one(text: str) -> str:
        return " ".join(str(text or "").split())

    lines = ["**Что сделано**"] + [f"- {_one(results[n - 1].get('summary') or results[n - 1]['action'])}" for n in done]
    skipped = [n for n in mine if str(results[n - 1].get("status", "")).startswith("пропущен")]
    if skipped:
        lines += ["", "**Не сделано по задаче**"] + [
            f"- {_one(results[n - 1]['title'] or results[n - 1]['action'])[:120]} — "
            f"{_one(results[n - 1]['status']).removeprefix('пропущен:').strip()}"
            for n in skipped
        ]
    if notes.strip():
        lines += ["", notes.strip()]
    if base:
        lines += [
            "",
            f"**Поверх {base['id'].rsplit('/', 1)[-1]}** ({base.get('web_url') or base['id']}): ветка от его ветки, "
            "MR — в неё; после его мержа GitLab перенаправит этот MR в дефолтную ветку.",
        ]
    lines += [
        "",
        "**Как проверено**",
        "- сборка: verify-скрипт репы (config/verify) — "
        + (
            "собрано; красные тесты те же, что на базе без этой правки (сверено сборкой базы), — не от неё: "
            + ", ".join(f"`{t}`" for t in base_red[:10])
            if base_red
            else "зелёный перед push"
        ),
        "",
        f"Задача: {identity.jira_url().rstrip('/')}/browse/{key}",
    ]
    return "\n".join(lines)


_OWN_INFRA = re.compile(r"нет чекаута|нет verify|config/verify|lock|инфраструктур|на паузе|ждём сборку", re.I)


def _public_status(item: str) -> str:
    """«3 — нет чекаута» → «3 — техническая причина на стороне оркестратора (разбирается)» для публичного тикета."""
    label, _, st = item.partition(" — ")
    return f"{label} — техническая причина на стороне оркестратора (разбирается)" if _OWN_INFRA.search(st) else item


def jira_comment(plan: dict, results: list[dict]) -> str:
    """Ответ в тикет: текст модели + ссылки на MR, реально открытые/обновлённые в этом прогоне."""
    body = plan.get("jira_comment") or ""
    # продолжение без хода модели (все шаги отсеяны still_blocked) — не «нужно уточнить»: задача уже начата
    if not plan.get("steps") and plan.get("needs") and not plan.get("continued"):
        # начать нельзя: явно «нужно уточнить» + вывод + что нужно — владелец доуточнит комментарием в тикете,
        # jira-comments подхватит и продолжит (ADAS-52487)
        from orchestrator.agents.care.tickets.open_items.store import MR_REF as _MR, _RELEASE, _RIDE

        # ждём события (заезд, мерж, выпуск) — не вопрос владельцу (26.11 ревью сессий ADAS-55323: «нужно уточнить»,
        # хотя ждали заезда)
        waits = bool(_RIDE.search(plan["needs"]) or _MR.search(plan["needs"]) or _RELEASE.search(plan["needs"]))
        head = (
            "*Ждём внешнего события — продолжу, когда оно случится.*"
            if waits
            else "*В нынешнем виде задачу не начать — нужно уточнить.*"
        )
        verdict = (plan.get("verdict") or plan.get("deliverable") or "").strip()
        body = "\n\n".join(
            x
            for x in (
                head,
                verdict if verdict and verdict not in body else "",
                body,
                (
                    (f"*Ждём:* {plan['needs']}" if waits else f"*Нужно от владельца:* {plan['needs']}")
                    if plan["needs"] not in body
                    else ""
                ),
                "" if waits else "Доуточни комментарием здесь — продолжу с ним.",
            )
            if x
        )
    # Факты — из статусов шагов, не из текста модели: текст пишется до сборки и пуша и может описывать
    # то, что в итоге не попало ни в один MR (ADAS-52713: «DA читает host_lane.valid», а navigation красная).
    labels = step_labels(plan.get("all_steps") or plan.get("steps") or results)
    missed: dict[str, list[str]] = {}
    for n, r in enumerate(results, 1):
        st = str(r.get("status", "") or "")
        if r.get("repo") and not r.get("mr") and st not in ("запушено", "сделано") and not st.startswith("dry:"):
            missed.setdefault(r["repo"], []).append(
                f"{labels.get(r['i'] + 1 if isinstance(r.get('i'), int) else r.get('n', n), n)} — {st or 'не сделан'}"
            )
    said = body.strip()  # текст модели (или «нужно уточнить»)
    if missed and said:
        # причины окружения оркестратора (чекаут, verify, lock) — владельцу в канал, в тикет — без деталей
        body += "\n\n*Не сделано (в MR не попало):*\n" + "\n".join(
            f"- {repo.rsplit('/', 1)[-1]}: " + "; ".join(_public_status(x) for x in items)
            for repo, items in missed.items()
        )
    mrs, seen = [], set()
    for r in results:
        if r.get("mr") and r["mr"] not in seen:  # подпункты одной репы — один MR, одна строка
            seen.add(r["mr"])
            mrs.append(f"- {r['mr']} — {r['title'] or r['action'][:60]}")
    if mrs:
        body += "\n\nMR:\n" + "\n".join(mrs)
    if not said and not mrs:
        # 26.11 (ревью сессий ADAS-55322/52774): модель ничего не сказала и в MR ничего не попало (все шаги «нет
        # чекаута») — в тикет уходило одно «Ждём: …», будто работа идёт. Тикет не трогаем; владельцу — ❗ в канал
        return ""
    if results and plan.get("needs"):  # шаг отложен до зависимости (MR/тег) — чего ждём
        body += f"\n\nЖдём: {plan['needs']}"
    return body.strip()
