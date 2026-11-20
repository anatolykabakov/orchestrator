"""session_audit — внешний аудит сессий моделей: где контекст потрачен впустую.

21.11 ADAS-55323 (AW-миграция GNSS): сессия набрала ~500 тыс. знаков и сжалась (compaction) ровно перед ходом,
где надо было понять ошибку сборки. Внутри: каталог инструментов 8 раз (57 тыс.), AGENTS.md appware дважды
(35 тыс.), скилл шаблонов пакета на ступени, где он не нужен (49 тыс.), один git_read на 59 тыс., паспорт ноды
в промпте дважды. Модель этого не видит — смотрит код: экспорт сессии → счёт по источникам → находки с
рекомендацией. Метрика — в ledger (`audit.session.<sid>`), находки — строкой в канал (раз на сессию и набор).

Запуск руками: python3 -m orchestrator.agents.infra.session_audit <sid> [<sid> …]
"""

from __future__ import annotations

import collections
import hashlib
import json
import re
import sys
import time

from ...core import ForEach, Produce, registry

DEFAULTS = {
    "total_chars": 250_000,  # больше — «перегружено» (qwen ~128k токенов ≈ 400 тыс. знаков с ответами)
    "tool_output_chars": 20_000,  # один вызов инструмента
    "skill_chars": 20_000,  # один скилл
    "catalog_share": 0.25,  # доля каталогов инструментов в контексте
    "reread_chars": 10_000,
    "model_share": 0.35,  # доля рассуждений/ответов модели в контексте  # один файл прочитан повторно — сколько знаков потрачено
    "days": 2,  # какие сессии смотреть (обновлённые за N дней)
}


def _limits(ctx) -> dict:
    return {**DEFAULTS, **(ctx.settings.get("session_audit") or {})} if ctx else dict(DEFAULTS)


def _text(x: dict) -> str:
    t = x.get("text")
    if t is None:
        t = "".join(p.get("text", "") for p in (x.get("parts") or []) if isinstance(p, dict))
    return t or ""


def _tool_out(st: dict) -> str:
    return "".join(p.get("text", "") for p in (st.get("content") or []) if isinstance(p, dict)) or str(
        st.get("output") or ""
    )


def _key_of(inp: dict) -> str:
    for k in ("filePath", "path", "id", "name", "pattern"):
        if inp.get(k):
            return str(inp[k])
    code = str(inp.get("code") or inp.get("command") or "")
    m = re.search(r"tools\.(\w+)\.(\w+)", code)
    return f"{m.group(1)}.{m.group(2)}" if m else code[:60]


def measure(export: dict) -> dict:
    """Экспорт сессии opencode → метрики: знаки по источникам, крупнейшие вызовы, повторы, сжатия."""
    msgs = export.get("messages") or []
    by = collections.Counter()
    calls = []
    skills = []
    synthetic = collections.Counter()
    reads = collections.defaultdict(list)
    catalogs = 0
    turns = compactions = 0
    for x in msgs:
        t = x.get("type")
        if t == "user":
            turns += 1
            by["промпты"] += len(_text(x))
        elif t == "system":
            n = len(_text(x))
            by["каталог инструментов" if "tool catalog" in _text(x)[:200] else "system"] += n
            catalogs += "tool catalog" in _text(x)[:200]
        elif t == "synthetic":
            body = _text(x)
            by["подставлено автоматически (AGENTS.md…)"] += len(body)
            synthetic[body.splitlines()[0][:120] if body else "?"] += 1
        elif t == "compaction":
            compactions += 1
        elif t == "assistant":
            for c in x.get("content") or []:
                if c.get("type") == "tool":
                    st = c.get("state") or {}
                    out = _tool_out(st)
                    name, key = c.get("name", "?"), _key_of(st.get("input") or {})
                    if name == "skill":
                        skills.append((key, len(out)))
                        by["скиллы"] += len(out)
                    else:
                        by[f"инструмент {name}"] += len(out)
                    calls.append((len(out), name, key))
                    if name == "read":
                        reads[key].append(len(out))
                elif c.get("type") == "reasoning":
                    by["рассуждения модели"] += len(c.get("text") or "")
                elif c.get("type") == "text":
                    by["ответы модели"] += len(c.get("text") or "")
    total = sum(by.values())
    reread = {k: sum(v[1:]) for k, v in reads.items() if len(v) > 1}
    return {
        "total": total,
        "by": dict(by.most_common()),
        "turns": turns,
        "tool_calls": len(calls),
        "compactions": compactions,
        "catalogs": catalogs,
        "top_calls": [list(c) for c in sorted(calls, reverse=True)[:8]],
        "skills": skills,
        "synthetic_repeats": {k: n for k, n in synthetic.items() if n > 1},
        "reread": dict(sorted(reread.items(), key=lambda kv: -kv[1])[:8]),
    }


def findings(m: dict, lim: dict) -> list[str]:
    """Что неоптимально — с рекомендацией. Пусто — сессия в норме."""
    out = []
    k = lambda n: f"{n / 1000:.0f} тыс."  # noqa: E731
    if m["total"] > lim["total_chars"]:
        out.append(f"перегружена: {k(m['total'])} знаков в контексте (порог {k(lim['total_chars'])})")
    if m["compactions"]:
        out.append(f"контекст сжимался {m['compactions']}× — модель теряла начало сессии; дробить задачу на ходы/форки")
    cat = m["by"].get("каталог инструментов", 0)
    if m["total"] and cat / m["total"] > lim["catalog_share"]:
        out.append(
            f"каталог инструментов {m['catalogs']}× = {k(cat)} ({cat * 100 // m['total']}%): opencode шлёт его каждым "
            "ходом и при смене агента — меньше ходов/смен агента в одной сессии"
        )
    think = m["by"].get("рассуждения модели", 0)
    if m["total"] and think / m["total"] > lim["model_share"]:
        out.append(
            f"рассуждения модели {k(think)} ({think * 100 // m['total']}%): длинные ходы без итога — короче задания, "
            "раньше JSON-итог"
        )
    for name, n in m["skills"]:
        if n > lim["skill_chars"]:
            out.append(f"скилл {name} — {k(n)}: нужен ли на этом шаге; дробить скилл на разделы")
    for n, name, key in m["top_calls"]:
        if name != "skill" and n > lim["tool_output_chars"]:
            out.append(f"{name} {key[:60]} — {k(n)} одним ответом: сузить запрос / ограничить вывод инструмента")
    for head, n in m["synthetic_repeats"].items():
        out.append(f"подставлено {n}× одно и то же: {head[:80]}")
    for path, n in m["reread"].items():
        if n > lim["reread_chars"]:
            out.append(f"повторное чтение {path.rsplit('/', 2)[-2:]} — {k(n)} впустую")
    return out


def _sessions(ctx, days: float) -> dict[str, str]:
    """sid → имя сессии (ключ ledger без префикса), обновлённые за days."""
    since = time.time() - days * 86400
    out = {}
    try:
        rows = ctx.ledger._q("SELECT key, val, at FROM state WHERE key LIKE 'opencode.session.%' AND at > ?", (since,))
    except Exception:  # noqa: BLE001
        return out
    for key, val, _at in rows:
        if val and str(val).startswith("ses_"):
            out[str(val)] = key[len("opencode.session.") :]
    return out


def _export(ctx, sid: str) -> dict:
    from ...services.opencode import OpencodeService
    from ..taskctx import workspace

    eng = getattr(ctx.services, "opencode", None)
    eng = eng if hasattr(eng, "export_session") else OpencodeService()
    return eng.export_session(sid, workspace(ctx)) or {}


def line(name: str, sid: str, m: dict, fs: list[str]) -> str:
    top = ", ".join(f"{k} {v // 1000} тыс." for k, v in list(m["by"].items())[:4])
    return (
        f"сессия {name} ({sid[:14]}…): {m['total'] // 1000} тыс. знаков, ходов {m['turns']}, вызовов {m['tool_calls']}"
        + (f", сжатий {m['compactions']}" if m["compactions"] else "")
        + f" — {top}\n  "
        + "\n  ".join(fs[:6])
    )


@registry.agent("session_audit.select")
def select(ctx, _p):
    lim = _limits(ctx)
    out = []
    for sid, name in _sessions(ctx, lim["days"]).items():
        prev = ctx.ledger.get_state(f"audit.session.{sid}", "")
        out.append({"sid": sid, "name": name, "prev": prev})
    return out


@registry.agent("session_audit.one")
def one(ctx, item):
    sid, name = item["sid"], item["name"]
    exp = _export(ctx, sid)
    if not exp.get("messages"):
        return None
    m = measure(exp)
    old = json.loads(item.get("prev") or "{}")
    if old.get("total") == m["total"]:  # сессия не росла с прошлого аудита
        return None
    fs = findings(m, _limits(ctx))
    if not ctx.dry_run:
        ctx.ledger.set_state(f"audit.session.{sid}", json.dumps({**m, "findings": fs, "name": name, "at": time.time()}))
    if fs:
        fp = hashlib.sha1("|".join(sorted(f.split(" — ")[0] for f in fs)).encode()).hexdigest()[:10]
        ctx.report(name, "🔎 аудит " + line(name, sid, m, fs), once=f"session_audit:{sid}:{fp}")
    return {"sid": sid, "name": name, "total": m["total"], "findings": len(fs)}


@registry.agent("session_audit.report")
def report(ctx, results):
    res = [r for r in results or [] if r]
    ctx.log.info(f"session_audit: сессий {len(res)}, с находками {sum(1 for r in res if r['findings'])}")
    return {"audited": len(res)}


session_audit = registry.pipeline(
    "session_audit", [Produce(lambda ctx: None), select, ForEach(one, on_error="collect"), report]
)


def main(argv=None):
    from ...services.opencode import OpencodeService

    for sid in argv if argv is not None else sys.argv[1:]:
        exp = OpencodeService().export_session(sid, "/workspace")
        m = measure(exp)
        print(line(sid, sid, m, findings(m, DEFAULTS) or ["находок нет"]))


if __name__ == "__main__":
    main()
