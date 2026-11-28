"""session_review — ревью сессии модели как ревью MR: замечания по процессу, чтобы оптимизировать оркестратор.

Метрики session_audit говорят «сколько и где»; ревью — «что пошло не так и что поменять»: по входным данным,
заданию, вызовам инструментов, работе модели, коду оркестратора и контексту — с шагом сессии как доказательством
(21.11 ADAS-55323: гейт до push противоречил ступени задачи, модель сделала лишнее — это видно только в
хронологии, не в счётчиках).

Код собирает дайджест (хронология ходов: блоки промпта и их размеры, каждый вызов инструмента с размером ответа,
ошибками и повторами, токены контекста на шаге, итог хода, что потом сделал оркестратор по audit) — ревьюер
(движок engines.session_review: opencode/claude, меняется настройкой) отдаёт замечания JSON. Итог — отчёт
var/reports/session-review/<имя>-<sid>.md, метрика review.session.<sid>, строка в канал; summary() — какие
замечания повторяются по всем сессиям (очередь доработок оркестратора).

Руками: python3 -m orchestrator.agents.infra.session_review <sid> [--dry]   (без --dry — с ходом ревьюера)
        python3 -m orchestrator.agents.infra.session_review --summary [дней]
"""

from __future__ import annotations

from orchestrator import paths
import collections
import json
import os
import re
import sys
import time

from orchestrator.core import ForEach, Produce, registry
from orchestrator.agents.infra import session_audit as audit

REPORTS = os.path.join(paths.ROOT, "var", "reports", "session-review")
DEFAULTS = {
    "window_tokens": 262144,  # окно модели (opencode.json limit.context) — доля пика контекста
    "digest_chars": 40000,  # дайджест в промпт ревьюера
    "min_total": 150_000,  # ревьюим сессии не меньше (знаков контекста) или с находками аудита
    "per_run": 2,  # сессий за прогон (ход ревьюера долгий)
    "grow": 1.3,  # повторное ревью — когда сессия выросла в столько раз
}
# 22.11: «Треды:» (не капсом) не считался заголовком — текст тредов засчитывался в «Правила триажа» (77% промпта)
_HEAD = re.compile(r"^(#{1,3} .{0,80}|[А-ЯA-Z][А-ЯA-Z ]{3,40}:|[А-ЯA-Z][а-яa-z]{2,20}:[ \t]*$)", re.M)


def _lim(ctx) -> dict:
    return {**DEFAULTS, **((ctx.settings.get("session_review") or {}) if ctx else {})}


def _blocks(prompt: str) -> list[tuple[str, int]]:
    """Блоки промпта по заголовкам → [(заголовок, знаков)] — видно, чем набит промпт."""
    heads = list(_HEAD.finditer(prompt))
    if not heads:
        return [("(без заголовков)", len(prompt))]
    out = [("(начало)", heads[0].start())] if heads[0].start() > 200 else []
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(prompt)
        out.append((m.group(0).strip()[:70], end - m.start()))
    return out


def _ctx_tokens(x: dict) -> int:
    """Контекст на шаге: новые токены + прочитанные из кэша (основная часть контекста — в кэше)."""
    t = x.get("tokens") or {}
    c = t.get("cache") or {}
    return int(t.get("input", 0) or 0) + int(c.get("read", 0) or 0) + int(c.get("write", 0) or 0)


def _args(inp: dict) -> str:
    for k in ("filePath", "path", "pattern", "id", "query"):
        if inp.get(k):
            extra = f" {inp['pattern']}" if k == "path" and inp.get("pattern") else ""
            # 26.11: без offset дочитывание после обрезки выглядело в дайджесте «повтор ×2» того же read
            if inp.get("offset") or inp.get("limit"):
                extra += f" offset={inp.get('offset') or 1}" + (f" limit={inp['limit']}" if inp.get("limit") else "")
            return str(inp[k]).replace("/workspace/atom/", "") + extra
    code = str(inp.get("code") or inp.get("command") or "")
    calls = re.findall(r"tools\.(\w+\.\w+)\(\s*(\{[^}]{0,120})", code)
    if calls:
        return "; ".join(f"{n}{a}" for n, a in calls[:3])
    return " ".join(code.split())[:120]


def digest(export: dict, events: list[str] | None = None, lim: dict | None = None) -> str:
    """Экспорт сессии → компактная хронология для ревьюера."""
    lim = {**DEFAULTS, **(lim or {})}
    msgs = export.get("messages") or []
    m = audit.measure(export)
    peak = max((_ctx_tokens(x) for x in msgs if x.get("type") == "assistant"), default=0)
    lines = [
        f"ИТОГО: {m['total'] // 1000} тыс. знаков контекста, ходов {m['turns']}, вызовов {m['tool_calls']}, сжатий "
        f"{m['compactions']}, пик контекста {peak} токенов ({peak * 100 // max(1, lim['window_tokens'])}% окна)",
        "по источникам: " + ", ".join(f"{k} {v // 1000} тыс." for k, v in m["by"].items()),
        "",
    ]
    turn = step = 0
    seen = collections.Counter()
    last_text = ""
    for x in msgs:
        t = x.get("type")
        if t == "user":
            if last_text:
                lines.append(f"  итог хода: {' '.join(last_text.split())[:600]}")
                last_text = ""
            turn += 1
            step = 0
            body = audit._text(x)
            first = " ".join(body.strip().strip('"').split())[:200]
            blocks = sorted(_blocks(body), key=lambda b: -b[1])[:8]
            lines.append(f"ХОД {turn} — задание ({len(body)} знаков): {first}")
            lines.append("  блоки: " + "; ".join(f"«{h}» {n}" for h, n in blocks))
        elif t == "synthetic":
            body = audit._text(x)
            lines.append(
                f"  [подставлено автоматически: {body.splitlines()[0][:100] if body else '?'} — {len(body)} знаков]"
            )
        elif t == "compaction":
            lines.append("  [СЖАТИЕ КОНТЕКСТА — история хода сокращена]")
        elif t == "system" and "tool catalog" in audit._text(x)[:200]:
            lines.append(f"  [каталог инструментов заново — {len(audit._text(x))} знаков]")
        elif t == "assistant":
            think = sum(len(c.get("text") or "") for c in x.get("content") or [] if c.get("type") == "reasoning")
            calls = [c for c in x.get("content") or [] if c.get("type") == "tool"]
            for c in x.get("content") or []:
                if c.get("type") == "text" and (c.get("text") or "").strip():
                    last_text = c["text"]
            if not calls and think < 3000:
                continue
            step += 1
            head = f"  шаг {step} [{x.get('agent', '')}] контекст {_ctx_tokens(x)} ток."
            if think >= 3000:
                head += f", рассуждения {think} знаков"
            lines.append(head)
            for c in calls:
                st = c.get("state") or {}
                name, args = c.get("name", "?"), _args(st.get("input") or {})
                out = audit._tool_out(st)
                flags = []
                if st.get("status") == "error":
                    err = st.get("error") or {}
                    flags.append(f"ОШИБКА {err.get('type', '')}: {str(err.get('message', ''))[:100]}")
                if "Unknown tool" in out[:200]:
                    flags.append("Unknown tool")
                # 26.11: повтор — тот же вызов целиком; по сводке args «повтором» выходила каждая правка того же файла
                # и каждый другой JS вокруг того же gitlab_file (у !130 — 47 пометок)
                key = f"{name} {json.dumps(st.get('input') or {}, sort_keys=True, ensure_ascii=False)}"
                seen[key] += 1
                if seen[key] > 1:
                    flags.append(f"повтор ×{seen[key]}")
                if len(out) > 20000:
                    flags.append("ОГРОМНЫЙ ответ")
                if "[обрезано" in out:
                    flags.append("обрезан — следующий read с offset дальше это продолжение, не повтор")
                if st.get("status") != "error" and not out.strip():
                    flags.append("пусто")
                lines.append(f"    {name} {args[:140]} → {len(out)} зн." + (f" [{'; '.join(flags)}]" if flags else ""))
    if last_text:
        lines.append(f"  итог хода: {' '.join(last_text.split())[:600]}")
    if events:
        lines += ["", "ЧТО ПОТОМ СДЕЛАЛ ОРКЕСТРАТОР (audit/лог):", *[f"  {e}" for e in events[:60]]]
    text = "\n".join(lines)
    cap = lim["digest_chars"]
    if len(text) > cap:  # середину сокращаем: начало ходов и итог важнее
        keep = cap // 2
        text = text[:keep] + f"\n  … пропущено {len(text) - cap} знаков середины …\n" + text[-keep:]
    return text


_MR_ID = re.compile(r"[\w.-]+(?:/[\w.-]+)+![0-9]+")


def _ours(key: str, text: str) -> bool:
    """Строка audit про эту сессию: mr-<id MR с дефисами> — тот же MR; тикет — ключ целым словом."""
    if key.startswith("mr-"):
        return any(re.sub(r"[^\w.-]+", "-", m) == key[3:] for m in _MR_ID.findall(text))
    return bool(re.search(rf"(?<![\w-]){re.escape(key)}(?!\d)", text))


def events(ctx, name: str, since: float, sid: str = "", until: float | None = None) -> list[str]:
    """Что делал оркестратор по этой работе: audit по ключу задачи/MR сессии, по sid и по MR, найденным в них.

    26.11 (проверка ревью сессий 25.11): пуш, описание MR и ответы в треды пишутся в audit целью-MR
    (git.push adas/…/navigation!430), без ключа задачи — у сессий задач ревьюер их не видел и трижды из трёх
    написал «после правок ни пуша, ни гейта» (55526 — блокером), хотя пуш был."""
    key = name.split("#")[0]
    probe = key.replace("mr-", "").split("-")[-1] if key.startswith("mr-") else key
    until = until or time.time()
    sel = "SELECT at, action, target, status, detail FROM audit WHERE at > ? AND at < ? AND action NOT LIKE 'llm%' AND "
    try:
        rows = [
            tuple(r)
            for r in ctx.ledger._q(
                sel + "(target LIKE ? OR detail LIKE ? OR (? != '' AND detail LIKE ?)) ORDER BY at LIMIT 60",
                (since, until, f"%{probe}%", f"%{probe}%", sid, f"%{sid}%"),
            )
        ]
        # 26.11 (ревью): «%430%» цеплял lmb!1430, ADAS-54301 и хеши — оставляем строки именно этого MR / тикета
        rows = [r for r in rows if _ours(key, f"{r[2]} {r[4]}") or (sid and sid in str(r[4]))]
        mrs = sorted({m for r in rows for m in _MR_ID.findall(f"{r[2]} {r[4]}")})
        for mr in mrs[:4]:  # цель — сам MR или его тред (mr#…); !43 не цепляет !430
            q = sel + "(target = ? OR target LIKE ?) ORDER BY at LIMIT 40"
            rows += [tuple(r) for r in ctx.ledger._q(q, (since, until, mr, f"{mr}#%"))]
    except Exception:  # noqa: BLE001
        return []
    rows = sorted(set(rows), key=lambda r: r[0])[:80]
    lines = [
        (at, f"{time.strftime('%d.%m %H:%M', time.localtime(at))} {action} {target} {status} {str(detail or '')[:140]}")
        for at, action, target, status, detail in rows
    ]
    projects = {m.split("!", 1)[0] for m in mrs}
    # 28.11 (ревью ADAS-53850 26.11: «push navigation 13:04 без build-gate» — гейт был, 13:03–13:04 зелёный): push
    # задачи пишется в audit путём репы или ключом тикета, без «!N» — проект не попадал в список, гейт не находился.
    # Проекты — ещё и репы из checkouts, названные в строках audit (target или detail)
    text = " ".join(f"{r[2]} {r[4]}" for r in rows)
    projects |= {
        p for p in ((getattr(ctx, "settings", None) or {}).get("checkouts") or {})
        if re.search(rf"(?<![\w/-]){re.escape(p)}(?![\w/-])", text)  # целым путём: adas/x — не adas/x_tools
    }
    projects |= {r[2].split("!", 1)[0] for r in rows if r[1] == "git.push" and "/" in str(r[2])}
    lines += _gate_lines(_log_path(ctx), projects, since, until)
    return [text for _at, text in sorted(lines, key=lambda x: x[0])]


_GATE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \[\w+\] (?:\[job:[\w-]+\] )?build-gate (\S+): (.*)$")


def _log_path(ctx) -> str:
    fh = getattr(getattr(ctx, "log", None), "_fh", None)
    return getattr(fh, "name", "") or os.path.join(os.path.dirname(REPORTS), "..", "orchestrator.log")


def _gate_lines(path: str, projects: set, since: float, until: float) -> list[tuple[float, str]]:
    """Сборка build-gate по проектам сессии из лога оркестратора (в audit её нет).

    26.11 (ревью сессии ADAS-55526): «пуш после слияния без build-gate» — гейт был (02:02 красный → починка →
    сборка → пуш 02:09), но жил только в логе; ревьюер видел git.push без сборки перед ним."""
    import datetime as dt

    if not projects or not path or not os.path.isfile(path):
        return []
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for ln in f:
                if "build-gate " not in ln:
                    continue
                m = _GATE.match(ln.rstrip("\n"))
                if not m or m.group(2) not in projects:
                    continue
                at = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
                if since <= at <= until:
                    stamp = time.strftime("%d.%m %H:%M", time.localtime(at))
                    out.append((at, f"{stamp} build-gate {m.group(2)} {m.group(3)[:140]}"))
    except OSError:
        return []
    return out[-30:]


def _norm(data) -> dict:
    if not isinstance(data, dict):
        return {}
    fs = []
    for f in data.get("findings") or []:
        if isinstance(f, dict) and f.get("evidence"):
            fs.append(
                {
                    k: str(f.get(k, "") or "").strip()
                    for k in ("category", "severity", "at", "evidence", "cost", "fix", "where")
                }
            )
    return {"summary": str(data.get("summary", "")).strip(), "outcome": str(data.get("outcome", "")), "findings": fs}


def render_md(name: str, sid: str, review: dict, dig: str) -> str:
    order = {"blocker": 0, "major": 1, "minor": 2}
    fs = sorted(review.get("findings") or [], key=lambda f: order.get(f["severity"], 3))
    out = [
        f"# Ревью сессии {name} ({sid})",
        "",
        review.get("summary", ""),
        f"\nИсход: {review.get('outcome', '?')}",
        "",
    ]
    for i, f in enumerate(fs, 1):
        out.append(
            f"{i}. **[{f['category']}, {f['severity']}]** {f['at']} — {f['evidence']}\n"
            f"   - стоило: {f['cost']}\n   - исправить: {f['fix']}" + (f" (`{f['where']}`)" if f["where"] else "")
        )
    out += ["", "<details><summary>Дайджест сессии</summary>", "", "```", dig, "```", "</details>"]
    return "\n".join(out)


def review(ctx, sid: str, name: str, export: dict | None = None, dry: bool = False) -> dict:
    """Одна сессия → {summary, outcome, findings, digest, path}. dry — только дайджест, без хода ревьюера."""
    from orchestrator.agents.taskctx import engine

    from orchestrator.agents import prompts

    exp = export if export is not None else audit._export(ctx, sid)
    msgs = exp.get("messages") or []
    if not msgs:
        return {}
    t0 = ((msgs[0].get("time") or {}).get("created") or 0) / 1000 or time.time() - 3 * 86400
    t1 = ((msgs[-1].get("time") or {}).get("created") or 0) / 1000
    until = t1 + 2 * 3600 if t1 else None  # пуш/гейт/ответы — в минуты после хода; дальше — уже другая работа
    dig = digest(exp, events(ctx, name, t0, sid=sid, until=until), _lim(ctx))
    m = audit.measure(exp)
    facts = audit_facts(m, audit.findings(m, audit._limits(ctx)))
    dig = f"## Замер кода (на что ушёл контекст)\n{facts}\n\n{dig}"
    if dry:
        return {"digest": dig}
    eng = engine(ctx, "session_review")
    data = eng.ask_json(prompts.render("session_review.review", who=name, digest=dig), timeout=1800)
    rv = _norm(data)
    rv["digest"] = dig
    rv["facts"] = facts
    os.makedirs(REPORTS, exist_ok=True)
    safe = re.sub(r"[^\w.-]+", "_", name)
    path = os.path.join(REPORTS, f"{safe}-{sid[:14]}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(render_md(name, sid, rv, dig))
    rv["path"] = path
    return rv


def audit_facts(m: dict, fs: list[str]) -> str:
    """Замер сессии одной-двумя строками + находки кода — шапка отчёта и факты для ревьюера."""
    k = audit._k
    top = ", ".join(f"{name} {k(v)}" for name, v in list(m["by"].items())[:3])
    head = (
        f"контекст {k(m['total'])} знаков · ходов {m['turns']} · вызовов {m['tool_calls']}"
        + (f" · сжатий {m['compactions']}" if m["compactions"] else "")
        + f"\nбольше всего: {top}"
    )
    return head + "".join(f"\n- {f}" for f in fs)


@registry.agent("session_review.select")
def select(ctx, _p):
    """Замер (бывший session-audit) свежих сессий → крупные или с находками, ещё не ревьюенные на этом объёме."""
    lim = _lim(ctx)
    for it in audit.select(ctx, None):  # обновляет audit.session.<sid> (сессия не росла — пропуск)
        try:
            audit.one(ctx, it)
        except Exception as e:  # noqa: BLE001 — одна сессия не экспортировалась — остальные ревьюим
            ctx.log.info(f"session_review: замер {it.get('name')}: {type(e).__name__}")
    out = []
    for key, val in ctx.ledger.states("audit.session.").items():
        sid = key[len("audit.session.") :]
        try:
            a = json.loads(val or "{}")
        except ValueError:
            continue
        if a.get("total", 0) < lim["min_total"] and not a.get("findings"):
            continue
        prev = ctx.ledger.get_json(f"review.session.{sid}", {})
        if prev and a.get("total", 0) < prev.get("total", 0) * lim["grow"]:
            continue
        out.append({"sid": sid, "name": a.get("name", sid), "total": a.get("total", 0)})
    out.sort(key=lambda r: -r["total"])
    return out[: int(lim["per_run"])]


@registry.agent("session_review.one")
def one(ctx, item):
    rv = review(ctx, item["sid"], item["name"])
    if not rv:
        return None
    fs = rv.get("findings") or []
    if not ctx.dry_run:
        ctx.ledger.set_state(
            f"review.session.{item['sid']}",
            json.dumps(
                {
                    "total": item["total"],
                    "name": item["name"],
                    "at": time.time(),
                    "summary": rv["summary"],
                    "outcome": rv["outcome"],
                    "findings": fs,
                    "path": rv["path"],
                },
                ensure_ascii=False,
            ),
        )
    out = {"sid": item["sid"], "name": item["name"], "findings": len(fs)}
    key = f"session_review:{item['sid']}:{item['total'] // 100000}"
    if fs and not ctx.ledger.done("notify", key):
        out.update(fs=fs, summary=rv["summary"], path=rv["path"], facts=rv.get("facts", ""), once=key)
    return out


_SEV = {"blocker": "🔴", "major": "🟠", "minor": "⚪"}


def _cut(text: str, n: int = 260) -> str:
    """Обрезка по концу фразы, а не на полуслове (21.11: «затыкает строкой промпта: ««no longe»)."""
    t = " ".join((text or "").split())
    if len(t) <= n:
        return t
    head = t[:n]
    end = max(head.rfind(". "), head.rfind("; "), head.rfind(" — "))
    if end > n // 2:
        return head[: end + 1].rstrip(" —;,")
    return head[: head.rfind(" ")].rstrip(" —;,") + "…"


def _where(w: str) -> str:
    """«Где» — только если это путь в репе оркестратора (а не пересказ: «services/ (подключение MCP…)»)."""
    w = (w or "").strip().strip("`")
    return w if re.fullmatch(r"[\w./-]+(?::\d+)?", w) and "/" in w else ""


def _detail(r: dict) -> str:
    """Отчёт по сессии как ревью MR: шапка-замер, затем замечания «где → что видно → как исправить (куда)»."""
    rows = [f"📏 {r['facts']}" if r.get("facts") else "", _cut(r.get("summary", ""), 400)]
    order = ["blocker", "major", "minor"]
    for f in sorted(r["fs"], key=lambda f: order.index(f.get("severity", "minor")) if f.get("severity") in order else 2)[:8]:
        at = f" **{f['at']}** —" if f.get("at") else ""
        where = f" · `{_where(f.get('where', ''))}`" if _where(f.get("where", "")) else ""
        rows.append(f"{_SEV.get(f.get('severity'), '⚪')}{at} {_cut(f.get('evidence', ''))}\n→ {_cut(f.get('fix', ''))}{where}")
    return "\n\n".join(x for x in rows if x) + f"\n\n_полный отчёт: `{r['path']}`_"


@registry.agent("session_review.report")
def report(ctx, results):
    """Тред дня «🧐 Ревью сессий · ДД.ММ»: корень — сессии дня (правится), замечания по каждой — ответами."""
    from orchestrator.agents.infra.session_audit import label

    res = [r for r in results or [] if r]
    ctx.log.info(f"session_review: сессий {len(res)}, замечаний {sum(r['findings'] for r in res)}")
    hot = [r for r in res if r.get("fs")]
    mm, target = getattr(ctx.services, "mattermost", None), ctx.settings.get("notify.channel")
    if not hot or ctx.dry_run or not target or not hasattr(mm, "post_thread"):
        return {"reviewed": len(res)}
    from orchestrator.runtime import notify

    # 24.11: корень на каждый прогон (4 за сутки) → один тред в день, корень — список сессий дня
    k = f"session_review.day.{notify.today()}"
    day = [x for x in (ctx.ledger.get_state(k, "") or "").split("\n") if x]
    for r in hot:
        b = sum(1 for f in r["fs"] if f.get("severity") == "blocker")
        day.append(f"- {label(ctx, r['name'])} — замечаний: {len(r['fs'])}" + (f", блокеров: {b}" if b else ""))
    ctx.ledger.set_state(k, "\n".join(day))
    title = f"🧐 **Ревью сессий · {notify.day_label()}** — {len(day)} с замечаниями\n" + "\n".join(day[-15:])
    root = notify.daily_root(ctx, mm, target, "session_review", title)
    notify.daily_update(ctx, mm, "session_review", title)
    for r in hot:
        mm.post_thread(target, f"**{label(ctx, r['name'])}**\n{_detail(r)}", root)
        ctx.ledger.mark("notify", r["once"])
    return {"reviewed": len(res)}


def summary(ctx, days: float = 7) -> str:
    """Повторяющиеся замечания по всем ревью за days — очередь доработок оркестратора."""
    since = time.time() - days * 86400
    cats, where, sev, n = collections.Counter(), collections.Counter(), collections.Counter(), 0
    examples = collections.defaultdict(list)
    for _k, val in ctx.ledger.states("review.session.").items():
        try:
            r = json.loads(val or "{}")
        except ValueError:
            continue
        if r.get("at", 0) < since:
            continue
        n += 1
        for f in r.get("findings") or []:
            cats[f["category"]] += 1
            sev[f["severity"]] += 1
            if f.get("where"):
                where[f["where"]] += 1
                examples[f["where"]].append(f"{r.get('name', '')}: {f['fix'][:100]}")
    if not n:
        return "ревью сессий за период нет"
    out = [
        f"Ревью сессий за {days:g} дн.: {n} сессий, замечаний {sum(cats.values())} "
        f"(блокеров {sev['blocker']}, major {sev['major']}, minor {sev['minor']})",
        "по категориям: " + ", ".join(f"{k} {v}" for k, v in cats.most_common()),
        "куда править чаще всего:",
    ]
    for w, c in where.most_common(8):
        out.append(f"- {w} — {c}: {examples[w][0]}")
    return "\n".join(out)


@registry.agent("session_review.weekly")
def weekly(ctx, _p):
    text = summary(ctx, 7)
    ctx.report("session-review", "📋 " + text, once=f"session_review_week:{time.strftime('%G-%V')}")
    return {"text": text}


session_review = registry.pipeline(
    "session_review", [Produce(lambda ctx: None), select, ForEach(one, on_error="collect"), report]
)
session_review_week = registry.pipeline("session_review_week", [Produce(lambda ctx: None), weekly])


def main(argv=None):
    from orchestrator.bootstrap import build_environment

    args = list(sys.argv[1:] if argv is None else argv)
    state = os.path.join(paths.ROOT, "var")
    env = build_environment(state, quiet=True, live=True)
    ctx = env.ctx_factory("session-review-cli", dry_run=True)
    if args and args[0] == "--summary":
        print(summary(ctx, float(args[1]) if len(args) > 1 else 7))
        return
    dry = "--dry" in args
    for sid in [a for a in args if a.startswith("ses_")]:
        rv = review(ctx, sid, sid, dry=dry)
        print(rv.get("digest") if dry else render_md(sid, sid, rv, ""))


if __name__ == "__main__":
    main()
