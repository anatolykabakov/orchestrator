"""Проверка критичных замечаний по коду (форк сессии ревью): опровергнутое не публикуется, подтверждённое —
текстом «проблема → почему → как исправить» и блоком suggestion."""

from __future__ import annotations

import os
import re

from orchestrator.core.services.engines.opencode import _extract_json
from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import READER
from orchestrator.agents.review.models import CRITICAL, Finding


def verify(ctx, eng, wt, sid: str, mr, findings: list[Finding]) -> list[Finding]:
    """Критичные замечания — один ход в форке сессии ревью (код уже прочитан, основная сессия не растёт): по каждому
    проверка «подтверди или опровергни по коду», причина и правка. Опровергнутое не публикуется; подтверждённое
    уходит текстом «проблема → почему → как исправить» и, если правка — несколько строк у якоря, блоком suggestion.
    Пачкой в один ход, как триаж → правка тредов: на локальной модели запуск на каждое замечание дорог.

    21.11 adcu!2949: «флаг до легаси-ноды не доходит» — вывод из имени класса, mqtt_client.cpp модель не открывала;
    переспрошенная, за один ход нашла цепочку mqtt_subscibe → AccessibleMqttSubscribe → CreateSubscription(MQTT)."""
    crit = [f for f in findings if f.severity == CRITICAL]
    if not ctx.settings.get("review.verify", True) or not sid or not crit:
        return findings
    by_n = _ask(ctx, eng, wt, sid, mr, crit)
    if by_n is None:
        return findings
    if not by_n:
        ctx.log.info(f"{mr['id']}: проверка замечаний без разбираемого ответа — публикую как есть")
    out, n = [], 0
    for f in findings:
        if f.severity != CRITICAL:
            out.append(f)
            continue
        n += 1
        f = _judge(ctx, mr, f, by_n.get(n, {}))
        if f:
            out.append(f)
    return out


def _ask(ctx, eng, wt, sid, mr, crit: list[Finding]) -> dict[int, dict] | None:
    """Ход проверки в одноразовом форке сессии → {n: вердикт модели}; None — проверка не состоялась."""
    lines = []
    for n, f in enumerate(crit, 1):
        where = f"{f.file}:{f.line}" if f.line else (f.file or "общее")
        lines.append(f"### #{n} ({where})\n{f.comment}")
    try:
        final, fork_id = eng.run(
            prompts.render("review.verify", findings="\n\n".join(lines), style=prompts.text("review.style")),
            cwd=wt,
            agent=READER,
            resume=sid,
            fork=True,
            timeout=int(ctx.settings.get("review.verify_timeout_s", 1800)),
            stream_path=os.path.join(
                os.path.dirname(ctx.ledger.path), "traces", f"oc-review-verify-{ctx.run_id}.jsonl"
            ),
        )
    except Exception as e:  # noqa: BLE001 — проверка не состоялась: замечания остаются как есть
        ctx.log.info(f"{mr['id']}: проверка замечаний не состоялась ({type(e).__name__})")
        return None
    if fork_id and fork_id != sid:
        eng.delete_session(fork_id, wt)  # одноразовый форк: 26.11 форки — 25% базы opencode, не удалялись
    data = _extract_json(final) if final else None
    if not (isinstance(data, dict) and isinstance(data.get("findings"), list)) and final:
        # 22.11 eval adcu!2949: «"code": null (факт ОС: …)» — невалидный JSON, разбор падал, и все замечания, в т.ч.
        # опровергнутое по коду, уходили как есть; пояснение после null/строки — выкидываем и разбираем снова
        fixed = strip_asides(final)
        data = _extract_json(fixed) if fixed != final else data
    raw = data.get("findings") if isinstance(data, dict) else data
    by_n = {}
    for d in raw if isinstance(raw, list) else []:
        try:
            by_n[int(d.get("n"))] = d
        except (AttributeError, TypeError, ValueError):
            continue
    return by_n


def _judge(ctx, mr, f: Finding, d: dict) -> Finding | None:
    """Вердикт проверки по замечанию → замечание к публикации (подтверждённое — с причиной и правкой) | None."""
    verdict = str(d.get("verdict") or "").lower()
    prem = d.get("premises") if isinstance(d.get("premises"), list) else []
    if verdict == "confirmed" and any(isinstance(p, dict) and not p.get("code") for p in prem):
        verdict = "refuted"  # предпосылка без решающего звена path:line — замечание не доказано (правило промпта)
        d = {
            **d,
            "why": "предпосылка без path:line: "
            + "; ".join(str(p.get("claim"))[:80] for p in prem if isinstance(p, dict) and not p.get("code")),
        }
    if verdict == "refuted":
        ctx.log.info(
            f"{mr['id']}: замечание {f.file}:{f.line} опровергнуто проверкой — "
            f"{str(d.get('why') or d.get('evidence'))[:200]}"
        )
        return None
    if verdict == "confirmed" and str(d.get("comment") or "").strip():
        return f.but(comment=str(d["comment"]).strip()[:3000] + suggestion(f.line, d.get("replace")))
    return f


def suggestion(line: int, rep) -> str:
    """Правка из форка → блок suggestion GitLab (автор применяет кнопкой): только строки вокруг якоря, ≤ 20."""
    if not isinstance(rep, dict) or not line:
        return ""
    try:
        a, b, line = int(rep.get("from")), int(rep.get("to")), int(line)
    except (TypeError, ValueError):
        return ""
    code = str(rep.get("code") or "").rstrip("\n")
    if not (a <= line <= b) or b - a > 20 or "```" in code:
        return ""
    return f"\n\n```suggestion:-{line - a}+{b - line}\n{code}\n```"


_ASIDE = re.compile(r'(:\s*(?:null|"(?:[^"\\]|\\.)*"))\s*\(')


def strip_asides(text: str) -> str:
    """`"code": null (пояснение (с) скобками)` → `"code": null`: пояснение после значения ломает JSON."""
    out, pos = [], 0
    for m in _ASIDE.finditer(text):
        if m.start() < pos:
            continue
        i, depth = m.end(), 1
        while i < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        if m.group(1).rstrip().endswith("null") and text[i : i + 1] == '"':
            i += 1  # «null (…)"» — модель закрыла кавычкой, как строку
        out.append(text[pos : m.start()] + m.group(1))
        pos = i
    out.append(text[pos:])
    return "".join(out)
